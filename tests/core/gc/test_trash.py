"""The trash convention: detach by rename, delete outside the lock; crash leftovers are swept and
never seen by readers (purge design section 0)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tests.core.gc.conftest import DAY, NOW, cfg, make_run, make_snapshot
from trestle.server import gc
from trestle.server.gc import reclaim_scratch, run_gc
from trestle.server.home import PINS_LOCK, is_locked, locks_dir
from trestle.server.ledger import iter_run_dirs
from trestle.server.recovery import find_run_dir


def test_crash_after_work_rename_is_swept(home: Path) -> None:
    run = make_run(home, "r_a", work_bytes=500)
    os.rename(run / "work", run / gc.WORK_TRASH)  # the crash: detached, never deleted
    assert [p.name for p in iter_run_dirs(home)] == ["r_a"]
    report = run_gc(home, cfg(), now=NOW)
    assert not (run / gc.WORK_TRASH).exists()
    assert report.trash_swept == 1 and report.bytes_freed == 500


def test_crash_after_run_rename_is_swept_and_month_dir_goes(home: Path) -> None:
    run = make_run(home, "r_b", month="2026-01")
    trash = run.with_name(f"{gc.DEL_PREFIX}r_b")
    os.rename(run, trash)
    assert list(iter_run_dirs(home)) == []
    assert find_run_dir(home, "r_b") is None
    report = run_gc(home, cfg(), now=NOW)
    assert report.trash_swept == 1
    assert not (home / "runs" / "2026-01").exists()


def test_snapshot_trash_is_swept(home: Path) -> None:
    make_snapshot(home, f"{gc.GC_PREFIX}snap_x", age_s=0)
    assert run_gc(home, cfg(), now=NOW).trash_swept == 1
    assert list((home / "snapshots").iterdir()) == []


def test_claimed_trash_of_a_dead_process_is_swept_a_live_one_is_not(home: Path) -> None:
    run = make_run(home, "r_c")
    proc = subprocess.run(
        [sys.executable, "-c", "import os; print(os.getpid())"],
        check=True,
        capture_output=True,
        text=True,
    )
    dead = run / f"{gc.WORK_TRASH}.{proc.stdout.strip()}.dead"
    mine = run / f"{gc.WORK_TRASH}.{os.getpid()}.busy"
    dead.mkdir()
    mine.mkdir()
    run_gc(home, cfg(), now=NOW)
    assert not dead.exists()
    assert mine.exists()


def test_artifact_trash_is_swept(home: Path) -> None:
    run = make_run(home, "r_d", artifacts={"art_1": 10})
    art = run / "evidence" / "artifacts"
    (art / f"{gc.GC_PREFIX}art_0").write_bytes(b"x" * 7)
    report = run_gc(home, cfg(), now=NOW)
    assert not (art / f"{gc.GC_PREFIX}art_0").exists()
    assert (art / "art_1").exists()
    assert report.trash_swept == 1


def _race(home: Path, run: Path) -> list[int]:
    barrier = threading.Barrier(2)
    results: list[int] = []

    def reclaim() -> None:
        barrier.wait()
        results.append(reclaim_scratch(home, run, now=NOW, config=cfg()))

    def gc_pass() -> None:
        barrier.wait()
        results.append(run_gc(home, cfg(), now=NOW).scratch_bytes_freed)

    threads = [threading.Thread(target=reclaim), threading.Thread(target=gc_pass)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_two_deleters_racing_free_the_bytes_once(home: Path) -> None:
    for attempt in range(20):
        run = make_run(home, f"r_race{attempt}", work_bytes=4096)
        results = _race(home, run)
        assert sum(results) == 4096, (attempt, results)
        assert not (run / "work").exists()
        assert [p.name for p in run.iterdir()] == ["evidence"]


def test_pins_lock_is_never_held_across_an_rmtree(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_run(home, "r_old", ended_at=NOW - 400 * DAY, artifacts={"art_1": 10})
    make_run(home, "r_new")
    real = shutil.rmtree
    seen: list[bool] = []

    def checking(path: object, *args: object, **kwargs: object) -> None:
        seen.append(is_locked(locks_dir(home) / PINS_LOCK))
        real(path, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr("trestle.server.gc.shutil.rmtree", checking)
    report = run_gc(home, cfg(), now=NOW)
    assert report.runs_removed == 1 and report.work_dirs_removed == 1
    assert seen and not any(seen)
