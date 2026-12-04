# Design: purging the Trestle home (scratch at run end, a GC that runs, `trestle purge`)

**Status:** ready for implementation (three review rounds; r1: 2 blocking, 8 should-fix, 3 nits;
r2: 2 blocking, 4 should-fix, 2 nits; r3: 3 should-fix, 2 nits; all addressed, see "Review log")
**Date:** 2026-12-03
**Related:** `trestle/server/gc.py` (R-OPS-1–4), `trestle/server/home.py` (`Ownership.release`,
`file_lock`), `trestle/server/reaper.py`, `trestle/server/main.py` (`Kernel.start_service`),
`trestle/server/conductor.py` (`promote_outputs`), `trestle/server/snapshots.py`,
`trestle/server/idempotency.py`, `trestle/server/callbacks.py`.

## The problem

`~/.trestle` is 17 GB on the operator's machine, 99.9% of it in `runs/<month>/<run>/work/`.
A run's `evidence/` is ~76 KB; its `work/` is ~700 MB (`work/tmp/part*` from the plugin).

Nothing reclaims it (all four confirmed in review):

1. **GC never runs by itself.** `run_gc` is called only from `doctor.py:151` (`doctor --gc`) and
   `doctor.py:356` (`recover`).
2. **GC keeps `work/` of finished runs.** `_sweep_orphan_tmp` removes `work/tmp` entries older than
   24 h; `work/outputs` and `work/artifact-staging` stay until the run's `metadata_days` (180).
3. **The storage cap cannot be met.** `_enforce_storage_cap` counts `runs/` + `snapshots/` (work
   included) but deletes only artifacts; and its loop re-walks the whole tree per deletion
   (`gc.py:318`).
4. **No operator verb.** Freeing space means `doctor --gc` or `rm -rf`, which ignores pins, live
   runs, idempotency keys and pending callbacks.

## Facts the design rests on

- **The predicate.** A run's scratch may go when it is **settled**: no live marker
  (`home/live/<run_id>`), `ledger.terminal_state() is not None`, and the ledger has
  `evidence_finalized` (the test the reaper uses, `reaper.py:140`). Today's GC checks only "no
  marker" (`gc.py:68`); the invariant holds (marker written before the commit rename,
  `admission.py:847-865`; removed only after the terminal row, `home.py:409-417`,
  `reaper.py:140,167`; `init --upgrade` gives legacy non-terminal runs a marker), but deleting all of
  `work/` is a bigger act, so the code checks all three explicitly.
- **Settled implies promoted.** Promotion runs before the terminal row (`conductor.py:369-401`).
- **Nothing reads a settled run's `work/`.** Query, fetch, answer, callbacks, chain and workflow
  read `evidence/`; child vertices live inside the root run dir (`answer.py:729`), so there are no
  cross-run reads; `cancel.flag` / `release_point.flag` matter only while live.
- **What is lost.** Files `promote_outputs` refused (over `max_artifact_count` /
  `max_artifact_bytes`, or binaries holding a declared secret, `conductor.py:521-536`) and all of a
  reaped run that declared secrets (not promoted, `reaper.py:155`) survive today in `work/` for 180
  days. Under this design they go when the run settles. No API reads them; they were reachable only
  by hand. This is intended (a reaped secret-holding run's `work/` is unscrubbed) and goes in the
  release note.
- **Walkers.** Every walker uses `iter_run_dirs`, which skips dot names, so admission debris
  (`.adm-*`, the reaper's) is never touched by these rules.
- **Locks.** One GC per home: `locks/gc.lock`. `file_lock(blocking=True)` blocks with no timeout
  (`home.py:236-249`); `admission_lock` shows the bounded pattern (non-blocking retry to a deadline).

## Agents: cleanup without asking (decision 2026-12-04)

The operator's direction: the regular cleanup must need nothing from agents, and when it is
easy for agents to say more, they can.

- **Default (agents do nothing):** a run that **succeeds** loses its scratch as soon as it
  settles. A run that fails (failed, cancelled, timed out, crashed, interrupted, worker exit)
  keeps its scratch for `retention.keep_failed_work_hours` (default 168, 7 days, the same as
  artifacts), so an agent or operator can debug it; then the GC removes it.
- **Per-run policy (optional):** `run(..., drop_scratch=...)`, recorded in the `created` row as
  `drop_scratch` only when given (absent reads as the default): `"on_success"` (the default
  above), `"always"` (reclaim even on failure: for noisy jobs whose scratch is never worth
  reading), `"never"` (keep until metadata expiry, a `drop_scratch` call, or the storage cap
  needs the space).
- **Drop scratch (optional):** an MCP tool `drop_scratch(run_id)` for "I'm done with this run": it
  reclaims a settled run's scratch now, whatever its policy. It never touches the run's
  record or artifacts, and refuses a run that is not settled or is pinned
  (`projection.drop_scratch_pinned`). This is the one
  agent-facing deletion; whole-run removal stays operator-only (`trestle purge`).
- The storage cap overrides every policy except pins: (1) scratch eligible now, (2) failed
  and `never` runs' scratch, oldest first, (3) unpinned artifacts.
- "Logs" (the run's `evidence/`: ledger, stdout/stderr capture, result) are small and are
  the run's record: they follow `metadata_days`, not this policy.
- **Names:** first drafted as `cleanup` (values `"keep"`) and a `release` tool; renamed to
  `drop_scratch` / `"never"` because B4-C6 (`tests/core/answer/test_cl_b3_keep.py`) forbids any
  tool parameter or value named keep or cleanup (those mean keeping processes or containers
  alive), and "release" is already Trestle's stop vocabulary (release slice, `release_point`).

This replaces section 1's "scratch goes when the run settles" for failed runs; everything else
in the design (settled predicate, trash convention, safety rules) applies unchanged.

## Design

One model: **a run's footprint has three tiers with three lifetimes.**

| Tier | Path | Lives until |
|---|---|---|
| scratch | `run/work/` | the run settles (+ `retention.keep_work_hours`, default 0) |
| artifacts | `run/evidence/artifacts/<id>` | `artifact_days` (7), or a pin |
| record | the rest of `run/evidence/` | `metadata_days` (180), or a pin, or a live key |

One function owns every deletion rule: `gc.py` gains `reclaim_scratch(home, run_dir, *, now,
ignore_keep=False) -> int` (bytes freed; 0 when the run is not settled, is pinned, or is inside
`keep_work_hours`) and `remove_run(home, run_dir, ...) -> RemoveOutcome` (kept-with-reason or
removed). The release hook, the periodic GC, the cap and `purge` all call these; none deletes on its
own.

### 0. Decide under a lock, delete outside it (the trash convention)

Every deletion is two steps:

1. **Decide and detach, under the relevant short lock**: re-check the rule, then `rename` the
   target to a dot name in the same directory. `work/` → `run/.work-trash`; a whole run →
   `runs/<month>/.del-<run_id>`; a snapshot → `snapshots/.gc-<id>`. A rename is atomic and
   instant, so the lock is held for microseconds, never across an `rmtree`.
2. **Delete outside the lock**: `rmtree` the dot name.

A crash between the steps leaves a dot name, which nothing reads (`iter_run_dirs` and snapshot
lookup skip dot names) and which every GC pass sweeps (`.work-trash` inside run dirs, `.del-*` in
month dirs, `.gc-*` in `snapshots/`). A second deleter that finds the target already renamed does
nothing, so the reclaimer (outside `gc.lock`, intentionally) and a GC pass or `purge` can race
safely: both are idempotent.

### 1. Scratch goes as soon as the run is no longer needed

- A **scratch reclaimer** (one daemon thread per server, a queue) is started in
  `Kernel.start_service`. The worker calls `reclaim_scratch`, which re-checks the predicate from disk,
  so a stale or duplicate queue entry is harmless. Deletion is off the completion path; a run's
  `work/` goes seconds after it ends.
- It is fed through two `None`-safe hooks that `start_service` sets: `Ownership.on_released` (called
  in `Ownership.release` after it removes a terminal run's marker, `home.py:416-417`) and
  `Reaper.on_finished` (called in `_clean_under_lock` for **every** id whose marker it removes,
  `reaper.py:166-167`: dead owners' runs, and runs whose owner wrote the terminal row but hit
  `HomeBusy` in `release`, `home.py:420`). `home.py` and `reaper.py` do not import `gc` (gc already
  imports `home`; no cycle). The start-up reaper pass in `create_kernel` and `reap_home` (`recover`)
  run with no hook; the periodic GC and `recover`'s own `run_gc` cover them.
- `keep_work_hours > 0`: the worker skips; the periodic GC collects it later.
- Anything the queue misses (a crash, a server stopped before the worker ran, a run finalized by
  `trestle recover`) is caught by the periodic GC's scratch rule (section 2), which replaces
  `_sweep_orphan_tmp`.
- **Pins.** A run pinned by run id keeps its `work/` (a pin means "keep this run as it is"). A run
  pinned only through one of its artifacts loses its `work/`; the artifact is in `evidence/`.

### 2. The periodic GC runs in the service

- A `GCLoop` in `gc.py`, started in `Kernel.start_service` (`main.py:70`), never in
  `create_kernel`: CLI kernels (`cli.py:269,277,293`) and tests do not start it. It calls `run_gc`
  every `retention.gc_interval_minutes` (default 60) with ±10% jitter, first pass 1-5 minutes after
  start (not at start: a restart storm should not stack full walks). 0 disables it.
- It stays separate from the reaper's `on_pass`, which is seconds-interval and already chains
  sessions and callbacks (`main.py:85-95`).
- With N servers on one home there are N loops; `gc.lock` (non-blocking for the loop) makes extra
  passes no-ops.
- A raised pass is logged and retried next interval.
- **One walk.** `_run_gc` walks the tree once. The storage total counts **every** byte under
  `runs/` (live runs, pinned runs and dot dirs included) and `snapshots/`, exactly what
  `_home_storage_bytes` counts today; only the cap *candidates* are filtered (settled, unpinned).
  `_home_storage_bytes` and the cap's separate walk go; the cap works from the gathered candidates
  and a running total decremented by bytes freed.
- **Vanishing files.** `_dir_size` tolerates a file or directory that disappears mid-walk
  (`FileNotFoundError` on `stat`/`iterdir` is skipped, not raised; today it raises, `gc.py:335-337`).
  An hourly pass walks live runs' `work/tmp` and dirs the reclaimer is deleting, so this is required.
  `doctor._storage_bytes` (`doctor.py:365-374`), a second unguarded walker that plain `trestle
  doctor` runs against a live service, is replaced by the same tolerant `_dir_size`.
- **Dot names in walkers.** `_referenced_snapshot_ids` also reads `.del-*/evidence/spec.json`
  (`gc.py:161-170`), so a run in trash briefly keeps its snapshot referenced: harmless, it goes
  next pass. The `.del-*` sweep removes a month dir it leaves empty, as `sweep_run_dir` does
  (`recovery.py:126-128`). Nothing else iterates a run dir's own children (`.work-trash` is safe;
  the conductor's `iterdir`/`rglob` touch only live runs' `work/` subdirs). Without `work/`, the steady-state tree is small: no `.gc_done` marker (r1 dropped it:
  it goes stale on unpin or a lowered `artifact_days`, and did not address the real cost).

### 3. The cap collects scratch first

`_enforce_storage_cap`, from the gathered candidates, collects until under cap: (1) `work/` of
settled, run-unpinned runs, oldest first, ignoring `keep_work_hours`; (2) unpinned artifacts, oldest
first (today's rule).

### 4. Safety rules every deletion obeys

- **Pins re-checked at the act.** Pins are read once per pass for planning; the detach step (section
  0) re-reads them under `locks/pins.lock` and renames under that lock. `pin` takes the same lock
  (`pins.py:52`), so a pin either lands before the rename (and wins) or after it. Today `pin` never
  checks that its target exists (`PinStore.pin` always returns True, `pins.py:31-37`;
  `Project.pin` checks only the id's shape, `project.py:469-483`). New: `PinStore.pin` checks
  existence inside `_locked()` (a run id via `find_run_dir`, an artifact id via its file) and
  returns a new not-found outcome when it is missing. Since detach holds the same lock, this is
  race-free: a pin after the rename is refused, never silently accepted. The lock is never held
  across an `rmtree`.
- **Readers caught mid-removal.** `find_run_dir` (`recovery.py:388-396`) and `_run_dir_for`
  (`project.py:546-554`) return a path that goes stale if the dir is renamed to `.del-<id>`
  between resolve and read; `RunLedger.open` then reads `[]` (`fsutil.py:137-138`) and
  `projected_state()` says `queued` (`ledger.py:70-71`), via `query/fs.py:273` and `project.py:136`.
  (Today's `rmtree` has the same window; GC on a timer makes it routine.) New: one helper,
  `open_run(home, run_id)`, resolves and opens; a ledger with no `created` row is `unknown run`.
  Every by-id reader uses it.
- **Live idempotency keys.** A whole run is not removed while its key is live (a retry with that
  key would otherwise get a duplicate execution; keys live up to `max_ttl_s`, 7 days by default,
  `config.py:35`). The expiry comes from the key file entry for the run (`read_entries(home, key)` →
  `KeyEntry.key_expires_at`, `idempotency.py:144`), which upgrade and `doctor --rebuild-keys` fill
  for v0.3.0 rows too; with no entry, `legacy_expires_at(created.at, ttl)` (`idempotency.py:276`),
  as `rebuild_keys` computes it. Kept with reason `key live`. `repeatable` keys need nothing more:
  admission reads only the newest entry and its run dir (`admission.py:436-447`), and a run kept by
  this rule keeps both. Scratch reclaim is unaffected: the key is answered from `evidence/`.
- **Pending callbacks.** A whole run with `home/callbacks/pending/<run_id>` (`callbacks.py:211-216`)
  is not removed (`send` silently drops a run whose dir is gone, `callbacks.py:550-555`). Kept with
  reason `callback pending`, but only until the run's terminal row is older than `metadata_days`:
  on a home no server serves again the marker would otherwise hold the run forever. Scratch reclaim
  is unaffected.
- **Snapshots: a lock and an age floor.** Snapshot GC today removes every snapshot not referenced
  by a run spec or a server lock file, with no age floor (`gc.py:271-285`); `materialize_snapshot`
  writes the directory before `registry.on_change` updates the server's lock file
  (`snapshots.py:214-236`, `main.py:82`, `home.py:465`), and `on_change` fires only after a whole
  refresh batch (`registry.py:168,288-292`). With GC periodic, a fresh publish could lose its
  snapshot; and since `materialize_snapshot` skips writing a `plugin.py` that exists
  (`snapshots.py:216-218`), a re-publish of the same id at the moment of removal would leave the
  registry serving a snapshot with no files until the source changes or the server restarts.
  Fix:
  - a new `locks/snapshots.lock`. `materialize_snapshot` holds it around `mkdir` + `os.utime(snap_dir)`
    only; snapshot GC holds it while it re-checks `served_snapshots` and the dir's mtime and renames
    the dir to `snapshots/.gc-<id>` (section 0). So a materialize either refreshes the mtime before the
    re-check (kept) or runs after the rename (recreates a full dir).
  - `SNAPSHOT_GRACE_S` (3600): a dir whose mtime is younger is kept, covering the gap between
    materialize and `on_change`.
  - snapshot lookups and `_gc_snapshots` skip dot names; GC sweeps `.gc-*` leftovers.

### 5. `trestle purge`

An operator verb over the same functions:

```
trestle purge [--home H] [--dry-run] [--json]   # scratch of every settled run, now
                                                # (ignores keep_work_hours)
trestle purge --older-than 7d                   # + whole settled runs whose terminal row is
                                                #   older than 7 days
trestle purge --all                             # + every settled run
```

- In every mode, never removes: a run that is not settled; a run pinned by id; a pinned artifact
  (a run pinned only through an artifact keeps its record and that artifact, as
  `_run_has_pinned_artifact` does today, `gc.py:86-96`); a run whose key is live; a run with a
  pending callback.
- Removing a whole run removes its idempotency-key entry (`forget_run`, safe since the key has
  expired by the rule above).
- Snapshot collection is the normal GC rule (with the grace), not a purge option: every pass already
  removes unreferenced snapshots, so `--all` adds nothing there.
- **Lock.** Takes `gc.lock` with a bounded wait: non-blocking retry to `PURGE_WAIT_S` (120 s), the
  `admission_lock` pattern. On timeout: "a GC pass is running (the first pass after an upgrade can
  take minutes); try again shortly".
- **Exit codes.** 0 when the purge ran, even if items were kept; 75 (EX_TEMPFAIL) on lock timeout;
  1 on an error (a bad `--older-than`, an unreadable home).
- **Output.** Runs examined; scratch freed (count, bytes); runs removed; artifacts removed;
  snapshots removed; bytes freed; bytes now held; and kept, grouped by reason (`live`, `pinned`,
  `key live`, `callback pending`). `--dry-run` computes the same numbers and removes nothing.
  `--json` emits the `GCReport` fields, `kept` included.
- Works with the service running: the predicate excludes live runs and the lock serializes it with
  the service's GC. No service or MCP API in v1.

`doctor --gc` and `recover` keep calling `run_gc` (they now get the scratch rule and the safety
rules).

### Config

```toml
[retention]
keep_work_hours = 0          # new: scratch kept after a run settles (debugging)
gc_interval_minutes = 60     # new: 0 disables the in-service loop; otherwise >= 1
metadata_days = 180          # unchanged
artifact_days = 7            # unchanged
abandoned_hours = 24         # unchanged
storage_cap_gb = 10          # unchanged
```

- Parsed in the toml `[retention]` block (`config.py:158-175`) and in `with_env_overrides`
  (`config.py:117-131`): `TRESTLE_KEEP_WORK_HOURS`, `TRESTLE_GC_INTERVAL_MINUTES`.
- Validation: both >= 0; `gc_interval_minutes` is 0 or >= 1; a bad value stops the load with a
  message, as other retention values do.
- No home-format change and no migration.

### Reporting

- `GCReport` gains `work_dirs_removed`, `scratch_bytes_freed`, and `kept: dict[str, int]` (reason →
  count).
- `doctor` output (`doctor.py:115-123`) and the `recover` prints (`doctor.py:361`) show them;
  doctor also shows the GC loop's state (interval, last pass time and result) and the reclaimer's
  (queue depth, last error).
- The `run_gc` docstring ("Only `doctor --gc` and `recover` call it") is updated.

## Not doing

- Deleting `work/` synchronously in the conductor's completion path (the queue keeps completion
  latency unchanged and gives one deleter).
- Purging live runs, or "cancel and purge": cancel exists; purge never touches anything in flight.
- An MCP `purge` tool for agents: deleting the operator's data is an operator act.
- `~/.trestle-venv` and pack installs.

## Tests

- **Predicate**: marker present → kept; no marker but not terminal → kept; terminal without
  `evidence_finalized` → kept; settled → `work/` gone.
- **Reclaimer**: a run's `work/` is gone shortly after `Ownership.release`; a reaped run likewise;
  a run whose `release` hit `HomeBusy` is reclaimed after the reaper removes its marker; a stale
  queue entry for a re-marked or pinned run does nothing; `keep_work_hours` respected; the worker is
  not started by CLI kernels; reclaimer and GC racing on one run both succeed, one frees the bytes.
- **Trash**: a crash after the rename (simulated) leaves a dot name that the next pass sweeps and no
  reader sees.
- **Pins**: run-pinned keeps `work/`; artifact-pinned loses `work/` keeps artifact; a pin taken
  between planning and detach wins; a pin after detach returns not-found; `pin` of a missing id
  returns not-found; `pin` is never blocked across an `rmtree`.
- **Readers**: a run renamed between resolve and read answers `unknown run`, never `queued`;
  `trestle doctor` survives files vanishing mid-walk.
- **Keys**: whole-run removal skips a run with a live key (`purge --older-than` at the 7-day
  boundary) and removes it with `forget_run` once expired; a v0.3.0 `created` row without
  `key_expires_at` takes the key file entry's expiry, or `legacy_expires_at` with no entry.
- **Callbacks**: a pending callback keeps the run; past `metadata_days` it no longer does.
- **Snapshots**: a snapshot materialized but not yet in any lock file or spec survives a pass; an
  old unreferenced one goes; a materialize interleaved with GC's detach (both orders, forced with
  the lock) ends with a complete snapshot dir.
- **Cap**: scratch collected before artifacts; the total counts live, pinned and dot dirs and
  snapshots; one walk per pass; a file deleted mid-walk does not abort the pass.
- **GCLoop**: first pass delayed, then on interval; 0 disables; a raised pass does not kill it;
  two servers → one effective pass.
- **purge**: each mode; `--dry-run` deletes nothing and reports the same numbers; kept reasons;
  lock held → waits, then runs; held past `PURGE_WAIT_S` → exit 75 with the message.
- **Reaped secret-holding run**: not promoted, and its `work/` is reclaimed.
- **Config**: toml and env parse; invalid values stop the load.

## Docs

`docs/agents.md` and `docs/install.md` (retention, doctor, recover): the three tiers, the new keys,
`trestle purge`. Release note: "finished runs no longer keep their `work/` directory, including
outputs refused promotion (count/byte caps, secrets in binaries); set `retention.keep_work_hours` to
keep it for a while."

## Rollout

The first `GCLoop` pass after upgrade frees the existing backlog (17 GB here). An operator who
wants it now runs `trestle purge`.

## Review log

r1 → r2:

| # | Finding | Resolution |
|---|---|---|
| 1 | BLOCKING: periodic GC can delete a freshly materialized snapshot | Safety rules: snapshot age floor, utime on materialize, re-check before removal |
| 2 | BLOCKING: whole-run purge forgets live idempotency keys | Safety rules: `key live` keeps the run |
| 3 | Predicate stated differently from the code | "Settled" = no marker + terminal + `evidence_finalized`, checked explicitly |
| 4 | Mid-pass pin not seen | Pins re-read under `pins.lock` before each removal |
| 5 | `--all` drops pending callbacks | `callback pending` keeps the run |
| 6 | Refused outputs silently lost | Stated in Facts and in the release note |
| 7 | `.gc_done` unsound, misses the real cost | Dropped; one walk per pass instead |
| 8 | Purge lock timeout had no mechanism | Bounded non-blocking retry, `PURGE_WAIT_S`, exit 75 |
| 9 | `--all` snapshot clause not new | Removed from purge |
| 10 | Where the loop starts; N servers | `Kernel.start_service`; jitter; delayed first pass |
| 11 | Default purge vs `keep_work_hours`; artifact pins | Stated |
| 12 | Config/env/validation/report/docs | Config, Reporting, Docs sections |
| alt | Release-driven deleter instead of interval-only | Adopted: scratch reclaimer queue + hourly GC as the backstop |

r2 → r3:

| # | Finding | Resolution |
|---|---|---|
| r1#1 | Snapshot re-check→remove window real; same-id republish leaves registry serving no files | `locks/snapshots.lock` around materialize's mkdir+utime and GC's re-check+rename; grace kept |
| r1#2 | BLOCKING: v0.3.0 `created` rows lack `key_expires_at` | Expiry from the key file entry, else `legacy_expires_at` |
| r1#4 | Pin re-check vs `rmtree` under `pins.lock` | Section 0: rename under the lock, delete outside |
| 1 | BLOCKING: single walk under-counts the cap; `_dir_size` crashes on vanishing files | Total counts everything; `_dir_size` tolerates ENOENT; tests |
| 2 | Reclaimer misses reaper-finished runs; import cycle; start-up pass | `Reaper.on_finished` for every finished id; `None`-safe hooks set in `start_service`; no `gc` import |
| 3 | A callback marker can hold a run forever | Hold ends at `metadata_days` |
| 4 | Purge exit codes | 0 / 75 / 1; `--json` = `GCReport` |
| 5 | Reclaimer visibility | doctor shows queue depth and last error |
| new | Trash convention needed by several fixes | Section 0 |

r3 → final (verdict: ready once 1-3 fixed; all fixed):

| # | Finding | Resolution |
|---|---|---|
| 1 | `pin` never checks existence; a post-detach pin is silently accepted | `PinStore.pin` checks existence under its lock; not-found outcome |
| 2 | A reader mid-rename reports `queued` | `open_run` helper; no `created` row → `unknown run` |
| 3 | `doctor._storage_bytes` unguarded walker | Uses the tolerant `_dir_size` |
| 4 | Dot names seen by `_referenced_snapshot_ids` | Stated harmless |
| 5 | Empty month dirs after `.del-*` sweep | Removed, as `sweep_run_dir` does |
