"""`Kernel.start_service` starts the reclaimer and the periodic GC; a CLI kernel starts neither."""

from __future__ import annotations

from pathlib import Path

import pytest

from trestle.server import main as main_module
from trestle.server.main import create_kernel


class _Recorder:
    instances: list[_Recorder] = []

    def __init__(self, home: Path, config: object = None) -> None:
        self.home = home
        self.config = config
        self.events: list[str] = []
        self.enqueued: list[str] = []
        _Recorder.instances.append(self)

    def start(self) -> None:
        self.events.append("start")

    def stop(self) -> None:
        self.events.append("stop")

    def enqueue(self, run_id: str) -> None:
        self.enqueued.append(run_id)


class _Reclaimer(_Recorder):
    pass


class _Loop(_Recorder):
    pass


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    _Recorder.instances = []
    monkeypatch.setattr(main_module, "ScratchReclaimer", _Reclaimer)
    monkeypatch.setattr(main_module, "GCLoop", _Loop)


def test_start_service_starts_and_stop_service_stops_both(home: Path, fakes: None) -> None:
    kernel = create_kernel(home=home, plugin_dirs=[], skip_recovery=True)
    assert kernel.reclaimer is None and kernel.gc_loop is None
    kernel.start_service()
    try:
        assert isinstance(kernel.reclaimer, _Reclaimer)
        assert isinstance(kernel.gc_loop, _Loop)
        assert kernel.reclaimer.events == ["start"]
        assert kernel.gc_loop.events == ["start"]
        assert kernel.reclaimer.home == home and kernel.gc_loop.home == home
    finally:
        kernel.stop_service()
    assert kernel.reclaimer.events == ["start", "stop"]
    assert kernel.gc_loop.events == ["start", "stop"]


def test_start_service_feeds_the_reclaimer_from_both_hooks(home: Path, fakes: None) -> None:
    kernel = create_kernel(home=home, plugin_dirs=[], skip_recovery=True)
    kernel.start_service()
    try:
        assert kernel.ownership is not None and kernel.reaper is not None
        assert kernel.ownership.on_released is not None
        assert kernel.reaper.on_finished is not None
        kernel.ownership.on_released("r_one")
        kernel.reaper.on_finished("r_two")
        assert isinstance(kernel.reclaimer, _Reclaimer)
        assert kernel.reclaimer.enqueued == ["r_one", "r_two"]
    finally:
        kernel.stop_service()


def test_a_cli_kernel_starts_neither(home: Path, fakes: None) -> None:
    kernel = create_kernel(home=home, plugin_dirs=[], skip_recovery=True)
    assert kernel.reclaimer is None and kernel.gc_loop is None
    assert kernel.ownership is not None and kernel.reaper is not None
    assert kernel.ownership.on_released is None
    assert kernel.reaper.on_finished is None
    assert _Recorder.instances == []


def test_real_reclaimer_and_loop_start_and_stop(home: Path) -> None:
    kernel = create_kernel(home=home, plugin_dirs=[], skip_recovery=True)
    kernel.start_service()
    try:
        assert kernel.reclaimer is not None and kernel.gc_loop is not None
        assert "interval_s" in kernel.gc_loop.state()
    finally:
        kernel.stop_service()
