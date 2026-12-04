"""The storage cap: one walk, a full total, scratch tiers before artifacts (purge design sections
2 and 3)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.core.gc.conftest import DAY, NOW, cfg, make_run, make_snapshot
from trestle.server import gc
from trestle.server.gc import dir_size, run_gc
from trestle.server.pins import PinStore


def _total(home: Path) -> int:
    return dir_size(home / "runs") + dir_size(home / "snapshots")


def test_total_counts_live_pinned_dot_dirs_and_snapshots(home: Path) -> None:
    make_run(home, "r_live", marker=True, work_bytes=100)
    make_run(home, "r_pin", work_bytes=200, terminal="failed")
    assert PinStore.open(home).pin("r_pin")
    make_run(home, "r_keep", drop_scratch="never", work_bytes=300, artifacts={"art_1": 40})
    adm = home / "runs" / "2026-11" / ".adm-r_x" / "evidence"
    adm.mkdir(parents=True)
    (adm / "ledger.ndjson").write_bytes(b"l" * 50)
    make_snapshot(home, "snap_y", age_s=0, size=60)
    report = run_gc(home, cfg(), now=NOW)
    assert report.bytes_freed == 0
    assert report.storage_bytes == _total(home)


def test_scratch_goes_before_artifacts(home: Path) -> None:
    a = make_run(
        home,
        "r_a",
        ended_at=NOW - 2 * DAY,
        terminal="failed",
        work_bytes=5000,
        artifacts={"art_a": 3000},
    )
    b = make_run(
        home,
        "r_b",
        ended_at=NOW - DAY,
        drop_scratch="never",
        work_bytes=5000,
        artifacts={"art_b": 3000},
    )
    before = _total(home)
    report = run_gc(home, cfg(storage_cap_bytes=before - 4000), now=NOW)
    assert report.capped
    assert not (a / "work").exists() and (b / "work").exists()  # oldest first, one is enough
    assert (a / "evidence" / "artifacts" / "art_a").exists()
    assert report.storage_bytes == _total(home) == before - 5000
    report = run_gc(home, cfg(storage_cap_bytes=before - 12000), now=NOW)
    assert not (b / "work").exists()
    assert report.artifacts_collected == 1
    assert not (a / "evidence" / "artifacts" / "art_a").exists()  # the older artifact
    assert (b / "evidence" / "artifacts" / "art_b").exists()


def test_eligible_scratch_before_failed_scratch(home: Path) -> None:
    failed = make_run(home, "r_f", ended_at=NOW - 5 * DAY, terminal="failed", work_bytes=5000)
    held = make_run(home, "r_ok", work_bytes=5000)  # held only by keep_work_hours
    before = _total(home)
    run_gc(home, cfg(keep_work_hours=24, storage_cap_bytes=before - 100), now=NOW)
    assert not (held / "work").exists() and (failed / "work").exists()


def test_pinned_runs_are_never_cap_candidates(home: Path) -> None:
    run = make_run(home, "r_p", terminal="failed", work_bytes=5000, artifacts={"art_p": 10})
    assert PinStore.open(home).pin("r_p")
    report = run_gc(home, cfg(storage_cap_bytes=1), now=NOW)
    assert report.capped and (run / "work").exists()
    assert (run / "evidence" / "artifacts" / "art_p").exists()


def test_one_walk_per_pass(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_run(home, "r_a", terminal="failed", artifacts={"art_1": 10})
    make_run(home, "r_b", ended_at=NOW - 400 * DAY)
    make_run(home, "r_c")
    make_run(home, "r_d", marker=True)
    make_snapshot(home, "snap_z", age_s=10 * gc.SNAPSHOT_GRACE_S)
    measured: list[Path] = []
    real = gc.dir_size

    def recording(path: Path) -> int:
        measured.append(Path(path))
        return real(path)

    monkeypatch.setattr(gc, "dir_size", recording)
    run_gc(home, cfg(storage_cap_bytes=1), now=NOW)
    assert len(set(measured)) == len(measured)
    for one in measured:
        for other in measured:
            assert one == other or one not in other.parents, (one, other)


def test_a_file_vanishing_mid_walk_does_not_abort(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = make_run(home, "r_live", marker=True)
    (run / "work" / "tmp" / "sub").mkdir()
    (run / "work" / "tmp" / "sub" / "f").write_bytes(b"x")
    real_scandir = os.scandir

    def vanishing(path: str) -> Iterator[os.DirEntry[str]]:
        entries = list(real_scandir(path))
        for entry in entries:
            if entry.name == "part0":
                os.unlink(entry.path)  # listed, then gone before its stat
            if entry.name == "sub":
                os.unlink(os.path.join(entry.path, "f"))
                os.rmdir(entry.path)  # listed, then gone before its walk
        return iter(entries)

    monkeypatch.setattr("trestle.server.gc.os.scandir", vanishing)
    report = run_gc(home, cfg(), now=NOW)
    assert report.kept == {gc.KEPT_LIVE: 1}
    assert dir_size(home / "nope") == 0
