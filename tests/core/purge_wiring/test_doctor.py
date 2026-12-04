"""`doctor` counts storage with the tolerant walker and shows the new config and report fields."""

from __future__ import annotations

from pathlib import Path

import pytest

from trestle.server import doctor
from trestle.server.doctor import build_doctor_report, gc_lines
from trestle.server.gc import GCReport


def test_storage_bytes_come_from_the_tolerant_walker(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Path] = []

    def fake(path: Path) -> int:
        seen.append(path)
        return 7

    monkeypatch.setattr(doctor, "dir_size", fake)
    report = build_doctor_report(home=home, plugin_dirs=[])
    assert report.storage_bytes == 14
    assert [p.name for p in seen] == ["runs", "snapshots"]


def test_storage_bytes_survive_a_missing_directory(home: Path) -> None:
    (home / "runs" / "2026-01" / "r_x" / "work").mkdir(parents=True)
    (home / "runs" / "2026-01" / "r_x" / "work" / "f").write_bytes(b"abc")
    report = build_doctor_report(home=home, plugin_dirs=[])
    assert report.storage_bytes == 3


def test_doctor_lines_show_retention_keys_and_gc_fields(home: Path) -> None:
    report = build_doctor_report(home=home, plugin_dirs=[], run_gc_pass=True)
    lines = report.lines()
    assert "  keep_work_hours: 0" in lines
    assert "  keep_failed_work_hours: 168" in lines
    assert "  gc_interval_minutes: 60" in lines
    assert any(line.strip().startswith("work_dirs_removed:") for line in lines)
    assert any(line.strip().startswith("scratch_bytes_freed:") for line in lines)


def test_gc_lines_show_kept_by_reason() -> None:
    lines = gc_lines(GCReport(kept={"live": 2, "key live": 1}))
    assert "kept_live: 2" in lines
    assert "kept_key live: 1" in lines
