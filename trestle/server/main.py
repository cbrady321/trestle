"""Trestle kernel bootstrap and MCP surface."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from trestle.common.bind import LOOPBACK_HOST
from trestle.common.ids import generate_server_id
from trestle.common.types import PublishView, RequestOutcome, RunView
from trestle.query.catalog import VIEW_CATALOG_URI, view_catalog
from trestle.server import authoring
from trestle.server.admission import Admission
from trestle.server.callbacks import CallbackSender
from trestle.server.conductor import Conductor
from trestle.server.config import ProfileConfig, load_config
from trestle.server.control import ControlSurface
from trestle.server.credentials import load_credentials
from trestle.server.gc import GCLoop, ScratchReclaimer
from trestle.server.home import (
    Ownership,
    ServerLock,
    check_home,
    live_servers,
    raise_nofile_limit,
)
from trestle.server.mcp_schema import FetchWindowArg, QueryViewArg
from trestle.server.mcp_sessions import McpSessions, SessionWatch
from trestle.server.plugin_paths import check_plugin_dirs, resolve_plugin_dirs
from trestle.server.pool import Pool
from trestle.server.progress_relay import ProgressRelay
from trestle.server.project import Project
from trestle.server.reaper import Reaper
from trestle.server.registry import Registry
from trestle.server.runs import RunRegistry
from trestle.server.scheduler import Scheduler


def default_home() -> Path:
    return Path(os.environ.get("TRESTLE_HOME", Path.home() / ".trestle"))


@dataclass
class Kernel:
    home: Path
    control: ControlSurface
    registry: Registry
    profile: ProfileConfig = ProfileConfig()
    # v0.3.1 Problem A: this process's server identity (`created.owner`), its owner locks, its
    # reaper and, once it serves, its server lock file
    ownership: Ownership | None = None
    reaper: Reaper | None = None
    server_lock: ServerLock | None = field(default=None, repr=False)
    # change 2a: a serving process's watch over the MCP sessions it opened (a CLI kernel has none)
    sessions: McpSessions | None = field(default=None, repr=False)
    # run callbacks: the sender of this home's pending callbacks (a run of this kernel's is kicked
    # when it completes; a serving process also goes through the pending folder)
    callbacks: CallbackSender | None = field(default=None, repr=False)
    # purge design sections 1 and 2: a serving process's scratch reclaimer and periodic GC (a CLI
    # kernel has neither)
    reclaimer: ScratchReclaimer | None = field(default=None, repr=False)
    gc_loop: GCLoop | None = field(default=None, repr=False)

    @property
    def server_id(self) -> str:
        assert self.ownership is not None
        return self.ownership.server_id

    def start_service(self, *, port: int | None = None, version: str | None = None) -> None:
        """What a serving process adds to its kernel (`trestle serve`, `trestle ops serve`): the
        soft RLIMIT_NOFILE raised to the hard limit, its lock file `home/servers/<id>.lock`
        (naming the snapshots it serves, kept current on every registry change) and the reaper
        thread, every 10 s, woken early by a waiter whose run's owner is gone, the scratch
        reclaimer (fed by `Ownership.on_released` and `Reaper.on_finished`) and the periodic GC."""
        if self.server_lock is not None:
            return
        raise_nofile_limit()
        lock = ServerLock.acquire(self.home, self.server_id, port=port, version=version)
        self.server_lock = lock
        # after the lock: a start that fails to acquire it leaves no cleanup threads behind
        config = load_config(self.home)
        self.reclaimer = ScratchReclaimer(self.home, config)
        self.gc_loop = GCLoop(self.home, config)
        self.reclaimer.start()
        self.gc_loop.start()
        if self.ownership is not None:
            self.ownership.on_released = self.reclaimer.enqueue
        lock.update(snap.snapshot_id for snap in self.registry.snapshots.values())
        self.registry.on_change = lambda snaps: lock.update(s.snapshot_id for s in snaps.values())
        self.control.version = version
        if self.ownership is not None:
            self.sessions = McpSessions(self.home, self.server_id, self.ownership)
        if self.reaper is not None:
            # each 10 s pass also sweeps the sessions: idle expiry and the file's pruning
            if self.sessions is not None:
                self.reaper.on_pass = _chain(self.reaper.on_pass, self.sessions.sweep)
            self.control.project.on_owner_gone = self.reaper.wake
            if self.reclaimer is not None:
                self.reaper.on_finished = self.reclaimer.enqueue
            if self.callbacks is not None:
                # each pass also sends the callbacks of runs that ended elsewhere (a dead owner's,
                # finalized interrupted by a reaper)
                self.reaper.on_pass = _chain(self.reaper.on_pass, self.callbacks.scan)
            self.reaper.start()
            self.reaper.wake()  # a first pass now: this server's seen_at (rule 5's reserve)
        if self.callbacks is not None:
            # at start: every pending callback whose run has ended, those the start pass just
            # finalized interrupted included
            self.callbacks.scan()

    def stop_service(self) -> None:
        """What a serving process stops on a graceful exit: the periodic GC, the reclaimer and the
        reaper. Each stop only signals its thread; none waits for a pass already running."""
        for service in (self.gc_loop, self.reclaimer, self.reaper):
            if service is not None:
                service.stop()


def _chain(first: Callable[[], None] | None, then: Callable[[], None]) -> Callable[[], None]:
    def both() -> None:
        try:
            if first is not None:
                first()
        finally:
            then()

    return both


def create_kernel(
    home: Path | None = None,
    plugin_dirs: list[Path] | None = None,
    *,
    cli_plugin_dirs: list[Path] | None = None,
    skip_recovery: bool = False,
) -> Kernel:
    """Build a kernel on `home`. Before anything else the home must be on a local file system
    and have format 2 (a fresh home is given it; a v0.3.0 home is refused until `trestle init
    --upgrade`). Unless `skip_recovery`, the start runs one reaper pass: only runs whose owner is
    dead are finalized, never a live server's (startup recovery of every run is gone)."""
    trestle_home = home or default_home()
    check_home(trestle_home)
    if plugin_dirs is not None:
        dirs = plugin_dirs
    else:
        dirs = resolve_plugin_dirs(trestle_home, cli_dirs=cli_plugin_dirs)
        # before any work: a missing --plugin-dir folder refuses the start
        check_plugin_dirs(trestle_home, dirs, from_cli=bool(cli_plugin_dirs))
    ownership = Ownership(home=trestle_home, server_id=generate_server_id())
    reaper = Reaper(trestle_home, server_id=ownership.server_id)
    if not skip_recovery:
        # no key rebuild at start (Problem B): home/keys/ is repaired only by
        # `trestle doctor --rebuild-keys` and `trestle init --upgrade`
        reaper.pass_once(scan_debris=True)

    registry = Registry(home=trestle_home, plugin_dirs=dirs)
    registry.refresh()
    config = load_config(trestle_home)
    # v0.3.1 rules 4 and 5: this server's FIFO, bounded per server (read at start), and the home's
    # one slot pool (home/sched.json), whose size is read from config.toml at each grant
    pool = Pool(home=trestle_home, server_id=ownership.server_id)
    scheduler = Scheduler(
        max_running=config.max_running_runs,
        queue_depth=config.queue_depth,
        max_held=config.max_held_runs,
        pool=pool,
    )
    run_registry = RunRegistry()
    admission = Admission(
        home=trestle_home,
        registry=registry,
        scheduler=scheduler,
        ownership=ownership,
        profile=config.profile,
        # change 3: the identity tables, read once here like the profile; values at admission
        credentials=load_credentials(trestle_home),
        callback_allow=config.callback_allow,
        own_ports=lambda: own_ports(trestle_home),
    )
    sender = CallbackSender(trestle_home)

    def complete(run_id: str) -> None:
        # the owner removes a finished run's marker, frees its slot (its home/sched.json entry)
        # and closes its owner lock, in one locked step (v0.3.1 rules 2 and 7)
        try:
            ownership.release(run_id, locked=pool.settle)
        finally:
            # the terminal row is written: the run's callback, if it has one, goes now
            sender.kick(run_id)

    scheduler.on_complete = complete
    # each reaper pass (every 10 s) writes this server's seen_at, the reserve's liveness (rule 5)
    reaper.on_pass = scheduler.seen
    conductor = Conductor(
        home=trestle_home,
        scheduler=scheduler,
        run_registry=run_registry,
    )
    project = Project(
        home=trestle_home,
        registry=registry,
        run_registry=run_registry,
        session_scoped_cancel=config.profile.restricted,
        allowlist=config.profile.allowlist if config.profile.restricted else None,
    )
    control = ControlSurface(
        admission=admission,
        project=project,
        conductor=conductor,
        scheduler=scheduler,
    )
    return Kernel(
        home=trestle_home,
        control=control,
        registry=registry,
        profile=config.profile,
        ownership=ownership,
        reaper=reaper,
        callbacks=sender,
    )


def own_ports(home: Path) -> frozenset[int]:
    """The ports a run callback may not name: Trestle's default MCP and ops ports and the port of
    every live server on the home."""
    ports = {DEFAULT_PORT, DEFAULT_OPS_PORT}
    for server in live_servers(home):
        port = server.get("port")
        if isinstance(port, int) and not isinstance(port, bool):
            ports.add(port)
    return frozenset(ports)


def _wire_result(value: RequestOutcome | RunView | PublishView | dict[str, Any]) -> dict[str, Any]:
    if isinstance(value, RequestOutcome):
        return value.to_dict()
    if isinstance(value, RunView):
        return value.to_dict()
    if isinstance(value, PublishView):
        return value.to_dict()
    return value


def _caller_session() -> str | None:
    """The MCP session id of the tool call being served, or None outside an MCP session."""
    from fastmcp.server.dependencies import get_context

    try:
        return get_context().session_id
    except RuntimeError:
        return None


def _progress_relay() -> ProgressRelay | None:
    """T2: a relay sending the waiting call's MCP progress notifications, or None when the request
    carried no progress token (or is not an MCP request): the wait then sends nothing."""
    from fastmcp.server.dependencies import get_context

    try:
        ctx = get_context()
        meta = ctx.request_context.meta if ctx.request_context is not None else None
    except (RuntimeError, AttributeError, ValueError):
        return None
    if meta is None or meta.progressToken is None:
        return None

    async def send(progress: float, message: str) -> None:
        await ctx.report_progress(progress, None, message)

    return ProgressRelay(send)


def attach_registry_version_mirror(mcp: Any, kernel: Kernel) -> None:
    """Mirror CatalogView.registry_version on MCP tools/list (R-REG-6)."""
    import mcp.types as mt

    original = mcp._list_tools_mcp

    async def list_tools_with_registry_version(
        request: mt.ListToolsRequest,
    ) -> mt.ListToolsResult:
        # the refresh validates dropped-in plugins: it runs on the admission thread, not the loop
        await asyncio.wrap_future(kernel.control.submit_refresh())
        result = await original(request)
        return mt.ListToolsResult(
            tools=result.tools,
            nextCursor=result.nextCursor,
            _meta={"registry_version": kernel.registry.registry_version},
        )

    mcp._list_tools_mcp = list_tools_with_registry_version


LISTENING_PREFIX = "trestle: listening "
DEFAULT_PORT = 18732
DEFAULT_OPS_PORT = 18733  # `trestle ops serve`
DRAIN_POLL_S = 0.2


def _bind_loopback(port: int) -> socket.socket:
    """The listening socket on 127.0.0.1, bound before the server starts so the port recorded in
    its lock file and printed on stderr is the one it serves. `--port 0` lets the OS pick a free
    one (RACES-REPORT L-18), so a caller never guesses a port another process may take."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((LOOPBACK_HOST, port))
    sock.listen(128)
    return sock


class _InFlight:
    """ASGI middleware counting the MCP POSTs being answered. A draining server exits only at a
    moment with none, so the answer to a call that was waiting on its last runs (`await_runs`,
    `run(completion="terminal")`) is sent before the process goes. A client's standalone GET
    stream (server notifications) is not counted: it never ends on its own."""

    def __init__(self, app: Any) -> None:
        self.app = app

    count = 0

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        _InFlight.count += 1
        try:
            await self.app(scope, receive, send)
        finally:
            _InFlight.count -= 1


def _http_server(mcp: Any, token: str, sock: socket.socket, kernel: Kernel) -> Any:
    """The uvicorn server for the MCP app, behind the bearer token. SIGTERM drains (D4): the
    server refuses new runs, keeps starting and finishing what it admitted, and exits 0 once it
    owns no live run and is answering no call, so a service manager's stop (or `trestle service
    stop`) waits out the runs instead of interrupting them. SIGINT is uvicorn's own graceful
    stop."""
    import fastmcp
    import uvicorn
    from starlette.middleware import Middleware

    from trestle.server.agent_token import BearerTokenMiddleware

    app = mcp.http_app(
        transport="streamable-http",
        middleware=[
            Middleware(BearerTokenMiddleware, token=token),
            Middleware(_InFlight),
            Middleware(SessionWatch, sessions=kernel.sessions),
        ],
        allowed_hosts=[*(fastmcp.settings.http_allowed_hosts or []), LOOPBACK_HOST],
    )

    class Server(uvicorn.Server):
        def handle_exit(self, sig: int, frame: Any) -> None:
            if sig == signal.SIGTERM:
                if not kernel.control.scheduler.draining:
                    kernel.control.scheduler.draining = True
                    asyncio.get_event_loop().call_soon_threadsafe(self._start_drain_watch)
                return
            # uvicorn's own handling, without re-raising the signal after the loop ends (the
            # process exits 0 on a graceful stop)
            if self.should_exit and sig == signal.SIGINT:
                self.force_exit = True
            else:
                self.should_exit = True

        def _start_drain_watch(self) -> None:
            async def watch() -> None:
                assert kernel.ownership is not None
                while kernel.ownership.owned() or _InFlight.count:
                    await asyncio.sleep(DRAIN_POLL_S)
                self.should_exit = True

            self._drain_task = asyncio.ensure_future(watch())

    config = uvicorn.Config(
        app,
        host=LOOPBACK_HOST,
        port=sock.getsockname()[1],
        timeout_graceful_shutdown=2,
        lifespan="on",
        ws="websockets-sansio",
        log_level=fastmcp.settings.log_level.lower(),
    )
    return Server(config)


def register_authoring_resources(mcp: Any, *, restricted: bool, version: str) -> None:
    """The guide resources under `trestle://guide`, served under every profile (the restricted
    one says runtime publishing is unavailable). Each is small and read on demand: the root, the
    plugin guide's index, one topic, the API's index, one name, one example."""

    @mcp.resource(
        authoring.GUIDE_URI,
        name="guide",
        description="Start here: every Trestle guide resource, one line each.",
        mime_type="text/markdown",
    )
    def guide_resource() -> str:
        return authoring.guide_root()

    @mcp.resource(
        authoring.PLUGIN_GUIDE_URI,
        name="plugin_guide",
        description="Start here to write a plugin or pack: the rules and the topics to read.",
        mime_type="text/markdown",
    )
    def plugin_guide_resource() -> str:
        return authoring.plugin_guide(restricted=restricted)

    @mcp.resource(
        authoring.PLUGIN_GUIDE_TOPIC_TEMPLATE,
        name="plugin_guide_topic",
        description="One authoring topic; the topics are listed at trestle://guide/plugins.",
        mime_type="text/markdown",
    )
    def plugin_guide_topic_resource(topic: str) -> str:
        return authoring.guide_topic(topic, restricted=restricted)

    @mcp.resource(
        authoring.PLUGIN_API_URI,
        name="plugin_api",
        description="Every public plugin and workflow name, one line each.",
        mime_type="application/json",
    )
    def plugin_api_resource() -> dict[str, Any]:
        return authoring.plugin_api(version=version, restricted=restricted)

    @mcp.resource(
        authoring.PLUGIN_API_NAME_TEMPLATE,
        name="plugin_api_name",
        description="One public name (module.name): its signature and docstring.",
        mime_type="application/json",
    )
    def plugin_api_name_resource(name: str) -> dict[str, Any]:
        return authoring.plugin_api_name(name)

    @mcp.resource(
        authoring.PLUGIN_EXAMPLES_TEMPLATE,
        name="plugin_example",
        description="A complete plugin that publishes as-is: "
        + ", ".join(authoring.example_names()),
        mime_type="text/x-python",
    )
    def plugin_example_resource(name: str) -> str:
        return authoring.plugin_example(name)


def run_server(
    *,
    port: int = DEFAULT_PORT,
    home: Path | None = None,
    cli_plugin_dirs: list[Path] | None = None,
) -> int:
    """`trestle serve`: the MCP server over streamable HTTP on 127.0.0.1:`port` (0 picks a free
    port and prints `trestle: listening 127.0.0.1:<port>` on stderr once it accepts connections).
    Every request must carry the home's agent token (`agent.token`, created when missing)."""
    from fastmcp import FastMCP

    from trestle.common.build import build_version
    from trestle.server.agent_token import ensure_token

    kernel = create_kernel(home=home, cli_plugin_dirs=cli_plugin_dirs)
    token, _ = ensure_token(kernel.home)
    sock = _bind_loopback(port)
    bound = sock.getsockname()[1]
    version = build_version()
    kernel.start_service(port=bound, version=version)
    # The tool descriptions are pinned by golden S0 (a changed value is never excused), so the
    # pointer to the authoring resources travels in the server's instructions instead.
    mcp = FastMCP("trestle", instructions=authoring.server_instructions(kernel.profile.restricted))
    attach_registry_version_mirror(mcp, kernel)

    @mcp.tool
    async def run(
        plugin: str,
        args: dict[str, Any] | None = None,
        version: str | None = None,
        wait_ms: int = 2000,
        idempotency_key: str | None = None,
        completion: str = "bounded",
        deadline_s: float | None = None,
        idempotency_ttl_s: float | None = None,
        after: dict[str, Any] | None = None,
        callback: str | None = None,
        drop_scratch: str | None = None,
    ) -> dict[str, Any]:
        """Start a plugin run and optionally wait for a status frame."""
        return _wire_result(
            await kernel.control.run_async(
                plugin=plugin,
                args=args,
                version=version,
                wait_ms=wait_ms,
                idempotency_key=idempotency_key,
                completion=completion,
                caller_session=_caller_session(),
                deadline_s=deadline_s,
                idempotency_ttl_s=idempotency_ttl_s,
                after=after,
                observe=_progress_relay(),
                callback=callback,
                drop_scratch=drop_scratch,
            )
        )

    @mcp.tool
    async def await_runs(
        run_ids: list[str],
        mode: str = "all",
        timeout_ms: int = 2000,
        keys: list[str] | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """Wait for existing runs to reach a terminal state."""
        result = await kernel.control.await_runs_async(
            run_ids,
            mode=mode,
            timeout_ms=timeout_ms,
            caller_session=_caller_session(),
            keys=keys,
            observe=_progress_relay(),
        )
        if isinstance(result, RequestOutcome):
            return result.to_dict()
        return [view.to_dict() for view in result]

    # cancel, query and fetch read the ledger and evidence files: they run on a worker thread so a
    # held call (or a slow read) never stops the loop answering the others (L.CS-4.2).
    @mcp.tool
    async def cancel(run_id: str) -> dict[str, Any]:
        """Request cancellation of a run."""
        outcome = await asyncio.to_thread(kernel.control.cancel, run_id, _caller_session())
        return outcome.to_dict()

    @mcp.tool
    async def query(
        view: QueryViewArg,
        params: dict[str, Any] | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Query a named view. When to pick each view: trestle://views."""
        result = await asyncio.to_thread(kernel.control.query, view, params, cursor)
        if isinstance(result, RequestOutcome):
            return result.to_dict()
        return result

    @mcp.tool
    async def fetch(target: str, window: FetchWindowArg) -> dict[str, Any]:
        """Fetch bytes for a handle within a window. When to pick: trestle://views."""
        result = await asyncio.to_thread(kernel.control.fetch, target, window)
        if isinstance(result, RequestOutcome):
            return result.to_dict()
        return result

    @mcp.tool
    def pin(target: str) -> dict[str, Any]:
        """Pin an artifact or run for retention."""
        return kernel.control.pin(target).to_dict()

    @mcp.tool
    def unpin(target: str) -> dict[str, Any]:
        """Remove a retention pin."""
        return kernel.control.unpin(target).to_dict()

    @mcp.tool
    def list_plugins() -> dict[str, Any]:
        """List published plugins."""
        return kernel.control.list_plugins()

    @mcp.tool
    def describe_plugin(plugin_id: str) -> dict[str, Any]:
        """Describe one plugin including input and return schema."""
        result = kernel.control.describe_plugin(plugin_id)
        if isinstance(result, RequestOutcome):
            return result.to_dict()
        return result

    def publish_plugin(
        source: str,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Publish or update a plugin from Python source at runtime."""
        return _wire_result(kernel.control.publish_plugin(source, name=name))

    # The restricted profile does not register the tool at all: it is neither listed nor callable.
    if not kernel.profile.restricted:
        mcp.tool(publish_plugin)

    # Registered last so the earlier tools keep their positions in tools/list (golden S0). It
    # deletes a directory tree, so it runs on a worker thread like the other calls on run dirs.
    @mcp.tool
    async def drop_scratch(run_id: str) -> dict[str, Any]:
        """Free a finished run's scratch (work/) now; its record, result and artifacts are kept. Optional: succeeded runs are freed automatically; failed runs after keep_failed_work_hours."""  # noqa: E501
        return _wire_result(await asyncio.to_thread(kernel.control.drop_scratch, run_id))

    @mcp.resource(
        VIEW_CATALOG_URI,
        name="view_catalog",
        description="When to pick each named query view versus fetch (not plugin schemas).",
        mime_type="application/json",
    )
    def view_catalog_resource() -> dict[str, Any]:
        return view_catalog()

    @mcp.resource(
        authoring.VIEWS_GUIDE_URI,
        name="guide_views",
        description="When to pick each named query view versus fetch (not plugin schemas).",
        mime_type="application/json",
    )
    def guide_views_resource() -> dict[str, Any]:
        return view_catalog()

    register_authoring_resources(mcp, restricted=kernel.profile.restricted, version=version)

    server = _http_server(mcp, token, sock, kernel)
    print(f"{LISTENING_PREFIX}{LOOPBACK_HOST}:{bound}", file=sys.stderr, flush=True)
    try:
        asyncio.run(server.serve(sockets=[sock]))
    finally:
        kernel.stop_service()
    return 0
