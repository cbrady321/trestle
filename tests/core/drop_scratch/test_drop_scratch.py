"""Agents and scratch (purge design, "Agents: cleanup without asking", 2026-12-04): the optional
`run(drop_scratch=...)` policy, recorded in the `created` row only when given, and the
`drop_scratch` tool."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.core.spine import support
from tests.proof import tolerances
from trestle.common import codes
from trestle.common.types import RequestOutcome, RunView
from trestle.server.gc import is_settled
from trestle.server.ledger import RunLedger, ledger_path, run_dir_for
from trestle.server.main import Kernel
from trestle.server.pins import PinStore
from trestle.server.recovery import seed_interrupted_run

SETTLE_S = tolerances.JOIN_WAIT_S
NO_WAIT = 0  # wait_ms=0: return the first frame at once


@pytest.fixture
def kernel(tmp_path: Path) -> Iterator[Kernel]:
    k = support.spine_kernel(home=tmp_path / "home")
    yield k


def _run(kernel: Kernel, plugin: str, **kw: object) -> RunView:
    args = {"message": "x"} if plugin == "echo" else {}
    view = kernel.control.run(plugin=plugin, args=args, completion="terminal", **kw)  # type: ignore[arg-type]
    assert isinstance(view, RunView), view
    return view


def _created(kernel: Kernel, run_id: str) -> dict[str, object]:
    created = RunLedger.open(ledger_path(run_dir_for(kernel.home, run_id))).last_kind("created")
    assert created is not None
    return created


def _work(kernel: Kernel, run_id: str) -> Path:
    return run_dir_for(kernel.home, run_id) / "work"


def _settled(kernel: Kernel, run_id: str) -> bool:
    return support.wait_until(
        lambda: is_settled(kernel.home, run_dir_for(kernel.home, run_id)), SETTLE_S
    )


# ---- request validation --------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["bogus", "", "ALWAYS", 3, True, ["never"]])
def test_an_unknown_drop_scratch_is_refused_before_a_run_id(kernel: Kernel, bad: object) -> None:
    out = kernel.control.run(
        plugin="echo", args={"message": "x"}, wait_ms=NO_WAIT, drop_scratch=bad
    )  # type: ignore[arg-type]
    assert isinstance(out, RequestOutcome), out
    assert out.code == codes.INVALID_ARGS
    assert out.origin == "admission" and not out.retryable
    assert "drop_scratch" in out.message
    assert not list((kernel.home / "runs").glob("*/r_*"))


@pytest.mark.parametrize("policy", ["on_success", "always", "never"])
def test_each_policy_is_recorded_in_the_created_row(kernel: Kernel, policy: str) -> None:
    view = _run(kernel, "echo", drop_scratch=policy)
    assert _created(kernel, view.run_id)["drop_scratch"] == policy


def test_an_omitted_drop_scratch_leaves_the_field_absent(kernel: Kernel) -> None:
    view = _run(kernel, "echo")
    assert "drop_scratch" not in _created(kernel, view.run_id)


# ---- end to end through the service's reclaimer --------------------------------------------------


@pytest.fixture
def serving(kernel: Kernel) -> Iterator[Kernel]:
    kernel.start_service()
    try:
        yield kernel
    finally:
        kernel.stop_service()


def test_a_succeeded_run_loses_its_scratch_by_default(serving: Kernel) -> None:
    view = _run(serving, "echo")
    assert view.state == "succeeded"
    assert support.wait_until(lambda: not _work(serving, view.run_id).exists(), SETTLE_S)
    assert ledger_path(run_dir_for(serving.home, view.run_id)).exists()


def test_a_failed_run_keeps_its_scratch_by_default(serving: Kernel) -> None:
    view = _run(serving, "raiser")
    assert view.state == "failed"
    assert _settled(serving, view.run_id)
    assert serving.reclaimer is not None
    serving.reclaimer.enqueue(view.run_id)  # a second pass changes nothing
    assert not support.wait_until(lambda: not _work(serving, view.run_id).exists(), 1.0)


def test_a_failed_run_with_drop_scratch_always_loses_its_scratch(serving: Kernel) -> None:
    view = _run(serving, "raiser", drop_scratch="always")
    assert view.state == "failed"
    assert support.wait_until(lambda: not _work(serving, view.run_id).exists(), SETTLE_S)


# ---- drop_scratch --------------------------------------------------------------------------------


def test_drop_scratch_frees_a_settled_runs_scratch_and_keeps_the_record(kernel: Kernel) -> None:
    view = _run(kernel, "raiser", drop_scratch="never")
    assert _settled(kernel, view.run_id)
    work = _work(kernel, view.run_id)
    (work / "blob").write_bytes(b"x" * 4096)
    out = kernel.control.drop_scratch(view.run_id)
    assert isinstance(out, dict), out
    assert out["run_id"] == view.run_id
    assert isinstance(out["freed_bytes"], int) and out["freed_bytes"] >= 4096
    assert not work.exists()
    assert ledger_path(run_dir_for(kernel.home, view.run_id)).exists()
    again = kernel.control.drop_scratch(view.run_id)
    assert again == {"run_id": view.run_id, "freed_bytes": 0}


def test_drop_scratch_of_an_unknown_run_is_an_invalid_handle(kernel: Kernel) -> None:
    for target in ("r_nosuchrun", "../etc", "/tmp/x", ""):
        out = kernel.control.drop_scratch(target)
        assert isinstance(out, RequestOutcome), target
        assert out.code == codes.INVALID_HANDLE and not out.retryable


def test_drop_scratch_of_a_pinned_run_is_refused(kernel: Kernel) -> None:
    view = _run(kernel, "echo", drop_scratch="never")
    assert _settled(kernel, view.run_id)
    PinStore.open(kernel.home).pin(view.run_id)
    out = kernel.control.drop_scratch(view.run_id)
    assert isinstance(out, RequestOutcome)
    assert out.code == codes.DROP_SCRATCH_PINNED and not out.retryable
    assert _work(kernel, view.run_id).exists()


def test_drop_scratch_of_an_unsettled_run_is_not_finalized(kernel: Kernel) -> None:
    run_dir = seed_interrupted_run(kernel.home, "r_unsettled", last_kind="started")
    out = kernel.control.drop_scratch("r_unsettled")
    assert isinstance(out, RequestOutcome)
    assert out.code == codes.NOT_FINALIZED and out.retryable
    assert (run_dir / "work").exists()
