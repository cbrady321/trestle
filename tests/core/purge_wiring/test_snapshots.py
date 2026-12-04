"""`materialize_snapshot` and the snapshots lock (purge design, section 4)."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from trestle.server.home import SNAPSHOTS_LOCK, file_lock, locks_dir
from trestle.server.snapshots import materialize_snapshot

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "plugins" / "echo.py"


def _source(tmp_path: Path) -> Path:
    path = tmp_path / "echo.py"
    path.write_bytes(FIXTURE.read_bytes())
    return path


def test_materialize_waits_for_the_snapshots_lock(home: Path, tmp_path: Path) -> None:
    source = _source(tmp_path)
    done = threading.Event()

    def run() -> None:
        materialize_snapshot(source, "echo", home=home)
        done.set()

    with file_lock(locks_dir(home) / SNAPSHOTS_LOCK) as held:
        assert held
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        # the schema extraction and validation run before the lock; give them time to reach it
        assert not done.wait(1.5)
    assert done.wait(30)
    thread.join()
    (snap,) = (home / "snapshots").iterdir()
    assert (snap / "plugin.py").is_file()


def test_rematerialize_refreshes_the_directory_mtime(home: Path, tmp_path: Path) -> None:
    source = _source(tmp_path)
    first = materialize_snapshot(source, "echo", home=home)
    snap_dir = Path(first.source_path).parent
    old = time.time() - 7200
    os.utime(snap_dir, (old, old))
    second = materialize_snapshot(source, "echo", home=home)
    assert second.snapshot_id == first.snapshot_id
    assert snap_dir.stat().st_mtime > old + 3600
