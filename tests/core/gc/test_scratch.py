"""The settled predicate, drop_scratch policies, the keep windows and drop_run_scratch (purge design
sections 1 and 4; drop_scratch policy change)."""

from __future__ import annotations

from pathlib import Path

from tests.core.gc.conftest import DAY, HOUR, NOW, cfg, make_run
from trestle.server import gc
from trestle.server.gc import (
    KEPT_DROP_NEVER,
    KEPT_FAILURE_WINDOW,
    KEPT_LIVE,
    drop_run_scratch,
    is_settled,
    reclaim_scratch,
    run_gc,
)
from trestle.server.pins import PinStore


def test_live_marker_keeps_work(home: Path) -> None:
    run = make_run(home, "r_live", marker=True)
    assert not is_settled(home, run)
    report = run_gc(home, cfg(), now=NOW)
    assert (run / "work").exists()
    assert report.kept == {KEPT_LIVE: 1}
    assert reclaim_scratch(home, run, now=NOW, config=cfg()) == 0


def test_not_terminal_keeps_work(home: Path) -> None:
    run = make_run(home, "r_running", terminal=None)
    assert not is_settled(home, run)
    run_gc(home, cfg(), now=NOW)
    assert (run / "work").exists()


def test_terminal_without_finalized_keeps_work(home: Path) -> None:
    run = make_run(home, "r_unfinal", finalized=False)
    assert not is_settled(home, run)
    run_gc(home, cfg(), now=NOW)
    assert (run / "work").exists()


def test_settled_success_loses_work_at_once(home: Path) -> None:
    run = make_run(home, "r_ok", work_bytes=1234)
    assert is_settled(home, run)
    report = run_gc(home, cfg(), now=NOW)
    assert not (run / "work").exists()
    assert (run / "evidence" / "ledger.ndjson").exists()
    assert (report.work_dirs_removed, report.scratch_bytes_freed) == (1, 1234)
    assert report.bytes_freed == 1234
    assert not any(p.name.startswith(".work-trash") for p in run.iterdir())


def test_failed_run_kept_for_the_failure_window(home: Path) -> None:
    run = make_run(home, "r_fail", terminal="failed")
    report = run_gc(home, cfg(), now=NOW)
    assert (run / "work").exists()
    assert report.kept == {KEPT_FAILURE_WINDOW: 1}
    report = run_gc(home, cfg(), now=NOW + 168 * HOUR)
    assert not (run / "work").exists()
    assert report.work_dirs_removed == 1


def test_failure_window_is_configurable(home: Path) -> None:
    run = make_run(home, "r_fail", terminal="timed_out")
    assert reclaim_scratch(home, run, now=NOW, config=cfg(keep_failed_work_hours=0)) == 1000


def test_always_policy_reclaims_a_failure_at_once(home: Path) -> None:
    run = make_run(home, "r_always", terminal="failed", drop_scratch="always")
    assert reclaim_scratch(home, run, now=NOW, config=cfg()) == 1000


def test_keep_policy_holds_until_metadata_expiry(home: Path) -> None:
    run = make_run(home, "r_keep", drop_scratch="never")
    report = run_gc(home, cfg(), now=NOW + 30 * DAY)
    assert (run / "work").exists()
    assert report.kept == {KEPT_DROP_NEVER: 1}
    report = run_gc(home, cfg(metadata_days=180), now=NOW + 181 * DAY)
    assert not run.exists()
    assert report.runs_removed == 1


def test_legacy_and_unknown_policy_read_as_on_success(home: Path) -> None:
    ok = make_run(home, "r_legacy_ok")  # no drop_scratch field
    bad = make_run(home, "r_legacy_fail", terminal="crashed")
    odd = make_run(home, "r_odd", terminal="failed", drop_scratch="sometimes")
    run_gc(home, cfg(), now=NOW)
    assert not (ok / "work").exists()
    assert (bad / "work").exists() and (odd / "work").exists()


def test_reaped_secret_holding_run_scratch_is_reclaimed(home: Path) -> None:
    # a reaped run is not promoted; its work/ goes once the failure window passes
    run = make_run(home, "r_reaped", terminal="interrupted")
    run_gc(home, cfg(), now=NOW + 169 * HOUR)
    assert not (run / "work").exists()


def test_keep_work_hours_floor_for_success(home: Path) -> None:
    run = make_run(home, "r_ok")
    config = cfg(keep_work_hours=2)
    report = run_gc(home, config, now=NOW)
    assert (run / "work").exists() and report.kept == {}
    assert reclaim_scratch(home, run, now=NOW, config=config, ignore_keep=True) == 1000


def test_ignore_keep_overrides_policy_but_not_pins(home: Path) -> None:
    keep = make_run(home, "r_keep", drop_scratch="never")
    pinned = make_run(home, "r_pinned", terminal="failed")
    assert PinStore.open(home).pin("r_pinned")
    assert reclaim_scratch(home, keep, now=NOW, config=cfg(), ignore_keep=True) == 1000
    assert reclaim_scratch(home, pinned, now=NOW, config=cfg(), ignore_keep=True) == 0
    assert (pinned / "work").exists()


def test_drop_run_scratch_outcomes(home: Path) -> None:
    assert drop_run_scratch(home, "r_missing") == gc.DROP_NOT_FOUND
    make_run(home, "r_live", marker=True)
    assert drop_run_scratch(home, "r_live") == gc.DROP_NOT_SETTLED
    make_run(home, "r_pin")
    assert PinStore.open(home).pin("r_pin")
    assert drop_run_scratch(home, "r_pin") == gc.DROP_PINNED
    run = make_run(home, "r_keep", drop_scratch="never", artifacts={"art_1": 10})
    assert drop_run_scratch(home, "r_keep") == 1000
    assert not (run / "work").exists()
    assert (run / "evidence" / "artifacts" / "art_1").exists()
    assert drop_run_scratch(home, "r_keep") == 0  # already gone
