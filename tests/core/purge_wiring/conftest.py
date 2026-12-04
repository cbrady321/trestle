"""Fixtures for the purge wiring tests: a tmp home and settled-run seeding."""

from __future__ import annotations

from pathlib import Path

import pytest

from trestle.server.home import check_home
from trestle.server.ledger import RunLedger, ledger_path
from trestle.server.recovery import seed_interrupted_run


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    check_home(path)
    return path


def seed_settled(home: Path, run_id: str, *, work_bytes: int = 0) -> Path:
    """A finished run whose live marker is still in place (what the reaper or `release` removes),
    with `work_bytes` of scratch."""
    run_dir = seed_interrupted_run(home, run_id, last_kind="evidence_finalized")
    RunLedger.open(ledger_path(run_dir)).append("failed", run_id=run_id)
    if work_bytes:
        (run_dir / "work" / "tmp" / "part0").write_bytes(b"x" * work_bytes)
    return run_dir
