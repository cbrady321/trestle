"""Runs fabricated on disk for the purge-design GC tests (no kernel: fast and exact)."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.proof import tolerances
from trestle.server.config import RetentionConfig, TrestleConfig
from trestle.server.home import write_marker

NOW = 1_800_000_000.0  # a fixed "now" every test injects
DAY = 86400.0
HOUR = 3600.0
MONTH = "2026-11"


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


def cfg(**retention: Any) -> TrestleConfig:
    fields: dict[str, Any] = {"storage_cap_bytes": 10 * 1024**3}
    fields.update(retention)
    return TrestleConfig(retention=RetentionConfig(**fields))


def make_run(
    home: Path,
    run_id: str,
    *,
    ended_at: float = NOW - HOUR,
    terminal: str | None = "succeeded",
    finalized: bool = True,
    drop_scratch: str | None = None,
    key: str | None = None,
    key_expires_at: float | None = None,
    created_at: float | None = None,
    artifacts: dict[str, int] | None = None,
    work_bytes: int = 1000,
    marker: bool = False,
    month: str = MONTH,
    snapshot_id: str | None = None,
) -> Path:
    run_dir = home / "runs" / month / run_id
    evidence = run_dir / "evidence"
    evidence.mkdir(parents=True)
    created: dict[str, Any] = {"kind": "created", "run_id": run_id}
    created["at"] = iso(created_at if created_at is not None else ended_at - 60)
    if drop_scratch is not None:
        created["drop_scratch"] = drop_scratch
    if key is not None:
        created["idempotency_key"] = key
    if key_expires_at is not None:
        created["key_expires_at"] = key_expires_at
    rows: list[dict[str, Any]] = [created, {"kind": "execution_ended", "at": iso(ended_at)}]
    for artifact_id, size in (artifacts or {}).items():
        (evidence / "artifacts").mkdir(exist_ok=True)
        (evidence / "artifacts" / artifact_id).write_bytes(b"a" * size)
        rows.append({"kind": "artifact_available", "artifact_id": artifact_id})
    if terminal is not None:
        rows.append({"kind": terminal, "at": iso(ended_at)})
    if finalized:
        rows.append({"kind": "evidence_finalized", "at": iso(ended_at)})
    with (evidence / "ledger.ndjson").open("w", encoding="utf-8") as fh:
        for seq, row in enumerate(rows, 1):
            fh.write(json.dumps({"seq": seq, **row}) + "\n")
    if snapshot_id is not None:
        (evidence / "spec.json").write_text(json.dumps({"snapshot_id": snapshot_id}))
    if work_bytes:
        (run_dir / "work" / "tmp").mkdir(parents=True)
        (run_dir / "work" / "tmp" / "part0").write_bytes(b"w" * work_bytes)
    if marker:
        write_marker(home, run_id, {"month": month})
    return run_dir


def make_snapshot(home: Path, snap_id: str, *, age_s: float, size: int = 100) -> Path:
    snap = home / "snapshots" / snap_id
    snap.mkdir(parents=True)
    (snap / "plugin.py").write_bytes(b"p" * size)
    os.utime(snap, (NOW - age_s, NOW - age_s))
    return snap


@pytest.fixture
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    return h


def wait_for(cond: Callable[[], bool], timeout: float = tolerances.PROC_WAIT_S) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(tolerances.POLL_FINE_S)
    return cond()
