"""Pin-aware retention and garbage collection (R-OPS-1–4; purge design 2026-12-03).

A run's footprint has three tiers: scratch (`work/`, reclaimed when the run settles, by its
drop_scratch policy), artifacts (`artifact_days`, or a pin) and the record (`metadata_days`, a
pin, a live key or a pending callback). Every deletion is decided under a short lock and detached
by a rename to a dot name, then deleted outside the lock (design section 0); every pass sweeps the
dot names a crash between the two steps leaves.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import os
import random
import secrets
import shutil
import stat
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue

from trestle.server import callbacks
from trestle.server.config import RetentionConfig, TrestleConfig, load_config
from trestle.server.home import (
    GC_LOCK,
    SNAPSHOTS_LOCK,
    file_lock,
    locks_dir,
    marker_path,
    served_snapshots,
    try_lock,
)
from trestle.server.idempotency import forget_run, legacy_expires_at, read_entries
from trestle.server.ledger import RunLedger, evidence_dir, iter_run_dirs, ledger_path, work_dir
from trestle.server.pins import PinStore
from trestle.server.recovery import find_run_dir, sweep_run_dir

SNAPSHOT_GRACE_S = 3600.0
PURGE_WAIT_S = 120.0
_PURGE_RETRY_S = 0.05

WORK_TRASH = ".work-trash"
DEL_PREFIX = ".del-"
GC_PREFIX = ".gc-"

DROP_SCRATCH_ON_SUCCESS = "on_success"
DROP_SCRATCH_ALWAYS = "always"
DROP_SCRATCH_NEVER = "never"
DROP_SCRATCH_POLICIES = frozenset(
    {DROP_SCRATCH_ON_SUCCESS, DROP_SCRATCH_ALWAYS, DROP_SCRATCH_NEVER}
)

KEPT_LIVE = "live"
KEPT_PINNED = "pinned"
KEPT_KEY_LIVE = "key live"
KEPT_CALLBACK = "callback pending"
KEPT_FAILURE_WINDOW = "failure window"
KEPT_DROP_NEVER = "drop_scratch never"
# held by `keep_work_hours` (succeeded or "always"): the cap's first tier, not a reported reason
_HELD_FLOOR = "keep window"

DROP_NOT_FOUND = "not_found"
DROP_NOT_SETTLED = "not_settled"
DROP_PINNED = "pinned"

PURGE_BUSY_MESSAGE = (
    "a GC pass is running (the first pass after an upgrade can take minutes); try again shortly"
)


class GCBusy(Exception):
    """`purge` waited `wait_s` for `locks/gc.lock` and another GC still held it."""


@dataclass(frozen=True)
class GCReport:
    runs_examined: int = 0
    runs_removed: int = 0
    artifacts_collected: int = 0
    snapshots_removed: int = 0
    orphans_swept: int = 0
    bytes_freed: int = 0
    storage_bytes: int = 0
    capped: bool = False
    skipped: bool = False  # another GC held locks/gc.lock
    work_dirs_removed: int = 0
    scratch_bytes_freed: int = 0
    kept: dict[str, int] = field(default_factory=dict)  # reason -> count
    trash_swept: int = 0  # dot names a crash between detach and delete left

    def as_dict(self) -> dict[str, object]:
        out = dataclasses.asdict(self)
        out["kept"] = dict(self.kept)
        return out


@dataclass(frozen=True)
class RemoveOutcome:
    removed: bool
    reason: str | None = None  # why it was kept
    bytes_freed: int = 0


# --- sizes ---------------------------------------------------------------------------------------


def dir_size(path: Path) -> int:
    """Bytes of the regular files under `path` (or of `path` itself), symlinks not followed. A file
    or directory that vanishes mid-walk is skipped, never raised (design section 2: a pass walks
    live runs' `work/tmp` and trees the reclaimer is deleting)."""
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size if stat.S_ISREG(st.st_mode) else 0
    total = 0
    stack = [os.fspath(path)]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:  # vanished mid-walk, or unreadable (a plugin's mode-000 dir)
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return total


def _rmtree(path: Path) -> None:
    """`rmtree` that also removes read-only trees (a Go module cache's 0555 dirs): on a failure it
    makes the parent writable and retries once; whatever still fails is left, never raised."""

    def retry(func: Callable[..., object], target: str, _exc: BaseException) -> None:
        with contextlib.suppress(OSError):
            parent = os.path.dirname(target)
            os.chmod(parent, os.stat(parent).st_mode | stat.S_IRWXU)
            if func in (os.rmdir, os.unlink, os.remove):
                func(target)
            elif func in (os.scandir, os.open, os.listdir):
                os.chmod(target, os.stat(target).st_mode | stat.S_IRWXU)
                shutil.rmtree(target, ignore_errors=True)

    shutil.rmtree(path, onexc=retry)


def _remove_path(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        _rmtree(path)
    else:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


# --- the predicate and the scratch policy --------------------------------------------------------


def is_settled(home: Path, run_dir: Path, ledger: RunLedger | None = None) -> bool:
    """A run is settled when it has no live marker, a terminal row and `evidence_finalized` (the
    reaper's test): only then may its scratch, or the run, go."""
    if marker_path(home, run_dir.name).exists():
        return False
    if ledger is None:
        ledger = RunLedger.open(ledger_path(run_dir))
    return ledger.terminal_state() is not None and ledger.has_kind("evidence_finalized")


def drop_scratch_policy(ledger: RunLedger) -> str:
    """The run's `created.drop_scratch`; absent or unknown reads as "on_success"."""
    created = ledger.last_kind("created")
    value = created.get("drop_scratch") if created is not None else None
    return (
        value
        if isinstance(value, str) and value in DROP_SCRATCH_POLICIES
        else DROP_SCRATCH_ON_SUCCESS
    )


def _scratch_hold(
    ledger: RunLedger,
    retention: RetentionConfig,
    reference: float,
    now: float,
    *,
    ignore_keep: bool,
) -> str | None:
    """Why a settled, run-unpinned run's `work/` stays now, or None when it may go. "always" and a
    succeeded "on_success" run go after `keep_work_hours`; a failed "on_success" run after
    `keep_failed_work_hours`; "never" stays to metadata expiry or the cap. `ignore_keep` (purge)
    overrides all three."""
    if ignore_keep:
        return None
    policy = drop_scratch_policy(ledger)
    if policy == DROP_SCRATCH_NEVER:
        return KEPT_DROP_NEVER
    age_h = (now - reference) / 3600.0
    if policy == DROP_SCRATCH_ON_SUCCESS and ledger.terminal_state() != "succeeded":
        window = retention.keep_failed_work_hours
        return KEPT_FAILURE_WINDOW if window and age_h < window else None
    if retention.keep_work_hours and age_h < retention.keep_work_hours:
        return _HELD_FLOOR
    return None


# --- scratch -------------------------------------------------------------------------------------


def reclaim_scratch(
    home: Path,
    run_dir: Path,
    *,
    now: float | None = None,
    ignore_keep: bool = False,
    config: TrestleConfig | None = None,
) -> int:
    """Remove a settled run's `work/` when its drop_scratch policy allows (bytes freed; 0 when the
    run is not settled, is pinned by run id, is inside its keep window, or another deleter got there
    first). Re-checks everything from disk, so a stale or duplicate call is harmless."""
    path = ledger_path(run_dir)
    if not path.exists():
        return 0
    ledger = RunLedger.open(path)
    if not is_settled(home, run_dir, ledger):
        return 0
    cfg = config or load_config(home)
    current = time.time() if now is None else now
    reference = _run_reference_time(run_dir, ledger, current)
    if _scratch_hold(ledger, cfg.retention, reference, current, ignore_keep=ignore_keep):
        return 0
    freed = _reclaim(home, run_dir, _run_id(run_dir, ledger))
    return freed if isinstance(freed, int) else 0


def drop_run_scratch(home: Path, run_id: str) -> int | str:
    """An agent's "I am done with this run": reclaim a settled run's `work/` now, whatever its
    drop_scratch policy. Bytes freed, or a reason: "not_found", "not_settled", "pinned". Never
    touches `evidence/`."""
    run_dir = find_run_dir(home, run_id)
    if run_dir is None:
        return DROP_NOT_FOUND
    ledger = RunLedger.open(ledger_path(run_dir))
    if not ledger.has_kind("created"):
        return DROP_NOT_FOUND
    if not is_settled(home, run_dir, ledger):
        return DROP_NOT_SETTLED
    freed = _reclaim(home, run_dir, _run_id(run_dir, ledger))
    if freed == KEPT_PINNED:
        return DROP_PINNED
    if freed == KEPT_LIVE:
        return DROP_NOT_SETTLED
    return freed


def _reclaim(home: Path, run_dir: Path, run_id: str, *, size: int | None = None) -> int | str:
    """Detach `work/` to `.work-trash` under `pins.lock` (re-checking the run pin and marker
    there), then delete it outside the lock. Bytes freed, or the reason it stayed."""
    work = work_dir(run_dir)
    trash = run_dir / WORK_TRASH
    with PinStore.open(home).locked() as store:
        if store.is_pinned(run_id):
            return KEPT_PINNED
        if marker_path(home, run_dir.name).exists():
            return KEPT_LIVE
        try:
            os.rename(work, trash)
        except OSError:  # gone (another deleter), or a stale trash in the way (the pass sweeps it)
            return 0
    return _delete_trash(trash, size=size)


def _delete_trash(trash: Path, *, size: int | None = None) -> int:
    """Claim a detached `.work-trash` by renaming it to a name this process owns (one claimer
    wins, so two deleters never count the same bytes), size it and delete it."""
    claimed = trash.with_name(f"{WORK_TRASH}.{os.getpid()}.{secrets.token_hex(4)}")
    try:
        os.rename(trash, claimed)
    except OSError:
        return 0
    freed = dir_size(claimed) if size is None else size
    _rmtree(claimed)
    return max(0, freed - dir_size(claimed))  # only bytes actually gone


def _claim_owner_alive(name: str) -> bool:
    """A claimed trash name (`.work-trash.<pid>.<hex>`) whose claiming process still runs is being
    deleted now; any other is a crash's leftover."""
    parts = name.split(".")
    try:
        pid = int(parts[2])
    except (IndexError, ValueError):
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# --- whole runs ----------------------------------------------------------------------------------


def remove_run(
    home: Path,
    run_dir: Path,
    *,
    config: TrestleConfig | None = None,
    now: float | None = None,
    ledger: RunLedger | None = None,
    size: int | None = None,
    dry_run: bool = False,
) -> RemoveOutcome:
    """Remove a whole settled run, unless a safety rule keeps it (design section 4): not settled
    (`live`), pinned by id or through an artifact (`pinned`), its idempotency key still live
    (`key live`), or a pending callback while its terminal row is younger than `metadata_days`
    (`callback pending`). Detached to `runs/<month>/.del-<run_id>` under `pins.lock` (pins
    re-checked there), deleted outside it; its key entry leaves the key's file."""
    cfg = config or load_config(home)
    current = time.time() if now is None else now
    if ledger is None:
        ledger = RunLedger.open(ledger_path(run_dir))
    if not is_settled(home, run_dir, ledger):
        return RemoveOutcome(False, KEPT_LIVE)
    run_id = _run_id(run_dir, ledger)
    pins = PinStore.open(home)
    if pins.is_pinned(run_id) or _run_has_pinned_artifact(run_dir, ledger, pins):
        return RemoveOutcome(False, KEPT_PINNED)
    if _key_live(home, ledger, run_id, cfg, current):
        return RemoveOutcome(False, KEPT_KEY_LIVE)
    reference = _run_reference_time(run_dir, ledger, current)
    if (
        callbacks.marker_path(home, run_id).exists()
        and current - reference < cfg.retention.metadata_days * 86400.0
    ):
        return RemoveOutcome(False, KEPT_CALLBACK)
    freed = dir_size(run_dir) if size is None else size
    if dry_run:
        return RemoveOutcome(True, None, freed)
    target = run_dir.parent / f"{DEL_PREFIX}{run_dir.name}"
    if target.exists():  # a crash's leftover of the same run (cannot be: ids are unique) or junk
        _rmtree(target)
    with PinStore.open(home).locked() as store:
        if store.is_pinned(run_id) or _run_has_pinned_artifact(run_dir, ledger, store):
            return RemoveOutcome(False, KEPT_PINNED)
        try:
            os.rename(run_dir, target)
        except OSError:
            return RemoveOutcome(False, None)
    _rmtree(target)
    created = ledger.last_kind("created")
    key = created.get("idempotency_key") if created is not None else None
    if isinstance(key, str) and key:  # its entry leaves the key's file (Problem B)
        forget_run(home, key, run_id)
    return RemoveOutcome(True, None, freed)


def _key_live(home: Path, ledger: RunLedger, run_id: str, cfg: TrestleConfig, now: float) -> bool:
    """Whether a retry with the run's idempotency key would still join it: the key file entry's
    expiry; with no entry, the `created` row's `key_expires_at`; with neither (v0.3.0),
    `legacy_expires_at(created.at, idempotency_ttl_s)`, as `rebuild_keys` computes it."""
    from trestle.server.pool import epoch

    created = ledger.last_kind("created")
    key = created.get("idempotency_key") if created is not None else None
    if created is None or not isinstance(key, str) or not key:
        return False
    expires: float | None = None
    for entry in read_entries(home, key):
        if entry.run_id == run_id:
            expires = entry.key_expires_at
            break
    if expires is None:
        raw = created.get("key_expires_at")
        if isinstance(raw, int | float) and not isinstance(raw, bool):
            expires = float(raw)
    if expires is None:
        expires = legacy_expires_at(epoch(created.get("at")), cfg.idempotency_ttl_s)
    return expires > now


# --- the pass ------------------------------------------------------------------------------------


def run_gc(
    home: Path,
    config: TrestleConfig | None = None,
    *,
    now: float | None = None,
) -> GCReport:
    """One GC pass: scratch by policy, expired artifacts and runs (with the safety rules),
    unreferenced snapshots past their grace, crash trash, then the storage cap. One GC at a time
    per home: `locks/gc.lock` is taken non-blocking, and a GC that finds it held does nothing
    (`skipped`). The service's `GCLoop` calls it every `gc_interval_minutes`; `doctor --gc` and
    `recover` call it too; `purge` runs the same pass with its own options."""
    with file_lock(locks_dir(home) / GC_LOCK, blocking=False) as held:
        if not held:
            return GCReport(skipped=True)
        return _GCPass(home, config or load_config(home), now=now).run()


def purge(
    home: Path,
    *,
    older_than_s: float | None = None,
    all_runs: bool = False,
    dry_run: bool = False,
    wait_s: float = PURGE_WAIT_S,
    config: TrestleConfig | None = None,
    now: float | None = None,
) -> GCReport:
    """`trestle purge`: a GC pass that reclaims every settled run's scratch now (ignoring
    drop_scratch policies and `keep_work_hours`), plus whole settled runs whose terminal row is
    older than `older_than_s`, or every settled run (`all_runs`). The safety rules still hold.
    `dry_run` computes the same report and removes nothing. Waits up to `wait_s` for `gc.lock`,
    then raises `GCBusy`."""
    if older_than_s is not None and older_than_s < 0:
        raise ValueError("older_than_s must be >= 0")
    cfg = config or load_config(home)
    deadline = time.monotonic() + wait_s
    path = locks_dir(home) / GC_LOCK
    while True:
        fd = try_lock(path)
        if fd is not None:
            break
        if time.monotonic() >= deadline:
            raise GCBusy(PURGE_BUSY_MESSAGE)
        time.sleep(_PURGE_RETRY_S)
    try:
        return _GCPass(
            home,
            cfg,
            now=now,
            ignore_keep=True,
            older_than_s=older_than_s,
            all_runs=all_runs,
            dry_run=dry_run,
        ).run()
    finally:
        os.close(fd)


@dataclass
class _CapItem:
    order: float
    size: int
    act: Callable[[], int]  # frees and returns bytes freed (0 when it could not)
    scratch: bool


class _GCPass:
    """One walk of runs/ and snapshots/: every byte is measured once, the storage total counts
    everything (live, pinned and dot dirs included), and the cap works from the candidates the
    walk gathered and a running total."""

    def __init__(
        self,
        home: Path,
        cfg: TrestleConfig,
        *,
        now: float | None,
        ignore_keep: bool = False,
        older_than_s: float | None = None,
        all_runs: bool = False,
        dry_run: bool = False,
    ) -> None:
        self.home = home
        self.cfg = cfg
        self.now = time.time() if now is None else now
        self.ignore_keep = ignore_keep
        self.older_than_s = older_than_s
        self.all_runs = all_runs
        self.dry_run = dry_run
        self.pins = PinStore.open(home)
        self.kept: Counter[str] = Counter()
        self._reasons: set[str] | None = None
        self.storage = 0
        self.runs_examined = 0
        self.runs_removed = 0
        self.artifacts_collected = 0
        self.orphans_swept = 0
        self.bytes_freed = 0
        self.work_dirs_removed = 0
        self.scratch_bytes_freed = 0
        self.trash_swept = 0
        self.snapshots_removed = 0
        # the cap's tiers: scratch eligible now, then failed / "never" scratch, then artifacts
        self.cap_scratch_now: list[_CapItem] = []
        self.cap_scratch_held: list[_CapItem] = []
        self.cap_artifacts: list[_CapItem] = []

    def run(self) -> GCReport:
        # the snapshots runs name (dot dirs too: an admission in flight, a run in trash), and
        # those live servers serve (their lock files, v0.3.1)
        self._walk_runs()
        # read after the runs walk, which can take minutes: a run admitted meanwhile names its
        # snapshot here (a stale set could remove a queued run's snapshot)
        referenced = _referenced_snapshot_ids(self.home) | served_snapshots(self.home)
        self._walk_snapshots(referenced)
        capped = self._enforce_cap()
        return GCReport(
            runs_examined=self.runs_examined,
            runs_removed=self.runs_removed,
            artifacts_collected=self.artifacts_collected,
            snapshots_removed=self.snapshots_removed,
            orphans_swept=self.orphans_swept,
            bytes_freed=self.bytes_freed,
            storage_bytes=max(self.storage, 0),
            capped=capped,
            work_dirs_removed=self.work_dirs_removed,
            scratch_bytes_freed=self.scratch_bytes_freed,
            kept=dict(self.kept),
            trash_swept=self.trash_swept,
        )

    # -- runs/ --

    def _walk_runs(self) -> None:
        runs_root = self.home / "runs"
        for month_dir in _children(runs_root):
            if not month_dir.is_dir() or month_dir.name.startswith("."):
                self.storage += dir_size(month_dir)
                continue
            removed_any = False
            for entry in _children(month_dir):
                if entry.name.startswith(DEL_PREFIX) and entry.is_dir():
                    self._free_trash(entry)
                    removed_any = True
                elif entry.name.startswith(".") or not entry.is_dir():
                    self.storage += dir_size(entry)  # an admission in flight, a stray file
                else:
                    removed_any |= self._run(entry)
            if removed_any and not self.dry_run:
                with contextlib.suppress(OSError):
                    month_dir.rmdir()  # only when empty; an admission's mkdir(parents) recreates it

    def _free_trash(self, path: Path) -> None:
        size = dir_size(path)
        self.trash_swept += 1
        self.bytes_freed += size
        if not self.dry_run:
            _remove_path(path)

    def _run(self, run_dir: Path) -> bool:
        """One run directory; True when the directory itself went. Each reason a run was kept
        counts once for it."""
        self._reasons = set()
        try:
            return self._run_inner(run_dir)
        finally:
            reasons, self._reasons = self._reasons, None
            self.kept.update(reasons or ())

    def _keep(self, reason: str) -> None:
        if self._reasons is not None:
            self._reasons.add(reason)
        else:
            self.kept[reason] += 1

    def _run_inner(self, run_dir: Path) -> bool:
        sizes = _measure_run(run_dir)
        if marker_path(self.home, run_dir.name).exists():
            self.storage += sizes.total  # a live run's files, work/tmp included, are its owner's
            self._keep(KEPT_LIVE)
            return False
        path = ledger_path(run_dir)
        if not path.exists():
            if not self.dry_run:
                sweep_run_dir(run_dir)
            self.orphans_swept += 1
            self.bytes_freed += sizes.total
            return True
        ledger = RunLedger.open(path)
        if not is_settled(self.home, run_dir, ledger):
            self.storage += sizes.total
            self._keep(KEPT_LIVE)
            return False
        self.runs_examined += 1
        remaining = sizes.total
        for trash, size in sizes.trash:
            if trash.name == WORK_TRASH:
                freed = size if self.dry_run else _delete_trash(trash, size=size)
            elif _claim_owner_alive(trash.name):
                continue  # another deleter is on it now
            else:
                freed = size
                if not self.dry_run:
                    _remove_path(trash)
            self.trash_swept += 1
            self.bytes_freed += freed
            remaining -= size
        run_id = _run_id(run_dir, ledger)
        if self.pins.is_pinned(run_id):
            self._keep(KEPT_PINNED)
            self.storage += remaining
            return False

        reference = _run_reference_time(run_dir, ledger, self.now)
        age_s = self.now - reference
        force_artifacts = False
        if self._whole_run_due(age_s):
            outcome = remove_run(
                self.home,
                run_dir,
                config=self.cfg,
                now=self.now,
                ledger=ledger,
                size=remaining,
                dry_run=self.dry_run,
            )
            if outcome.removed:
                self.runs_removed += 1
                self.bytes_freed += outcome.bytes_freed
                return True
            if outcome.reason is not None:
                self._keep(outcome.reason)
            # a run kept through a pinned artifact keeps its record and that artifact only
            force_artifacts = outcome.reason == KEPT_PINNED and self._purge_due(age_s)

        remaining -= self._artifacts(run_dir, ledger, sizes, age_s, force=force_artifacts)
        remaining -= self._scratch(run_dir, run_id, ledger, sizes, reference)
        self.storage += remaining
        return False

    def _purge_due(self, age_s: float) -> bool:
        return self.all_runs or (self.older_than_s is not None and age_s >= self.older_than_s)

    def _whole_run_due(self, age_s: float) -> bool:
        return age_s >= self.cfg.retention.metadata_days * 86400.0 or self._purge_due(age_s)

    def _artifacts(
        self, run_dir: Path, ledger: RunLedger, sizes: _RunSizes, age_s: float, *, force: bool
    ) -> int:
        """Collect a run's due, unpinned artifacts; gather the rest as cap candidates. Returns the
        bytes freed. Artifact trash (`.gc-*`) was swept with the run's."""
        freed_total = 0
        retention = self.cfg.retention
        abandoned = _abandoned_artifact_ids(ledger)
        artifacts_dir = evidence_dir(run_dir) / "artifacts"
        for record in ledger.records:
            if record.get("kind") != "artifact_available":
                continue
            artifact_id = str(record.get("artifact_id", ""))
            if not artifact_id or artifact_id not in sizes.artifacts:
                continue
            if self.pins.is_pinned(artifact_id):
                continue
            size = sizes.artifacts.pop(artifact_id)
            if artifact_id in abandoned:
                due = age_s / 3600.0 >= retention.abandoned_hours
            else:
                due = age_s / 86400.0 >= retention.artifact_days
            path = artifacts_dir / artifact_id
            if due or force:
                freed = self._remove_artifact(path, run_dir.name, artifact_id, size)
                if freed:
                    self.artifacts_collected += 1
                    self.bytes_freed += freed
                    freed_total += freed
                    continue
            self.cap_artifacts.append(
                _CapItem(
                    order=_mtime(path, self.now),
                    size=size,
                    act=functools.partial(
                        self._remove_artifact, path, run_dir.name, artifact_id, size
                    ),
                    scratch=False,
                )
            )
        return freed_total

    def _remove_artifact(self, path: Path, run_id: str, artifact_id: str, size: int) -> int:
        if self.dry_run:
            return size
        trash = path.with_name(f"{GC_PREFIX}{artifact_id}")
        with PinStore.open(self.home).locked() as store:
            # a pin taken mid-pass wins, on the run as on the artifact (design section 4)
            if store.is_pinned(run_id) or store.is_pinned(artifact_id):
                return 0
            try:
                os.rename(path, trash)
            except OSError:
                return 0
        _remove_path(trash)
        return size

    def _scratch(
        self,
        run_dir: Path,
        run_id: str,
        ledger: RunLedger,
        sizes: _RunSizes,
        reference: float,
    ) -> int:
        if sizes.work is None:
            return 0
        size = sizes.work
        hold = _scratch_hold(
            ledger, self.cfg.retention, reference, self.now, ignore_keep=self.ignore_keep
        )
        if hold is None:
            return self._take_scratch(run_dir, run_id, size)
        if hold != _HELD_FLOOR:
            self._keep(hold)
        item = _CapItem(
            order=reference,
            size=size,
            act=functools.partial(self._take_scratch, run_dir, run_id, size),
            scratch=True,
        )
        (self.cap_scratch_now if hold == _HELD_FLOOR else self.cap_scratch_held).append(item)
        return 0

    def _take_scratch(self, run_dir: Path, run_id: str, size: int) -> int:
        if self.dry_run:
            freed = size
        else:
            outcome = _reclaim(self.home, run_dir, run_id, size=size)
            if not isinstance(outcome, int):
                self._keep(outcome)
                return 0
            freed = outcome
        if freed:
            self.work_dirs_removed += 1
            self.scratch_bytes_freed += freed
            self.bytes_freed += freed
        return freed

    # -- snapshots/ --

    def _walk_snapshots(self, referenced: set[str]) -> None:
        root = self.home / "snapshots"
        for snap_dir in _children(root):
            size = dir_size(snap_dir)
            if snap_dir.name.startswith(GC_PREFIX):
                self._free_trash(snap_dir)
                continue
            if snap_dir.name.startswith(".") or not snap_dir.is_dir():
                self.storage += size
                continue
            if snap_dir.name in referenced or self._snapshot_young(snap_dir):
                self.storage += size
                continue
            if self._remove_snapshot(snap_dir):
                self.snapshots_removed += 1
                self.bytes_freed += size
            else:
                self.storage += size

    def _snapshot_young(self, snap_dir: Path) -> bool:
        return self.now - _mtime(snap_dir, self.now) < SNAPSHOT_GRACE_S

    def _remove_snapshot(self, snap_dir: Path) -> bool:
        """Under `locks/snapshots.lock` (which `materialize_snapshot` holds around its mkdir and
        utime): re-check that no live server serves it and that it is past the grace, then rename
        it to `.gc-<id>`; delete outside the lock."""
        if self.dry_run:
            return True
        trash = snap_dir.with_name(f"{GC_PREFIX}{snap_dir.name}")
        if trash.exists():
            _rmtree(trash)
        with file_lock(locks_dir(self.home) / SNAPSHOTS_LOCK):
            if snap_dir.name in served_snapshots(self.home) or self._snapshot_young(snap_dir):
                return False
            try:
                os.rename(snap_dir, trash)
            except OSError:
                return False
        _rmtree(trash)
        return True

    # -- the cap --

    def _enforce_cap(self) -> bool:
        """Collect until under `storage_cap_bytes`: scratch eligible now (held only by
        `keep_work_hours`), then failed and "never" runs' scratch, oldest first, then unpinned
        artifacts, oldest first. Pinned runs are never candidates."""
        cap = self.cfg.retention.storage_cap_bytes
        if self.storage <= cap:
            return False
        for tier in (self.cap_scratch_now, self.cap_scratch_held, self.cap_artifacts):
            for item in sorted(tier, key=lambda it: it.order):
                if self.storage <= cap:
                    return True
                freed = item.act()
                if not freed:
                    continue
                if not item.scratch:
                    self.artifacts_collected += 1
                    self.bytes_freed += freed
                self.storage -= item.size
        return True


@dataclass
class _RunSizes:
    total: int = 0
    work: int | None = None  # None: no work/
    artifacts: dict[str, int] = field(default_factory=dict)
    trash: list[tuple[Path, int]] = field(default_factory=list)  # .work-trash*, artifacts/.gc-*


def _measure_run(run_dir: Path) -> _RunSizes:
    """Every byte of a run, each file stat'ed once, split by what the pass may free."""
    sizes = _RunSizes()
    for child in _children(run_dir):
        if child.name == "work":
            sizes.work = dir_size(child)
            sizes.total += sizes.work
        elif child.name.startswith(WORK_TRASH):
            size = dir_size(child)
            sizes.trash.append((child, size))
            sizes.total += size
        elif child.name == "evidence" and child.is_dir():
            for ev_child in _children(child):
                if ev_child.name == "artifacts" and ev_child.is_dir():
                    for artifact in _children(ev_child):
                        size = dir_size(artifact)
                        sizes.total += size
                        if artifact.name.startswith(GC_PREFIX):
                            sizes.trash.append((artifact, size))
                        else:
                            sizes.artifacts[artifact.name] = size
                else:
                    sizes.total += dir_size(ev_child)
        else:
            sizes.total += dir_size(child)
    return sizes


def _children(path: Path) -> list[Path]:
    try:
        return sorted(path.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []


def _mtime(path: Path, fallback: float) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return fallback


def _run_id(run_dir: Path, ledger: RunLedger) -> str:
    if ledger.records:
        return str(ledger.records[0].get("run_id", run_dir.name))
    return run_dir.name


def count_runs(home: Path) -> dict[str, int]:
    """Summarize run terminal states for doctor output."""
    counts: dict[str, int] = {"total": 0}
    for run_dir in iter_run_dirs(home):
        path = ledger_path(run_dir)
        if not path.exists():
            continue
        counts["total"] += 1
        ledger = RunLedger.open(path)
        state = ledger.projected_state()
        counts[state] = counts.get(state, 0) + 1
    return counts


def _referenced_snapshot_ids(home: Path) -> set[str]:
    import json

    refs: set[str] = set()
    # an admission in flight (`.adm-`) names its snapshot too: keep it; a run in trash (`.del-`)
    # keeps its snapshot until the next pass, harmlessly
    for month_dir in _children(home / "runs"):
        if not month_dir.is_dir():
            continue
        for run_dir in _children(month_dir):
            spec_path = evidence_dir(run_dir) / "spec.json"
            try:
                spec = json.loads(spec_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            snapshot_id = spec.get("snapshot_id") if isinstance(spec, dict) else None
            if isinstance(snapshot_id, str) and snapshot_id:
                refs.add(snapshot_id)
    return refs


def _run_reference_time(run_dir: Path, ledger: RunLedger, fallback: float) -> float:
    terminal = ledger.last_kind("execution_ended") or ledger.last_kind("interrupted")
    if terminal is not None:
        at = terminal.get("at")
        if isinstance(at, str):
            try:
                dt = datetime.fromisoformat(at.replace("Z", "+00:00"))
                return dt.timestamp()
            except ValueError:
                pass
    return _mtime(run_dir, fallback)


def _run_has_pinned_artifact(run_dir: Path, ledger: RunLedger, pins: PinStore) -> bool:
    for record in ledger.records:
        if record.get("kind") != "artifact_available":
            continue
        artifact_id = str(record.get("artifact_id", ""))
        if artifact_id and pins.is_pinned(artifact_id):
            return True
    return False


def _abandoned_artifact_ids(ledger: RunLedger) -> set[str]:
    declared = {
        str(item.get("artifact_id", ""))
        for item in ledger.records
        if item.get("kind") == "artifact_declared"
    }
    available = {
        str(item.get("artifact_id", ""))
        for item in ledger.records
        if item.get("kind") == "artifact_available"
    }
    return {artifact_id for artifact_id in declared if artifact_id and artifact_id not in available}


# --- the service's workers -----------------------------------------------------------------------


class ScratchReclaimer:
    """One daemon thread per server reclaiming settled runs' scratch seconds after they end (design
    section 1). Fed by `Ownership.on_released` and `Reaper.on_finished`; each entry re-checks the
    predicate and policy from disk, so stale or duplicate entries are harmless."""

    def __init__(self, home: Path, config: TrestleConfig | None = None) -> None:
        self.home = home
        self.config = config
        self.last_error: str | None = None
        self._queue: Queue[str | None] = Queue()
        self._thread: threading.Thread | None = None

    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._work, name="trestle-scratch-reclaimer", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        thread, self._thread = self._thread, None
        if thread is None:
            return
        self._queue.put(None)
        thread.join(timeout)

    def enqueue(self, run_id: str) -> None:
        self._queue.put(run_id)

    def idle(self, timeout: float = 5.0) -> bool:
        """Whether the queue drained within `timeout` (for tests and doctor)."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)
        return True

    def _work(self) -> None:
        while True:
            try:
                run_id = self._queue.get(timeout=1.0)
            except Empty:
                continue
            try:
                if run_id is None:
                    return
                run_dir = find_run_dir(self.home, run_id)
                if run_dir is not None:
                    reclaim_scratch(self.home, run_dir, config=self.config)
            except Exception as exc:  # noqa: BLE001 (one run's failure never stops the worker)
                self.last_error = f"{run_id}: {exc}"
            finally:
                self._queue.task_done()


def _default_gc(home: Path, config: TrestleConfig | None) -> GCReport:
    return run_gc(home, config)


class GCLoop:
    """The in-service GC (design section 2): `run_gc` every `retention.gc_interval_minutes` with
    ±10% jitter, the first pass 1-5 minutes after start; 0 disables it. With several servers on
    one home, `gc.lock` makes the extra passes no-ops. A raised pass is logged and retried next
    interval."""

    def __init__(
        self,
        home: Path,
        config: TrestleConfig | None = None,
        *,
        interval_s: float | None = None,
        first_delay_s: float | None = None,
        run: Callable[[Path, TrestleConfig | None], GCReport] | None = None,
    ) -> None:
        self.home = home
        self.config = config
        if interval_s is None:
            cfg = config or load_config(home)
            interval_s = cfg.retention.gc_interval_minutes * 60.0
        self.interval_s = float(interval_s)
        self.first_delay_s = (
            random.uniform(60.0, 300.0) if first_delay_s is None else float(first_delay_s)
        )
        self._run = run or _default_gc
        self.last_pass_at: float | None = None
        self.last_result: dict[str, object] | None = None
        self.last_error: str | None = None
        self.passes = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return self.interval_s > 0

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="trestle-gc", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout)

    def state(self) -> dict[str, object]:
        return {
            "interval_s": self.interval_s,
            "enabled": self.enabled,
            "last_pass_at": self.last_pass_at,
            "last_result": self.last_result,
            "last_error": self.last_error,
        }

    def _loop(self) -> None:
        delay = self.first_delay_s
        while not self._stop.wait(delay):
            self._pass()
            delay = self.interval_s * random.uniform(0.9, 1.1)

    def _pass(self) -> None:
        try:
            report = self._run(self.home, self.config)
        except Exception as exc:  # noqa: BLE001 (a raised pass is retried next interval)
            self.last_error = f"{type(exc).__name__}: {exc}"
            print(f"trestle gc: pass failed: {self.last_error}", file=sys.stderr)
        else:
            self.last_result = report.as_dict()
            self.last_error = None
        finally:
            self.passes += 1
            self.last_pass_at = time.time()
