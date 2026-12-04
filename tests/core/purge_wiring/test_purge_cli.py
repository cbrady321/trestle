"""`trestle purge`: modes, `--json`, exit codes."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from tests.core.purge_wiring.conftest import seed_settled
from trestle import cli
from trestle.server import gc
from trestle.server.home import GC_LOCK, file_lock, locks_dir


class _Spy:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def __call__(self, home: Path, **kwargs: object) -> gc.GCReport:
        self.calls.append(kwargs)
        return gc.GCReport(runs_examined=3, storage_bytes=1234)


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> _Spy:
    spy = _Spy()
    monkeypatch.setattr(gc, "purge", spy)
    return spy


def test_default_mode_is_scratch_only(home: Path, spy: _Spy) -> None:
    assert cli.main(["purge", "--home", str(home)]) == 0
    (call,) = spy.calls
    assert call["older_than_s"] is None and call["all_runs"] is False and call["dry_run"] is False


@pytest.mark.parametrize(
    ("text", "seconds"), [("30m", 1800.0), ("12h", 43200.0), ("7d", 604800.0), ("90s", 90.0)]
)
def test_older_than_parses_durations(home: Path, spy: _Spy, text: str, seconds: float) -> None:
    assert cli.main(["purge", "--home", str(home), "--older-than", text]) == 0
    assert spy.calls[0]["older_than_s"] == seconds


def test_all_and_dry_run_pass_through(home: Path, spy: _Spy) -> None:
    assert cli.main(["purge", "--home", str(home), "--all", "--dry-run"]) == 0
    assert spy.calls[0]["all_runs"] is True and spy.calls[0]["dry_run"] is True


@pytest.mark.parametrize("bad", ["7", "abc", "1.5h", ""])
def test_a_bad_older_than_exits_1(
    home: Path, spy: _Spy, bad: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["purge", "--home", str(home), "--older-than", bad]) == 1
    assert "--older-than" in capsys.readouterr().err
    assert spy.calls == []


def test_older_than_with_all_exits_1(home: Path, spy: _Spy) -> None:
    assert cli.main(["purge", "--home", str(home), "--older-than", "1d", "--all"]) == 1
    assert spy.calls == []


def test_json_prints_the_report_fields(
    home: Path, spy: _Spy, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["purge", "--home", str(home), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["runs_examined"] == 3 and data["storage_bytes"] == 1234
    assert "kept" in data


def test_text_output_names_the_numbers(
    home: Path, spy: _Spy, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["purge", "--home", str(home)]) == 0
    out = capsys.readouterr().out
    assert "runs_examined: 3" in out
    assert "bytes_held: 1234" in out


def test_a_held_gc_lock_exits_75_after_the_wait(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with file_lock(locks_dir(home) / GC_LOCK) as held:
        assert held
        started = time.monotonic()
        code = cli.main(["purge", "--home", str(home), "--wait-s", "0.3"])
    assert code == 75
    assert time.monotonic() - started >= 0.3
    assert "try again shortly" in capsys.readouterr().err


def test_a_lock_released_inside_the_wait_runs(home: Path) -> None:
    holder = file_lock(locks_dir(home) / GC_LOCK)
    holder.__enter__()
    threading.Timer(0.3, lambda: holder.__exit__(None, None, None)).start()
    assert cli.main(["purge", "--home", str(home), "--wait-s", "10"]) == 0


def test_end_to_end_frees_scratch_of_a_settled_run(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir = seed_settled(home, "r_big", work_bytes=4096)
    from trestle.server.home import remove_marker

    remove_marker(home, "r_big")
    assert cli.main(["purge", "--home", str(home), "--dry-run"]) == 0
    assert (run_dir / "work" / "tmp" / "part0").exists()
    capsys.readouterr()
    assert cli.main(["purge", "--home", str(home), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["work_dirs_removed"] == 1 and data["scratch_bytes_freed"] >= 4096
    assert not (run_dir / "work").exists()
