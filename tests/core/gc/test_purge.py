"""`purge`: modes, dry run, kept reasons and the bounded gc.lock wait (purge design section 5)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from tests.core.gc.conftest import DAY, NOW, cfg, make_run
from trestle.server import gc
from trestle.server.gc import GCBusy, purge
from trestle.server.home import GC_LOCK, file_lock, locks_dir
from trestle.server.pins import PinStore


def _populate(home: Path) -> dict[str, Path]:
    runs = {
        "ok": make_run(home, "r_ok", ended_at=NOW - DAY),
        "failed": make_run(home, "r_failed", ended_at=NOW - DAY, terminal="failed"),
        "keep": make_run(home, "r_keep", ended_at=NOW - 10 * DAY, drop_scratch="never"),
        "live": make_run(home, "r_live", marker=True),
        "pinned": make_run(home, "r_pinned", ended_at=NOW - 30 * DAY),
    }
    assert PinStore.open(home).pin("r_pinned")
    return runs


def test_default_mode_reclaims_all_settled_scratch_only(home: Path) -> None:
    runs = _populate(home)
    report = purge(home, config=cfg(keep_work_hours=48), now=NOW)
    assert report.work_dirs_removed == 3 and report.runs_removed == 0
    assert report.scratch_bytes_freed == 3000
    for name in ("ok", "failed", "keep"):
        assert not (runs[name] / "work").exists()
    assert (runs["live"] / "work").exists() and (runs["pinned"] / "work").exists()
    assert report.kept == {gc.KEPT_LIVE: 1, gc.KEPT_PINNED: 1}


def test_older_than_removes_old_settled_runs(home: Path) -> None:
    runs = _populate(home)
    report = purge(home, older_than_s=7 * DAY, config=cfg(), now=NOW)
    assert report.runs_removed == 1 and not runs["keep"].exists()
    assert runs["ok"].exists() and runs["failed"].exists() and runs["pinned"].exists()


def test_all_removes_every_settled_unprotected_run(home: Path) -> None:
    runs = _populate(home)
    report = purge(home, all_runs=True, config=cfg(), now=NOW)
    assert report.runs_removed == 3
    assert runs["live"].exists() and runs["pinned"].exists()
    assert report.kept == {gc.KEPT_LIVE: 1, gc.KEPT_PINNED: 1}
    assert report.runs_examined == 4


def test_dry_run_reports_the_same_numbers_and_removes_nothing(tmp_path: Path) -> None:
    reports = []
    for name, dry in (("dry", True), ("real", False)):
        home = tmp_path / name
        home.mkdir()
        _populate(home)
        before = sorted(p.relative_to(home) for p in home.rglob("*") if "locks" not in p.parts)
        reports.append(purge(home, all_runs=True, dry_run=dry, config=cfg(), now=NOW))
        after = sorted(p.relative_to(home) for p in home.rglob("*") if "locks" not in p.parts)
        assert (before == after) is dry
    assert reports[0].as_dict() == reports[1].as_dict()


def test_purge_waits_for_a_running_pass(home: Path) -> None:
    make_run(home, "r_ok", ended_at=NOW - DAY)
    holding = threading.Event()
    release = threading.Event()

    def other_pass() -> None:
        with file_lock(locks_dir(home) / GC_LOCK):
            holding.set()
            release.wait(5)

    thread = threading.Thread(target=other_pass)
    thread.start()
    assert holding.wait(5)
    threading.Timer(0.1, release.set).start()
    started = time.monotonic()
    report = purge(home, wait_s=5, config=cfg(), now=NOW)
    assert time.monotonic() - started >= 0.09
    assert report.work_dirs_removed == 1 and not report.skipped
    thread.join()


def test_purge_gives_up_past_the_wait(home: Path) -> None:
    with file_lock(locks_dir(home) / GC_LOCK), pytest.raises(GCBusy, match="try again shortly"):
        purge(home, wait_s=0.1, config=cfg(), now=NOW)


def test_negative_older_than_is_refused(home: Path) -> None:
    with pytest.raises(ValueError):
        purge(home, older_than_s=-1, config=cfg(), now=NOW)


def test_report_as_dict_carries_kept(home: Path) -> None:
    make_run(home, "r_live", marker=True)
    out = purge(home, config=cfg(), now=NOW).as_dict()
    assert out["kept"] == {"live": 1}
    assert {"work_dirs_removed", "scratch_bytes_freed", "trash_swept", "storage_bytes"} <= set(out)
