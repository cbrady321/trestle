"""Pins at the act: re-checked under pins.lock at detach; `pin` refuses a missing target (purge
design section 4)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.core.gc.conftest import DAY, NOW, cfg, make_run
from trestle.server import gc
from trestle.server.gc import KEPT_PINNED, purge, run_gc
from trestle.server.pins import PinStore

OLD = NOW - 400 * DAY


def test_run_pinned_keeps_work_and_record(home: Path) -> None:
    run = make_run(home, "r_p", ended_at=OLD)
    assert PinStore.open(home).pin("r_p")
    report = run_gc(home, cfg(), now=NOW)
    assert (run / "work").exists()
    assert report.kept == {KEPT_PINNED: 1}
    assert purge(home, all_runs=True, config=cfg(), now=NOW).runs_removed == 0
    assert (run / "work").exists()


def test_artifact_pinned_run_loses_work_keeps_artifact(home: Path) -> None:
    run = make_run(home, "r_a", artifacts={"art_keep": 10, "art_drop": 20})
    assert PinStore.open(home).pin("art_keep")
    run_gc(home, cfg(), now=NOW)
    assert not (run / "work").exists()
    report = purge(home, all_runs=True, config=cfg(), now=NOW)
    assert run.exists() and report.kept == {KEPT_PINNED: 1}
    assert (run / "evidence" / "artifacts" / "art_keep").exists()
    assert not (run / "evidence" / "artifacts" / "art_drop").exists()


def test_pin_between_planning_and_detach_wins(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = make_run(home, "r_late", ended_at=OLD)
    real = gc._measure_run

    def measure_then_pin(run_dir: Path) -> gc._RunSizes:
        assert PinStore.open(home).pin("r_late")  # after the pass read pins.json
        return real(run_dir)

    monkeypatch.setattr(gc, "_measure_run", measure_then_pin)
    report = run_gc(home, cfg(), now=NOW)
    assert run.exists() and (run / "work").exists()
    assert report.runs_removed == 0 and report.kept == {KEPT_PINNED: 1}


def test_scratch_pin_between_planning_and_detach_wins(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = make_run(home, "r_late")
    real = gc._measure_run

    def measure_then_pin(run_dir: Path) -> gc._RunSizes:
        assert PinStore.open(home).pin("r_late")
        return real(run_dir)

    monkeypatch.setattr(gc, "_measure_run", measure_then_pin)
    report = run_gc(home, cfg(), now=NOW)
    assert (run / "work").exists()
    assert report.work_dirs_removed == 0


def test_pin_after_detach_is_not_found(home: Path) -> None:
    make_run(home, "r_gone", ended_at=OLD, artifacts={"art_gone": 5})
    assert run_gc(home, cfg(), now=NOW).runs_removed == 1
    store = PinStore.open(home)
    assert not store.pin("r_gone")
    assert not store.pin("art_gone")
    assert PinStore.open(home).pins == set()


def test_pin_of_missing_or_odd_target_is_refused(home: Path) -> None:
    store = PinStore.open(home)
    assert not store.pin("r_nope")
    assert not store.pin("../r_x")
    assert not store.pin(".del-r_x")
    make_run(home, "r_here", artifacts={"art_here": 3})
    assert store.pin("r_here") and store.pin("art_here")
    assert PinStore.open(home).pins == {"r_here", "art_here"}
