"""By-id readers go through `open_run`: a vanished run is unknown, never queued."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.core.purge_wiring.conftest import seed_settled
from trestle.common import codes
from trestle.common.types import RequestOutcome, RunView
from trestle.server import recovery
from trestle.server.main import create_kernel
from trestle.server.recovery import open_run


def _rename_away(run_dir: Path) -> None:
    run_dir.rename(run_dir.with_name(f".del-{run_dir.name}"))


def test_open_run_finds_an_existing_run(home: Path) -> None:
    run_dir = seed_settled(home, "r_here")
    opened = open_run(home, "r_here")
    assert opened is not None
    path, ledger = opened
    assert path == run_dir
    assert ledger.has_kind("created")


def test_open_run_on_a_renamed_run_is_none(home: Path) -> None:
    _rename_away(seed_settled(home, "r_gone"))
    assert open_run(home, "r_gone") is None


def test_open_run_on_a_stale_path_is_none(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir = seed_settled(home, "r_stale")
    monkeypatch.setattr(recovery, "find_run_dir", lambda *_: run_dir)
    _rename_away(run_dir)
    assert open_run(home, "r_stale") is None


def test_status_of_a_run_renamed_mid_read_is_unknown_not_queued(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = seed_settled(home, "r_mid")
    kernel = create_kernel(home=home, plugin_dirs=[], skip_recovery=True)
    assert isinstance(kernel.control.project.status("r_mid"), RunView)
    monkeypatch.setattr(recovery, "find_run_dir", lambda *_: run_dir)
    _rename_away(run_dir)
    outcome = kernel.control.project.status("r_mid")
    assert isinstance(outcome, RequestOutcome)
    assert outcome.code == codes.INVALID_HANDLE
    assert "unknown run" in outcome.message


def test_pin_of_a_missing_id_is_not_found(home: Path) -> None:
    kernel = create_kernel(home=home, plugin_dirs=[], skip_recovery=True)
    outcome = kernel.control.pin("r_does_not_exist")
    assert outcome.code == codes.INVALID_HANDLE
    assert "unknown pin target" in outcome.message
    assert not (home / "pins.json").exists() or "r_does_not_exist" not in (
        home / "pins.json"
    ).read_text(encoding="utf-8")


def test_pin_of_an_existing_run_is_accepted(home: Path) -> None:
    seed_settled(home, "r_real")
    kernel = create_kernel(home=home, plugin_dirs=[], skip_recovery=True)
    assert kernel.control.pin("r_real").code == codes.PIN_ACCEPTED
