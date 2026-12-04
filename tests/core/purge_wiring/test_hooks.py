"""The two hooks that feed the scratch reclaimer: `Ownership.on_released`, `Reaper.on_finished`."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.core.purge_wiring.conftest import seed_settled
from trestle.server import home as homes
from trestle.server.reaper import Reaper


def _adopt_dummy(ownership: homes.Ownership, home: Path, run_id: str) -> None:
    fd = os.open(home / f"{run_id}.owner", os.O_RDWR | os.O_CREAT, 0o600)
    ownership.adopt(run_id, fd)


def test_reaper_calls_on_finished_for_a_finished_run(home: Path) -> None:
    seed_settled(home, "r_finished")
    seen: list[str] = []
    Reaper(home, on_finished=seen.append).pass_once()
    assert seen == ["r_finished"]
    assert not homes.marker_path(home, "r_finished").exists()


def test_reaper_calls_on_finished_for_every_removed_marker(home: Path) -> None:
    homes.write_marker(home, "r_orphan", {"owner": None, "month": "2099-01", "lease_key": None})
    seed_settled(home, "r_done")
    seen: list[str] = []
    Reaper(home, on_finished=seen.append).pass_once()
    assert sorted(seen) == ["r_done", "r_orphan"]


def test_reaper_swallows_a_failing_hook(home: Path) -> None:
    seed_settled(home, "r_a")
    seed_settled(home, "r_b")
    seen: list[str] = []

    def hook(run_id: str) -> None:
        seen.append(run_id)
        raise RuntimeError("boom")

    report = Reaper(home, on_finished=hook).pass_once()
    assert sorted(seen) == ["r_a", "r_b"]
    assert report.markers_removed == 2


def test_reaper_without_a_hook_is_unchanged(home: Path) -> None:
    seed_settled(home, "r_plain")
    report = Reaper(home).pass_once()
    assert report.markers_removed == 1


def test_on_released_fires_after_the_marker_is_removed(home: Path) -> None:
    seed_settled(home, "r_rel")
    seen: list[tuple[str, bool]] = []
    ownership = homes.Ownership(home=home, server_id="srv")
    ownership.on_released = lambda run_id: seen.append(
        (run_id, homes.marker_path(home, run_id).exists())
    )
    _adopt_dummy(ownership, home, "r_rel")
    ownership.release("r_rel")
    assert seen == [("r_rel", False)]


def test_on_released_swallows_a_failing_hook(home: Path) -> None:
    seed_settled(home, "r_rel")

    def hook(run_id: str) -> None:
        raise RuntimeError("boom")

    ownership = homes.Ownership(home=home, server_id="srv")
    ownership.on_released = hook
    _adopt_dummy(ownership, home, "r_rel")
    ownership.release("r_rel")
    assert not homes.marker_path(home, "r_rel").exists()


def test_release_that_hits_home_busy_is_reclaimed_through_the_reaper(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_settled(home, "r_busy")
    released: list[str] = []
    ownership = homes.Ownership(home=home, server_id="srv")
    ownership.on_released = released.append
    _adopt_dummy(ownership, home, "r_busy")

    def busy(*args: object, **kwargs: object) -> None:
        raise homes.HomeBusy("held")

    with monkeypatch.context() as patch:
        patch.setattr(homes, "admission_lock", busy)
        ownership.release("r_busy")
    assert released == []
    assert homes.marker_path(home, "r_busy").exists()

    finished: list[str] = []
    Reaper(home, on_finished=finished.append).pass_once()
    assert finished == ["r_busy"]
