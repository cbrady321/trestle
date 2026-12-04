"""The purge design's retention keys: toml, environment and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from trestle.server.config import RetentionConfig, load_config

KEYS = ("keep_work_hours", "keep_failed_work_hours", "gc_interval_minutes")
ENV = {
    "keep_work_hours": "TRESTLE_KEEP_WORK_HOURS",
    "keep_failed_work_hours": "TRESTLE_KEEP_FAILED_WORK_HOURS",
    "gc_interval_minutes": "TRESTLE_GC_INTERVAL_MINUTES",
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ENV.values():
        monkeypatch.delenv(name, raising=False)


def _write(home: Path, body: str) -> None:
    home.mkdir(exist_ok=True)
    (home / "config.toml").write_text(body, encoding="utf-8")


def test_defaults(tmp_path: Path) -> None:
    r = load_config(tmp_path).retention
    assert (r.keep_work_hours, r.keep_failed_work_hours, r.gc_interval_minutes) == (0, 168, 60)


def test_toml_parses(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "[retention]\nkeep_work_hours = 3\nkeep_failed_work_hours = 0\ngc_interval_minutes = 0\n",
    )
    r = load_config(tmp_path).retention
    assert (r.keep_work_hours, r.keep_failed_work_hours, r.gc_interval_minutes) == (3, 0, 0)


def test_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tmp_path, "[retention]\nkeep_work_hours = 3\n")
    monkeypatch.setenv("TRESTLE_KEEP_WORK_HOURS", "5")
    monkeypatch.setenv("TRESTLE_KEEP_FAILED_WORK_HOURS", "6")
    monkeypatch.setenv("TRESTLE_GC_INTERVAL_MINUTES", "7")
    r = load_config(tmp_path).retention
    assert (r.keep_work_hours, r.keep_failed_work_hours, r.gc_interval_minutes) == (5, 6, 7)


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("value", ["-1", "1.5", "true", '"2"'])
def test_bad_toml_value_stops_the_load(tmp_path: Path, key: str, value: str) -> None:
    _write(tmp_path, f"[retention]\n{key} = {value}\n")
    with pytest.raises(ValueError, match=key):
        load_config(tmp_path)


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("value", ["-1", "x", "1.5"])
def test_bad_env_value_stops_the_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    monkeypatch.setenv(ENV[key], value)
    with pytest.raises(ValueError, match=ENV[key]):
        load_config(tmp_path)


def test_direct_construction_is_validated() -> None:
    with pytest.raises(ValueError, match="gc_interval_minutes"):
        RetentionConfig(gc_interval_minutes=-5)
