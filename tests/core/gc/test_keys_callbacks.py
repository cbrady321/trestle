"""Live idempotency keys and pending callbacks keep a whole run (purge design section 4)."""

from __future__ import annotations

from pathlib import Path

from tests.core.gc.conftest import DAY, NOW, cfg, iso, make_run
from trestle.server import callbacks
from trestle.server import idempotency as keys
from trestle.server.gc import KEPT_CALLBACK, KEPT_KEY_LIVE, purge, run_gc
from trestle.server.pool import epoch

WEEK = 7 * DAY


def _entry(run_id: str, expires: float) -> keys.KeyEntry:
    return keys.KeyEntry(run_id=run_id, plugin="echo", args_hash="h", key_expires_at=expires)


def test_live_key_keeps_the_run_at_the_purge_boundary(home: Path) -> None:
    run = make_run(home, "r_k", ended_at=NOW - WEEK, key="k1", key_expires_at=NOW + 1)
    keys.write_entries(home, "k1", [_entry("r_k", NOW + 1)])
    report = purge(home, older_than_s=WEEK, config=cfg(), now=NOW)
    assert run.exists() and report.kept == {KEPT_KEY_LIVE: 1}
    assert not (run / "work").exists()  # scratch reclaim is unaffected by the key
    report = purge(home, older_than_s=WEEK, config=cfg(), now=NOW + 2)
    assert report.runs_removed == 1 and not run.exists()
    assert keys.read_entries(home, "k1") == []  # forget_run


def test_key_file_entry_wins_over_the_created_row(home: Path) -> None:
    run = make_run(home, "r_k", ended_at=NOW - 400 * DAY, key="k2", key_expires_at=NOW - DAY)
    keys.write_entries(home, "k2", [_entry("r_k", NOW + DAY)])
    assert run_gc(home, cfg(), now=NOW).kept == {KEPT_KEY_LIVE: 1}
    assert run.exists()


def test_v030_row_takes_the_key_file_entry(home: Path) -> None:
    # a v0.3.0 created row has no key_expires_at; upgrade wrote the entry's expiry
    run = make_run(home, "r_old", ended_at=NOW - 400 * DAY, key="k3")
    keys.write_entries(home, "k3", [_entry("r_old", NOW + DAY)])
    assert run_gc(home, cfg(), now=NOW).runs_removed == 0
    assert run.exists()


def test_v030_row_without_entry_uses_legacy_expiry(home: Path) -> None:
    created_at = NOW - 400 * DAY
    run = make_run(home, "r_old", ended_at=created_at + 60, created_at=created_at, key="k4")
    expires = keys.legacy_expires_at(epoch(iso(created_at)), 3600)
    report = purge(home, all_runs=True, config=cfg(), now=expires - 1)
    assert run.exists() and report.kept == {KEPT_KEY_LIVE: 1}
    assert purge(home, all_runs=True, config=cfg(), now=expires + 1).runs_removed == 1


def test_pending_callback_keeps_the_run_until_metadata_days(home: Path) -> None:
    run = make_run(home, "r_cb", ended_at=NOW - 10 * DAY)
    callbacks.pending_dir(home).mkdir(parents=True)
    callbacks.marker_path(home, "r_cb").write_text("{}")
    report = purge(home, all_runs=True, config=cfg(), now=NOW)
    assert run.exists() and report.kept == {KEPT_CALLBACK: 1}
    assert not (run / "work").exists()
    report = purge(home, all_runs=True, config=cfg(metadata_days=180), now=NOW + 171 * DAY)
    assert report.runs_removed == 1 and not run.exists()
