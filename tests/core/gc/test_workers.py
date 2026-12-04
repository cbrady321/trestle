"""GCLoop and ScratchReclaimer, the service's two GC workers (purge design sections 1 and 2)."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from tests.core.gc.conftest import HOUR, cfg, make_run, wait_for
from trestle.server import gc
from trestle.server.config import TrestleConfig
from trestle.server.gc import GCLoop, GCReport, ScratchReclaimer
from trestle.server.home import GC_LOCK, Ownership, file_lock, locks_dir, write_marker
from trestle.server.pins import PinStore

# --- GCLoop ---


def test_first_pass_is_delayed_then_on_interval(home: Path) -> None:
    started = time.monotonic()
    calls: list[float] = []

    def fake(home_: Path, config: TrestleConfig | None) -> GCReport:
        calls.append(time.monotonic() - started)
        return GCReport(runs_examined=len(calls))

    loop = GCLoop(home, cfg(), interval_s=0.05, first_delay_s=0.2, run=fake)
    loop.start()
    try:
        assert wait_for(lambda: len(calls) >= 3)
    finally:
        loop.stop()
    assert calls[0] >= 0.2
    assert all(b - a >= 0.045 for a, b in zip(calls, calls[1:], strict=False))
    state = loop.state()
    assert state["enabled"] is True and state["interval_s"] == 0.05
    assert isinstance(state["last_result"], dict) and state["last_error"] is None
    assert isinstance(state["last_pass_at"], float)


def test_default_first_delay_and_interval_from_config(home: Path) -> None:
    loop = GCLoop(home, cfg(gc_interval_minutes=60))
    assert loop.interval_s == 3600.0
    assert 60.0 <= loop.first_delay_s <= 300.0


def test_zero_interval_disables_the_loop(home: Path) -> None:
    loop = GCLoop(home, cfg(gc_interval_minutes=0))
    loop.start()
    assert loop.state()["enabled"] is False
    assert loop._thread is None
    loop.stop()


def test_a_raised_pass_does_not_kill_the_loop(home: Path) -> None:
    calls: list[int] = []

    def flaky(home_: Path, config: TrestleConfig | None) -> GCReport:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("disk on fire")
        return GCReport()

    loop = GCLoop(home, cfg(), interval_s=0.01, first_delay_s=0.0, run=flaky)
    loop.start()
    try:
        assert wait_for(lambda: len(calls) >= 3)
    finally:
        loop.stop()
    assert loop.last_error is None and loop.last_result is not None


def test_a_raised_pass_records_its_error(home: Path) -> None:
    def broken(home_: Path, config: TrestleConfig | None) -> GCReport:
        raise RuntimeError("boom")

    loop = GCLoop(home, cfg(), interval_s=10, first_delay_s=0.0, run=broken)
    loop.start()
    try:
        assert wait_for(lambda: loop.last_error is not None)
    finally:
        loop.stop()
    assert loop.state()["last_error"] == "RuntimeError: boom"


def test_two_servers_make_one_effective_pass(home: Path) -> None:
    make_run(home, "r_a")
    loop = GCLoop(home, cfg(), interval_s=10, first_delay_s=0.0)
    with file_lock(locks_dir(home) / GC_LOCK) as held:  # the other server's pass
        assert held
        loop.start()
        assert wait_for(lambda: loop.last_result is not None)
        loop.stop()
    assert loop.last_result is not None and loop.last_result["skipped"] is True
    assert (home / "runs" / "2026-11" / "r_a" / "work").exists()


# --- ScratchReclaimer ---


def test_reclaimer_frees_a_released_run(home: Path, tmp_path: Path) -> None:
    run = make_run(home, "r_rel", marker=True, ended_at=time.time() - HOUR)
    reclaimer = ScratchReclaimer(home, cfg())
    reclaimer.start()
    ownership = Ownership(home=home, server_id="srv")
    ownership.on_released = reclaimer.enqueue
    ownership.adopt("r_rel", os.open(tmp_path / "owner.lock", os.O_RDWR | os.O_CREAT))
    try:
        ownership.release("r_rel")
        assert wait_for(lambda: not (run / "work").exists())
        assert reclaimer.idle() and reclaimer.queue_depth == 0
    finally:
        reclaimer.stop()


def test_release_hook_errors_are_swallowed(home: Path, tmp_path: Path) -> None:
    make_run(home, "r_rel", marker=True)
    ownership = Ownership(home=home, server_id="srv")

    def bad(run_id: str) -> None:
        raise RuntimeError(run_id)

    ownership.on_released = bad
    ownership.adopt("r_rel", os.open(tmp_path / "owner.lock", os.O_RDWR | os.O_CREAT))
    ownership.release("r_rel")
    assert not (home / "live" / "r_rel").exists()


def test_release_hook_not_called_for_a_run_that_is_not_terminal(home: Path, tmp_path: Path) -> None:
    make_run(home, "r_run", marker=True, terminal=None)
    seen: list[str] = []
    ownership = Ownership(home=home, server_id="srv", on_released=seen.append)
    ownership.adopt("r_run", os.open(tmp_path / "owner.lock", os.O_RDWR | os.O_CREAT))
    ownership.release("r_run")
    assert seen == []


def test_stale_entries_do_nothing(home: Path) -> None:
    marked = make_run(home, "r_marked")
    write_marker(home, "r_marked", {"month": "2026-11"})  # re-marked since it was queued
    pinned = make_run(home, "r_pinned")
    assert PinStore.open(home).pin("r_pinned")
    reclaimer = ScratchReclaimer(home, cfg())
    reclaimer.start()
    try:
        for run_id in ("r_marked", "r_pinned", "r_unknown", "r_pinned"):
            reclaimer.enqueue(run_id)
        assert reclaimer.idle()
    finally:
        reclaimer.stop()
    assert (marked / "work").exists() and (pinned / "work").exists()
    assert reclaimer.last_error is None


def test_reclaimer_respects_keep_work_hours(home: Path) -> None:
    run = make_run(home, "r_ok", ended_at=time.time() - 60)
    reclaimer = ScratchReclaimer(home, cfg(keep_work_hours=1))
    reclaimer.start()
    try:
        reclaimer.enqueue("r_ok")
        assert reclaimer.idle()
    finally:
        reclaimer.stop()
    assert (run / "work").exists()


def test_a_failing_entry_does_not_stop_the_worker(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = make_run(home, "r_ok", ended_at=time.time() - HOUR)
    real = gc.reclaim_scratch
    lock = threading.Lock()
    calls: list[str] = []

    def flaky(home_: Path, run_dir: Path, **kwargs: object) -> int:
        with lock:
            calls.append(run_dir.name)
            first = len(calls) == 1
        if first:
            raise OSError("nope")
        return real(home_, run_dir, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(gc, "reclaim_scratch", flaky)
    reclaimer = ScratchReclaimer(home, cfg())
    reclaimer.start()
    try:
        reclaimer.enqueue("r_ok")
        reclaimer.enqueue("r_ok")
        assert reclaimer.idle()
    finally:
        reclaimer.stop()
    assert reclaimer.last_error == "r_ok: nope"
    assert not (run / "work").exists()


def test_create_kernel_starts_no_gc_workers(kernel: object) -> None:
    # this kernel's own workers: other tests' serving kernels may still be winding down threads
    assert getattr(kernel, "reclaimer", None) is None
    assert getattr(kernel, "gc_loop", None) is None
