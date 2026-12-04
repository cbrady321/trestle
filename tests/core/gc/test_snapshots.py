"""Snapshot GC: an age floor, and a re-check + rename under snapshots.lock (purge design
section 4)."""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from tests.core.gc.conftest import NOW, cfg, make_run, make_snapshot
from trestle.server.gc import SNAPSHOT_GRACE_S, run_gc
from trestle.server.home import SNAPSHOTS_LOCK, file_lock, locks_dir, served_snapshots


def _materialize(home: Path, snap_id: str, at: float) -> None:
    """What materialize_snapshot does under the lock: mkdir + utime; files when missing."""
    snap = home / "snapshots" / snap_id
    with file_lock(locks_dir(home) / SNAPSHOTS_LOCK):
        snap.mkdir(parents=True, exist_ok=True)
        os.utime(snap, (at, at))
    if not (snap / "plugin.py").exists():
        (snap / "plugin.py").write_text("x")


def test_young_unreferenced_snapshot_survives_old_one_goes(home: Path) -> None:
    young = make_snapshot(home, "snap_young", age_s=SNAPSHOT_GRACE_S - 10)
    old = make_snapshot(home, "snap_old", age_s=SNAPSHOT_GRACE_S + 10, size=50)
    used = make_snapshot(home, "snap_used", age_s=10 * SNAPSHOT_GRACE_S)
    make_run(home, "r_s", snapshot_id="snap_used")
    report = run_gc(home, cfg(), now=NOW)
    assert young.exists() and used.exists() and not old.exists()
    assert report.snapshots_removed == 1
    assert not any(p.name.startswith(".") for p in (home / "snapshots").iterdir())


def test_materialize_before_the_recheck_keeps_the_snapshot(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap = make_snapshot(home, "snap_a", age_s=2 * SNAPSHOT_GRACE_S)
    waiting = threading.Event()
    real_lock = file_lock

    def signalling(path: Path, **kwargs: bool):  # type: ignore[no-untyped-def]
        if path.name == SNAPSHOTS_LOCK:
            waiting.set()
        return real_lock(path, **kwargs)

    monkeypatch.setattr("trestle.server.gc.file_lock", signalling)
    reports = []
    with file_lock(locks_dir(home) / SNAPSHOTS_LOCK):
        worker = threading.Thread(target=lambda: reports.append(run_gc(home, cfg(), now=NOW)))
        worker.start()
        assert waiting.wait(5)
        os.utime(snap, (NOW, NOW))  # the materialize, under the lock GC waits on
    worker.join(5)
    assert reports[0].snapshots_removed == 0
    assert (snap / "plugin.py").exists()


def test_materialize_after_the_rename_recreates_a_full_snapshot(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_snapshot(home, "snap_b", age_s=2 * SNAPSHOT_GRACE_S)
    real_served = served_snapshots
    calls: list[int] = []
    started = threading.Event()
    materializer: list[threading.Thread] = []

    def served_then_materialize(home_: Path) -> set[str]:
        calls.append(1)
        if len(calls) == 2:  # the re-check, under snapshots.lock: a materialize now must wait

            def run() -> None:
                started.set()
                _materialize(home, "snap_b", NOW)

            thread = threading.Thread(target=run)
            materializer.append(thread)
            thread.start()
            assert started.wait(5)
        return real_served(home_)

    monkeypatch.setattr("trestle.server.gc.served_snapshots", served_then_materialize)
    assert run_gc(home, cfg(), now=NOW).snapshots_removed == 1
    materializer[0].join(5)
    snap = home / "snapshots" / "snap_b"
    assert (snap / "plugin.py").read_text() == "x"
    assert sorted(p.name for p in (home / "snapshots").iterdir()) == ["snap_b"]
