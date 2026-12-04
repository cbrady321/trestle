"""Deletion-path fixes from the implementation review: a run pinned mid-pass keeps its artifacts;
an unreadable directory never stops a pass; read-only trees are deleted and only bytes actually
gone are counted; a failed service start leaves no cleanup threads."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from tests.core.gc.conftest import DAY, NOW, cfg, make_run
from trestle.server import gc
from trestle.server.gc import dir_size, run_gc
from trestle.server.pins import PinStore


def test_run_pinned_mid_pass_keeps_its_due_artifacts(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # artifacts past artifact_days (due), the run itself well inside metadata_days
    run = make_run(home, "r_mid", ended_at=NOW - 10 * DAY, artifacts={"art_due": 10})
    real = gc._measure_run

    def measure_then_pin(run_dir: Path) -> gc._RunSizes:
        assert PinStore.open(home).pin("r_mid")  # after the pass read pins.json
        return real(run_dir)

    monkeypatch.setattr(gc, "_measure_run", measure_then_pin)
    report = run_gc(home, cfg(), now=NOW)
    assert (run / "evidence" / "artifacts" / "art_due").exists()
    assert report.artifacts_collected == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
def test_an_unreadable_directory_does_not_stop_a_pass(home: Path) -> None:
    live = make_run(home, "r_live", marker=True, terminal=None, finalized=False)
    locked = live / "work" / "tmp" / "locked"
    locked.mkdir()
    (locked / "f").write_bytes(b"x" * 10)
    locked.chmod(0)
    old = make_run(home, "r_old", ended_at=NOW - 400 * DAY)
    try:
        assert dir_size(live) >= 0  # no PermissionError
        report = run_gc(home, cfg(), now=NOW)
        assert report.runs_removed == 1 and not old.exists()
    finally:
        locked.chmod(stat.S_IRWXU)


def test_a_read_only_tree_is_deleted_and_counted(home: Path) -> None:
    run = make_run(home, "r_ro", work_bytes=0)
    cache = run / "work" / "tmp" / "gomod" / "pkg"
    cache.mkdir(parents=True)
    (cache / "mod.go").write_bytes(b"g" * 500)
    cache.chmod(0o555)
    (cache.parent).chmod(0o555)
    report = run_gc(home, cfg(), now=NOW)
    assert not (run / "work").exists()
    assert not any(p.name.startswith(".work-trash") for p in run.iterdir())
    assert report.scratch_bytes_freed >= 500


def test_a_service_start_that_cannot_lock_starts_no_cleanup_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trestle.server import main as main_mod

    kernel = main_mod.create_kernel(home=tmp_path / "home", plugin_dirs=[])

    def refuse(*_a: object, **_k: object) -> object:
        raise OSError("lock held")

    monkeypatch.setattr(main_mod.ServerLock, "acquire", refuse)
    with pytest.raises(OSError):
        kernel.start_service()
    assert kernel.reclaimer is None and kernel.gc_loop is None
    if kernel.reaper is not None:
        kernel.reaper.stop()
