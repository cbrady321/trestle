"""Admit port — refuse or mint Handle."""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from trestle.common import clock, codes
from trestle.common.canonical import args_hash
from trestle.common.fsutil import atomic_write_json, fsync_dir
from trestle.common.ids import generate_run_id
from trestle.common.plan import carving, compiler
from trestle.common.plan.compiler import AdmittedPlan
from trestle.common.types import (
    AdmitRequest,
    AdmitResult,
    AdmitResultAdmitted,
    AdmitResultRefused,
    PluginSnapshot,
    RequestOutcome,
    RunSpec,
)
from trestle.packs.provenance import pack_provenance
from trestle.server import callbacks, chain, lease
from trestle.server import idempotency as keys
from trestle.server import pool as pools
from trestle.server.config import ProfileConfig, load_config
from trestle.server.credentials import CredentialsConfig
from trestle.server.credentials import refusal as credential_refusal
from trestle.server.credentials import resolve as credential_resolve
from trestle.server.credentials import service_log as credential_log
from trestle.server.home import (
    ADMISSION_WAIT_S,
    ADMITTING_PREFIX,
    HomeBusy,
    Ownership,
    admission_lock,
    owner_lock_path,
    try_lock,
    write_marker,
)
from trestle.server.ledger import RunLedger, evidence_dir, ledger_path, run_dir_for, work_dir
from trestle.server.plugin_paths import packs_missing_hint
from trestle.server.plugin_schema import ArgsError, validate_args
from trestle.server.plugin_validate import validate_plugin_imports
from trestle.server.recovery import find_run_dir
from trestle.server.registry import Registry
from trestle.server.runstate import trusted_state
from trestle.server.scheduler import Scheduler
from trestle.server.snapshots import (
    DEADLINE_CALL,
    effective_deadline,
    load_declared,
    load_declared_tree,
    load_snapshot_schema,
)

# K-1 (MC-CORE-12, OQ-1 recorded default): the same idempotency key joins the run it named even
# after the plugin was republished, and the key's window covers the run's whole life. A join needs
# the same plugin, the same `args_hash`, the same call deadline argument and `after`, and the run
# present (the snapshot is not compared); the entry lives `key_expires_at - admitted_at =
# deadline_s + finalization_margin + ttl` (v0.3.1 "Fix first"), `deadline_s` being the run's own
# deadline (`effective_deadline`: the call's, else the declared one), never the snapshot default.
# v0.3.1 Problem B: `key_expires_at` is fixed here and recorded in `created` and
# `home/keys/<sha256(key)>.json`.


@dataclass(frozen=True)
class KeyCall:
    """What a keyed call is joined on (Problem B's join rule), beside its key: the plugin, the
    hash of the real arguments, the call's own `deadline_s` argument and its `after`."""

    plugin: str
    args_hash: str
    # the call's `deadline_s` argument (Feature 0; None: omitted, the declaration applies)
    call_deadline_s: float | None = None
    # the call's `after` (Feature 3), canonical JSON (None: omitted)
    after: str | None = None


def key_call(snap: PluginSnapshot, req: AdmitRequest, a_hash: str) -> KeyCall:
    """The call's join identity: `admit` has already checked `after`'s shape."""
    call = req.deadline_s
    after = chain.parse_after(req.after) if req.after is not None else None
    return KeyCall(
        plugin=snap.plugin,
        args_hash=a_hash,
        call_deadline_s=float(call) if call is not None else None,
        after=after.canonical() if isinstance(after, chain.After) else None,
    )


@dataclass(frozen=True)
class HoldPlan:
    """What a held run records at admission (Feature 3): its `after` (canonical JSON), the earlier
    run it waits for and `hold_until`, the latest moment that run can have ended, epoch seconds."""

    after: str
    after_run_id: str
    hold_until: float


@dataclass(frozen=True)
class KeyClaim:
    """The key step's answer when the call starts a run: it claims the key (written in step 4
    (c)); `retry_of` names the interrupted run of a repeatable plugin it replaces."""

    retry_of: str | None = None


def _refused(code: str, message: str) -> AdmitResultRefused:
    return AdmitResultRefused(
        tag="refused",
        outcome=RequestOutcome(
            code=code, message=message[:200], retryable=False, origin="admission"
        ),
    )


def _home_busy(busy: HomeBusy) -> AdmitResultRefused:
    return AdmitResultRefused(
        tag="refused",
        outcome=RequestOutcome(
            code=codes.ADMISSION_HOME_BUSY,
            message=(
                f"the home's admission lock stayed held past {ADMISSION_WAIT_S:g}s "
                f"({busy.holder or 'another process'}); retry"
            ),
            retryable=True,
            origin="admission",
        ),
    )


def bundled_hint(home: Path, plugin: str) -> str:
    """For a plugin an available bundled pack provides and no installed pack does: the pack and
    the operator's command, so the agent's dead end is one answer (no list_plugins round trip).
    The bundled tree is read from source; nothing is imported."""
    from trestle.packs import PackError
    from trestle.packs.bundled import bundled_plugin_index

    pack = bundled_plugin_index().get(plugin)
    if pack is None:
        return ""
    from trestle.packs.lock import read_lock

    try:
        if any(entry.name == pack for entry in read_lock(home)):
            return ""  # installed: its plugin failed validation, which list_plugins reports
    except PackError:
        pass
    return f"; bundled pack {pack} provides it, and the operator runs: trestle pack install {pack}"


@dataclass
class Admission:
    home: Path
    registry: Registry
    scheduler: Scheduler
    # the owner locks this server holds (v0.3.1 rule 1); its `server_id` is `created.owner`
    ownership: Ownership
    profile: ProfileConfig = ProfileConfig()
    # change 3: the identity tables of credentials.toml, read once at start like the profile
    credentials: CredentialsConfig = field(default_factory=CredentialsConfig)
    # run callbacks: `[callbacks] allow`, read once at start like the profile, and the ports a
    # callback may not name (Trestle's own MCP and ops ports, every live server's included)
    callback_allow: tuple[callbacks.AllowEntry, ...] = ()
    own_ports: Callable[[], frozenset[int]] = field(default=lambda: frozenset())

    @property
    def server_id(self) -> str:
        return self.ownership.server_id

    def admit(self, req: AdmitRequest) -> AdmitResult:
        # The restricted profile's allowlist comes first: a refusal here mints nothing (no run id,
        # no run dir, no process) and does not depend on whether the plugin exists (WR-AUTH-2).
        if not self.profile.allows(req.plugin):
            return AdmitResultRefused(
                tag="refused",
                outcome=RequestOutcome(
                    code=codes.NOT_ALLOWLISTED,
                    message=f"plugin not allowlisted under the restricted profile: {req.plugin}",
                    retryable=False,
                    origin="admission",
                ),
            )
        # run callbacks: the URL is checked before anything exists, and nothing is looked up
        if req.callback is not None:
            try:
                callbacks.check_url(req.callback, self.callback_allow, self.own_ports())
            except callbacks.UrlError as exc:
                return _refused(codes.INVALID_ARGS, str(exc)[:200])
            except callbacks.NotAllowed as exc:
                return _refused(codes.ADMISSION_CALLBACK_NOT_ALLOWED, str(exc)[:200])
        # v0.3.1 rule 11: the pool's settings come from config.toml at each admission, so a change
        # applies without a restart (TRESTLE_MAX_RUNNING_RUNS is ignored)
        config = load_config(self.home)
        self.scheduler.max_running = config.max_running_runs
        held = req.after is not None
        capacity = self.scheduler.check_admit_capacity(held=held)
        if capacity is None and held:
            capacity = self.scheduler.check_hold_capacity()
        if capacity is not None:
            return capacity

        snap = self.registry.get(req.plugin)
        if snap is None:
            return AdmitResultRefused(
                tag="refused",
                outcome=RequestOutcome(
                    code=codes.PLUGIN_NOT_FOUND,
                    message=f"plugin not found: {req.plugin}{bundled_hint(self.home, req.plugin)}",
                    retryable=False,
                    origin="admission",
                ),
            )

        if req.version is not None and req.version != snap.version:
            return AdmitResultRefused(
                tag="refused",
                outcome=RequestOutcome(
                    code=codes.PLUGIN_NOT_FOUND,
                    message=f"plugin version not found: {req.plugin}@{req.version}",
                    retryable=False,
                    origin="admission",
                ),
            )

        # change 3: every declared identity configured and granted to this plugin at its current
        # source and package digests, before anything is minted (no run id, directory or process)
        declared = load_declared(snap)
        if declared.credentials:
            not_granted = credential_refusal(
                self.credentials,
                snap.plugin,
                declared.credentials,
                snap.source_sha256,
                declared.package_digests,
            )
            if not_granted is not None:
                return AdmitResultRefused(tag="refused", outcome=not_granted)

        import_error = validate_plugin_imports(Path(snap.source_path))
        if import_error is not None:
            message = f"plugin import failed: {import_error}"
            hint = packs_missing_hint(import_error)
            if hint is not None:
                message = f"{message}; {hint}"
            return AdmitResultRefused(
                tag="refused",
                outcome=RequestOutcome(
                    code=codes.IMPORT_FAILED,
                    message=message,
                    retryable=False,
                    origin="admission",
                ),
            )

        try:
            validate_args(req.args, load_snapshot_schema(snap))
            a_hash = args_hash(req.args)
        except ArgsError as exc:
            return AdmitResultRefused(
                tag="refused",
                outcome=RequestOutcome(
                    code=codes.INVALID_ARGS,
                    message=str(exc)[:200],
                    retryable=False,
                    origin="admission",
                ),
            )
        except (TypeError, ValueError) as exc:
            return AdmitResultRefused(
                tag="refused",
                outcome=RequestOutcome(
                    code=codes.INVALID_ARGS,
                    message=str(exc)[:200],
                    retryable=False,
                    origin="admission",
                ),
            )

        ceiling = config.operator_limits.deadline_ceiling
        refused_deadline = _refuse_deadline(snap, req, ceiling)
        if refused_deadline is not None:
            return refused_deadline
        deadline_s, _ = effective_deadline(snap, req.deadline_s)
        refused_ttl = _refuse_ttl(req, config.max_ttl_s)
        if refused_ttl is not None:
            return refused_ttl
        refused_drop_scratch = _refuse_drop_scratch(req)
        if refused_drop_scratch is not None:
            return refused_drop_scratch
        after = chain.parse_after(req.after) if req.after is not None else None
        if isinstance(after, str):
            return _refused(codes.INVALID_ARGS, after)

        if req.idempotency_key is not None:
            # a lock-free pre-read: a join or a conflict answers before the plan is built, as it
            # always has; the locked step below decides for good
            known = self._key_step(req.idempotency_key, key_call(snap, req, a_hash))
            if not isinstance(known, KeyClaim):
                return known

        # B2-C2: every root is compiled and carved to a plan before any run id exists (a refusal
        # is not a run); a plan-less root gets the implicit depth-1 plan (B2-C1). The whole
        # declared tree is compiled here (MC-23 over MC-34), so a tree defective in any way the
        # declaration and the request show is refused with its own code naming the identifier.
        planned = plan_for_admission(snap, req, deadline_s, deadline_ceiling_s=ceiling)
        if isinstance(planned, AdmitResultRefused):
            return planned
        # change 3: the granted identities' values, read from the store now (so a rotated value
        # applies to this run), in memory only, onto the run's work order
        credential_values = credential_resolve(
            self.credentials,
            self.home,
            declared.credentials,
            log=lambda line: credential_log(self.home, line),
        )
        if isinstance(credential_values, RequestOutcome):
            return AdmitResultRefused(tag="refused", outcome=credential_values)
        try:
            with admission_lock(self.home):
                return self._admit_locked(
                    req,
                    snap,
                    a_hash,
                    deadline_s,
                    planned,
                    after if isinstance(after, chain.After) else None,
                    credential_values,
                )
        except HomeBusy as busy:
            return _home_busy(busy)

    def _admit_locked(
        self,
        req: AdmitRequest,
        snap: PluginSnapshot,
        a_hash: str,
        deadline_s: float,
        planned: AdmittedPlan,
        after: chain.After | None = None,
        credential_values: dict[str, tuple[str, str]] | None = None,
    ) -> AdmitResult:
        """v0.3.1 rule 7: the admission's locked section, its steps in order. Everything slow
        (registry refresh, import validation, schema validation, compile and carve) ran before the
        lock; process start runs after it."""
        # (1) shared state: home/sched.json (rebuilt from home/live/ when missing), dead servers'
        #     rows dropped; the pool's settings were read from config.toml in `admit`.
        pool = self.scheduler.pool
        state = pool.load() if pool is not None else None
        # (2) the idempotency key: join, else claim (Problem B: home/keys/<sha256(key)>.json,
        #     decided here and written in step 4 (c), before the commit rename). Feature 3 resolves
        #     `after` here too.
        claim = KeyClaim()
        if req.idempotency_key is not None:
            decided = self._key_step(req.idempotency_key, key_call(snap, req, a_hash))
            if not isinstance(decided, KeyClaim):
                return decided
            claim = decided
        hold: HoldPlan | None = None
        if after is not None:
            resolved = chain.resolve(self.home, after)
            if resolved is None:
                what = f"run {after.run}" if after.run is not None else f"key {after.key}"
                return _refused(codes.ADMISSION_AFTER_UNKNOWN, f"after names no run: {what}")
            earlier_id, earlier_dir = resolved
            hold = HoldPlan(
                after=after.canonical(),
                after_run_id=earlier_id,
                hold_until=chain.hold_until(earlier_dir),
            )
        # (3) the busy pre-check (rule 6), from home/sched.json: every server's runs. A held run
        #     takes no environment until it is released and granted, so it is not checked here.
        if hold is None:
            busy = self._environment_busy(planned, deadline_s, state)
            if busy is not None:
                return busy
        # (4) admission steps (a) to (d): built hidden, owner-locked, renamed into place.
        admitted = write_admitted_run(
            self.home,
            snap,
            req,
            planned,
            ownership=self.ownership,
            retry_of=claim.retry_of,
            hold=hold,
            credential_values=credential_values,
        )
        self.scheduler.mint(
            admitted.run_id, snap.snapshot_id, admitted.spec_hash, held=hold is not None
        )
        # (5) a new waiting run, (7) write home/sched.json. (6) The run's grant comes with its
        #     hand-off to this server's FIFO (`Scheduler.enqueue`), whose pass takes the lock again:
        #     its work order (with the credentials) exists only after admission returns.
        #     A held run is in neither: it is not startable and `home/sched.json` lists no held run.
        if pool is not None and state is not None and hold is None:
            pools.add_waiting(
                state,
                self.server_id,
                admitted.run_id,
                admitted.lease_key,
                admitted.arrival,
                admitted.deadline_epoch,
            )
            pool.write(state)
        # the real values travel in memory to the run's WorkOrder and no further
        return AdmitResultAdmitted(
            tag="admitted", run_id=admitted.run_id, credentials=admitted.credentials
        )

    def write_run(self, snap: PluginSnapshot, req: AdmitRequest, plan: AdmittedPlan) -> AdmittedRun:
        """`write_admitted_run` for a caller outside `admit` (the harness's `run_tree`, L.SV-5.7):
        under the admission lock, owned by this server."""
        with admission_lock(self.home):
            return write_admitted_run(self.home, snap, req, plan, ownership=self.ownership)

    def _key_step(self, key: str, call: KeyCall) -> AdmitResult | KeyClaim:
        """Problem B's join rule, read from the key's file and never writing it (the unlocked
        pre-read and rule 7 step 2 alike; the claim is written in step 4 (c)). The key joins its
        newest run while that run's `key_expires_at` is in the future and its directory exists:
        an expired key, or one whose run is gone (an admission that died, a run GC removed), is
        free, never a conflict. A join compares plugin, `args_hash`, the call's deadline argument
        and `after`; a mismatch is `admission.idempotency_key_conflict`. One exception frees a
        live key: when the newest run ended interrupted and its plugin was `repeatable` when it
        was admitted, the identical call claims the key for a fresh run (`retry_of`)."""
        entries = keys.read_entries(self.home, key)
        newest = entries[0] if entries else None
        if newest is None or newest.key_expires_at <= keys.now():
            return KeyClaim()
        run_dir = find_run_dir(self.home, newest.run_id)
        if run_dir is None:
            return KeyClaim()
        if newest.same_call(
            plugin=call.plugin,
            args_hash=call.args_hash,
            call_deadline_s=call.call_deadline_s,
            after=call.after,
        ):
            if newest.repeatable and _run_state(run_dir) == "interrupted":
                return KeyClaim(retry_of=newest.run_id)
            return AdmitResultAdmitted(tag="admitted", run_id=newest.run_id, existing=True)
        return AdmitResultRefused(
            tag="refused",
            outcome=RequestOutcome(
                code=codes.IDEMPOTENCY_KEY_CONFLICT,
                message=f"idempotency key conflict: {key}",
                retryable=False,
                origin="admission",
            ),
        )

    def _environment_busy(
        self, plan: AdmittedPlan, deadline_s: float, state: pools.State | None
    ) -> AdmitResultRefused | None:
        """B2 ordering step 2, the lease pre-check (WR-OWN-8, B2-C5): a request whose environment
        is held is queued FIFO within its deadline (`ControlSurface`), unless the latest recorded
        deadline among the key's queued and running runs on every server (`home/sched.json`, held
        runs excluded, v0.3.0 runs included) leaves it less than the plan's worst case plus
        release slice before its own would-be deadline: then it is refused
        `admission.environment_busy` (retryable) with no run id, since waiting could not end in a
        run that fits."""
        if not plan.lease_set or state is None:
            return None
        holder = pools.busy_holder(state, plan.lease_set[0])
        if holder is None:
            return None
        held_by, free_at = holder
        worst_case = carving.worst_case_s(plan, clock.FINALIZATION_RESERVE_S)
        now = time.time()
        if not lease.leaves_too_little(free_at, now + deadline_s, worst_case, plan.release_slice):
            return None
        return _environment_busy_refusal(
            held_by, free_at, worst_case + plan.release_slice - deadline_s, now
        )


def _environment_busy_refusal(
    held_by: str, free_at: float, need_s: float, now: float
) -> AdmitResultRefused:
    """Change 2b: `held_by` is the run whose recorded deadline frees the environment last,
    `free_at` that deadline, and `retry_after_s` the inverse of `leaves_too_little`: the first
    moment the same request's would-be deadline leaves room after `free_at` (at least 1 s).
    `need_s` is the plan's worst case plus its release slice, less the request's deadline."""
    retry_after = max(1, math.ceil(free_at + need_s - now))
    at = datetime.fromtimestamp(free_at, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    message = (
        f"the environment is held by {held_by} until at most {at}, too late for this "
        f"request's deadline; wait for it (await_runs, or after=) or resend in {retry_after}s"
    )
    return AdmitResultRefused(
        tag="refused",
        outcome=RequestOutcome(
            code=codes.ADMISSION_ENVIRONMENT_BUSY,
            message=message[:200],
            retryable=True,
            origin="admission",
            retry_after_s=retry_after,
            held_by=held_by,
            free_at=at,
        ),
    )


def _refuse_deadline(
    snap: PluginSnapshot, req: AdmitRequest, ceiling: float
) -> AdmitResultRefused | None:
    """Feature 0: the call's deadline (else the declared one) may not be above the operator's
    ceiling (`[operator] deadline_ceiling_s`, read from config.toml at each admission) nor too
    short to hold anything; nothing is minted (B2-C2 (4)). Too short for the release slice is
    the carve's refusal, with the same code."""
    call = req.deadline_s
    if call is not None and (
        isinstance(call, bool) or not isinstance(call, int | float) or math.isnan(call)
    ):
        return AdmitResultRefused(
            tag="refused",
            outcome=RequestOutcome(
                code=codes.INVALID_ARGS,
                message=f"deadline_s must be a number of seconds, got {call!r}"[:200],
                retryable=False,
                origin="admission",
            ),
        )
    deadline_s, source = effective_deadline(snap, call)
    if deadline_s > ceiling:
        what = "deadline_s" if source == DEADLINE_CALL else "declared deadline"
        message = f"{what} {deadline_s:g}s exceeds the ceiling {ceiling:g}s"
    elif deadline_s <= 0 and source == DEADLINE_CALL:
        message = f"deadline_s {deadline_s:g}s is too short to hold a run"
    else:
        return None
    return AdmitResultRefused(
        tag="refused",
        outcome=RequestOutcome(
            code=codes.BUDGET_DOES_NOT_FIT, message=message, retryable=False, origin="admission"
        ),
    )


def call_ttl_s(req: AdmitRequest) -> int | None:
    """The call's `idempotency_ttl_s` as whole seconds, None when omitted or not a whole number
    (an integer, or a float with no fraction; never a bool or NaN)."""
    ttl = req.idempotency_ttl_s
    if isinstance(ttl, bool) or not isinstance(ttl, int | float):
        return None
    if isinstance(ttl, float) and not ttl.is_integer():
        return None
    return int(ttl)


def _refuse_ttl(req: AdmitRequest, max_ttl_s: int) -> AdmitResultRefused | None:
    """Feature 2: `idempotency_ttl_s` omitted (the server's ttl applies) or a whole number of
    seconds from 0 to `[keys] max_ttl_s` (read from config.toml at each admission); anything else is
    refused `admission.ttl_out_of_range` before a run id."""
    if req.idempotency_ttl_s is None:
        return None
    ttl = call_ttl_s(req)
    if ttl is not None and 0 <= ttl <= max_ttl_s:
        return None
    return AdmitResultRefused(
        tag="refused",
        outcome=RequestOutcome(
            code=codes.ADMISSION_TTL_OUT_OF_RANGE,
            message=(
                f"idempotency_ttl_s {req.idempotency_ttl_s!r} must be a whole number of seconds "
                f"from 0 to {max_ttl_s}"
            )[:200],
            retryable=False,
            origin="admission",
        ),
    )


def _refuse_drop_scratch(req: AdmitRequest) -> AdmitResultRefused | None:
    """Purge design (agents): `drop_scratch` omitted (the default, "on_success") or one of the three
    policies; anything else is refused `admission.invalid_args` before a run id."""
    # lazy: gc imports this module through its own imports
    from trestle.server.gc import DROP_SCRATCH_POLICIES

    if req.drop_scratch is None or (
        isinstance(req.drop_scratch, str) and req.drop_scratch in DROP_SCRATCH_POLICIES
    ):
        return None
    allowed = ", ".join(sorted(DROP_SCRATCH_POLICIES))
    return _refused(
        codes.INVALID_ARGS, f"drop_scratch {req.drop_scratch!r} must be one of {allowed}"[:200]
    )


def _plan_refusal(refusal: compiler.Refusal) -> AdmitResultRefused:
    """A plan refusal as the request's outcome: the plan code, naming the identifier (and, for an
    unknown identifier, where the valid ones are listed)."""
    parts = [refusal.message or refusal.code, f"({refusal.identifier})"]
    if refusal.valid_listed_at is not None:
        parts.append(f"valid identifiers are listed at {refusal.valid_listed_at}")
    return AdmitResultRefused(
        tag="refused",
        outcome=RequestOutcome(
            code=refusal.code,
            message=" ".join(parts)[: compiler.REFUSAL_TEXT_MAX],
            retryable=False,
            origin="admission",
        ),
    )


def plan_for_admission(
    snap: PluginSnapshot,
    req: AdmitRequest,
    deadline_s: float,
    *,
    deadline_ceiling_s: float | None = None,
) -> AdmittedPlan | AdmitResultRefused:
    """Compile and carve this request's plan (B2-C2, MC-23): the declared tree of a workflow
    snapshot (MC-34), or the implicit depth-1 plan of a plain plugin (B2-C1); the carve and this
    root's release slice attached, `plan_digest` over all of it. Pure over the snapshot and the
    request (the carve's ceiling is the operator's, `clock.deadline_ceiling` unless given); a
    refusal names its node or identifier and no run id exists yet."""
    declared = load_declared_tree(snap)
    if declared is None:
        plan = compiler.implicit_depth1_plan(snap.plugin)
        # WR-OWN-8: a plain plugin naming an environment argument holds that environment's lease
        # (a tree's `lease_set` is compiled from its root's `env_key_field`, equal to `env_arg`)
        key = lease.request_key(load_declared(snap).env_arg, req.args)
        if key is not None:
            plan = replace(plan, lease_set=(key,))
    else:
        compiled = compiler.compile(declared, req.args)
        if isinstance(compiled, compiler.Refusal):
            return _plan_refusal(compiled)
        plan = compiled
    release_slice = carving.release_slice_for(plan, clock.release_slice)
    if declared is None:
        # G3: a plain plugin's declared stop grace is its release slice, capped by the operator's
        grace = load_declared(snap).stop_grace_s
        if grace is not None:
            release_slice = min(grace, clock.release_slice)
    ceiling = clock.deadline_ceiling if deadline_ceiling_s is None else deadline_ceiling_s
    slices = carving.carve(
        plan,
        deadline_s,
        clock.FINALIZATION_RESERVE_S,
        release_slice,
        deadline_ceiling_s=ceiling,
    )
    if isinstance(slices, compiler.Refusal):
        return _plan_refusal(slices)
    # B2-C2 (5): the finalization the host needs after the deadline must fit the margin
    misfit = carving.margin_misfit(
        plan,
        carving.MarginLimits(
            grace=clock.grace, kill=clock.kill, sweep_parallelism=clock.sweep_parallelism
        ),
        clock.finalization_margin,
    )
    if misfit is not None:
        return _plan_refusal(misfit)
    return carving.attach(plan, slices, release_slice)


def key_window_s(deadline_s: float, idempotency_ttl_s: float) -> float:
    """How long after admission an idempotency key stays joinable: `key_expires_at = admitted_at +
    deadline_s + finalization_margin + idempotency_ttl_s`, the run's own deadline (not the 300 s
    snapshot default) plus the margin plus the ttl, so the key outlives its run by the ttl."""
    return deadline_s + clock.finalization_margin + idempotency_ttl_s


@dataclass(frozen=True)
class AdmittedRun:
    """What `write_admitted_run` minted: the run id, the hash of its spec (the run's identity,
    which the plan digest is part of), and its granted credentials' values (in memory only,
    MC-CORE-13). `lease_key` is the environment key recorded in the `created` row (None when
    the run holds no lease) and `deadline_epoch` its admitted deadline, wall clock."""

    run_id: str
    spec_hash: str
    lease_key: str | None = None
    deadline_epoch: float = 0.0
    run_dir: Path = Path()
    arrival: float = 0.0  # created.at, epoch seconds: a key's waiters start in this order
    held: bool = False  # Feature 3: admitted into the held state, no slot until released
    credentials: dict[str, tuple[str, str]] = field(default_factory=dict, repr=False, compare=False)


def _run_state(run_dir: Path) -> str:
    """A run's state for a decision that needs certainty (a join): its state.json, unless that is
    non-terminal while the owner lock is free, then its ledger (v0.3.1 Problem C)."""
    state = trusted_state(run_dir)
    if state is not None:
        return str(state["state"])
    return RunLedger.open(ledger_path(run_dir)).projected_state()


def _admission_step(step: str) -> None:
    """A test seam: called after each step of `write_admitted_run` (`a`, `b`, `spec`, `created`,
    `key`, `marker`, `d`), so a test can crash an admission between any two of them."""


def write_admitted_run(
    home: Path,
    snap: PluginSnapshot,
    req: AdmitRequest,
    plan: AdmittedPlan,
    *,
    ownership: Ownership,
    retry_of: str | None = None,
    hold: HoldPlan | None = None,
    credential_values: dict[str, tuple[str, str]] | None = None,
) -> AdmittedRun:
    """The post-refusal half of admission (MC-B2-08): mint the run id and build the run, lock
    before visible (v0.3.1 rule 1). Every refusal has already happened, and the caller holds the
    admission lock (rule 7 step 4; `Admission.write_run` takes it for the harness's `run_tree`,
    L.SV-5.7). The steps:

    (a) `runs/<month>/.adm-<run_id>/evidence/` in one `mkdir(parents=True)`, so the empty-month
        rmdir cannot strand it, and the work directories;
    (b) `flock(LOCK_EX|LOCK_NB)` on `evidence/owner.lock`, held by `ownership` until the run's
        terminal row;
    (c) `spec.json` (with `plan`), the `created` row (owner, has_secrets, the key's recorded
        expiry), the key's claim in `home/keys/` and the live marker `home/live/<run_id>`;
    (d) the rename to `runs/<month>/<run_id>` and an fsync of the month directory: the commit
        point, so a visible run always has a lock holder or a dead owner.

    An admission that dies before (d) leaves debris (an `.adm-` directory, maybe a marker) that
    only the reaper removes, under the admission lock."""
    a_hash = args_hash(req.args)
    deadline_s, deadline_source = effective_deadline(snap, req.deadline_s)
    run_id = generate_run_id()
    run_dir = run_dir_for(home, run_id)
    month_dir = run_dir.parent
    building = month_dir / f"{ADMITTING_PREFIX}{run_id}"
    ev_dir = evidence_dir(building)
    w_dir = work_dir(building)
    ev_dir.mkdir(parents=True)  # (a)
    w_dir.mkdir()
    (w_dir / "tmp").mkdir()
    (w_dir / "outputs").mkdir()
    (w_dir / "artifact-staging").mkdir()
    fsync_dir(building)
    _admission_step("a")

    owner_fd = try_lock(owner_lock_path(building))  # (b)
    if owner_fd is None:  # the directory is this call's own: no one else can hold its lock
        raise RuntimeError(f"owner lock of a new run is held: {run_id}")
    try:
        _admission_step("b")
        # a held run's spec deadline is the latest possible one, `hold_until + deadline_s` (the
        # run's own is minted at release); its key window starts at `hold_until` (Feature 3)
        if hold is None:
            deadline = datetime.now(tz=UTC) + timedelta(seconds=deadline_s)
            # the key window's start (the key clock; a test moves it)
            admitted_at = keys.now()
        else:
            deadline = datetime.fromtimestamp(hold.hold_until + deadline_s, tz=UTC)
            admitted_at = hold.hold_until
        declared = load_declared(snap)
        spec = RunSpec(
            plugin=snap.plugin,
            version=snap.version,
            snapshot_id=snap.snapshot_id,
            args=req.args,
            args_hash=a_hash,
            source_sha256=snap.source_sha256,
            schema_sha256=snap.schema_sha256,
            manifest_sha256=snap.manifest_sha256,
            python_version=sys.version.split()[0],
            platform=platform.platform(),
            summary_budget=snap.summary_budget,
            timeout_s=math.ceil(deadline_s),
            deadline=deadline.isoformat(),
            # what publication recorded for the declared packages; the child checks it first
            provenance={
                "packages": dict(declared.package_digests),
                # P-1, P-20: the pack identity and its configuration files' digests, read by the
                # host now (empty for a plugin outside a pack)
                **pack_provenance(home, snap),
            },
            plan=json.loads(plan.to_json()),
        )
        spec_dict = spec.to_dict()
        atomic_write_json(ev_dir / "spec.json", spec_dict)  # (c)
        # the plan digest is inside the spec, so it is part of the run's identity (design S-8)
        spec_hash = hashlib.sha256(
            json.dumps(spec_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        _admission_step("spec")

        credentials = dict(credential_values or {})
        ledger = RunLedger.open(ledger_path(building))
        created_fields: dict[str, object] = {
            "run_id": run_id,
            "spec_hash": spec_hash,
            # v0.3.1: the server that admitted the run and holds its owner lock (replaces the
            # service epoch), and whether any declared secret had a value in the call (a reaped
            # run without one has its outputs promoted, rule 3)
            "owner": ownership.server_id,
            "has_secrets": bool(credentials),
            "plugin": snap.plugin,
            "version": snap.version,
            "snapshot_id": snap.snapshot_id,
            "args_hash": a_hash,
            "caller_session": req.caller_session,
            # v0.3.1 Problem B: the inputs of the key's window, recorded so no later process (a
            # rebuild, another server) recomputes it; the margin is this owner's own (rule 11)
            "deadline_s": deadline_s,
            "deadline_source": deadline_source,
            "finalization_margin_s": clock.finalization_margin,
            "repeatable": declared.repeatable,
        }
        key_entry: keys.KeyEntry | None = None
        if req.idempotency_key is not None:
            call = key_call(snap, req, a_hash)
            # Feature 2: the call's own ttl (validated by `admit`), else the server's
            call_ttl = call_ttl_s(req)
            ttl_s = call_ttl if call_ttl is not None else load_config(home).idempotency_ttl_s
            key_expires_at = admitted_at + key_window_s(deadline_s, ttl_s)
            created_fields["idempotency_key"] = req.idempotency_key
            created_fields["idempotency_ttl_s"] = ttl_s
            created_fields["key_expires_at"] = key_expires_at
            created_fields["call_deadline_s"] = call.call_deadline_s
            key_entry = keys.KeyEntry(
                run_id=run_id,
                plugin=snap.plugin,
                args_hash=a_hash,
                key_expires_at=key_expires_at,
                deadline_s=deadline_s,
                call_deadline_s=call.call_deadline_s,
                after=call.after,
                repeatable=declared.repeatable,
                retry_of=retry_of,
            )
        if retry_of is not None:
            created_fields["retry_of"] = retry_of
        if req.drop_scratch is not None:
            # only when given: an absent field reads as "on_success" (gc.drop_scratch_policy)
            created_fields["drop_scratch"] = req.drop_scratch
        if req.callback is not None:
            # fixed at admission like the args; a join never changes it (Q-2)
            created_fields["callback"] = req.callback
        if hold is not None:
            created_fields["after"] = hold.after
            created_fields["after_run_id"] = hold.after_run_id
            created_fields["hold_until"] = hold.hold_until
        # WR-OWN-8: the environment key the run holds a lease on, when it holds one; absent
        # otherwise, so a run that declares no environment writes the same row as before
        lease_key = plan.lease_set[0] if plan.lease_set else None
        if lease_key is not None:
            created_fields[lease.LEASE_KEY_FIELD] = lease_key
        created = ledger.append("created", **created_fields)
        if hold is not None:
            ledger.append("held", run_id=run_id, after_run_id=hold.after_run_id)
        _admission_step("created")

        if req.idempotency_key is not None and key_entry is not None:
            keys.claim(home, req.idempotency_key, key_entry)
        _admission_step("key")

        write_marker(
            home,
            run_id,
            {
                "owner": ownership.server_id,
                "month": month_dir.name,
                "state": "held" if hold is not None else "queued",
                "lease_key": lease_key,
                "deadline": deadline.timestamp(),
                "arrival": created["at"],
            },
        )
        if req.callback is not None:
            # the run's callback.json (pending) and home/callbacks/pending/<run_id>, so a restart
            # still sends it
            callbacks.write_admitted(home, building, run_id, req.callback)
        _admission_step("marker")

        os.rename(building, run_dir)  # (d) the commit point
        _admission_step("d")
        fsync_dir(month_dir)
    except BaseException:
        os.close(owner_fd)  # what the process's death would do: the reaper owns the debris
        raise
    ownership.adopt(run_id, owner_fd)

    return AdmittedRun(
        run_id=run_id,
        spec_hash=spec_hash,
        lease_key=lease_key,
        deadline_epoch=deadline.timestamp(),
        run_dir=run_dir,
        arrival=pools.epoch(created["at"]),
        held=hold is not None,
        credentials=credentials,
    )
