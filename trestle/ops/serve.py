"""Run operator HTTP server."""

from __future__ import annotations

from pathlib import Path

import uvicorn

from trestle.common.bind import LOOPBACK_HOST
from trestle.ops.gateway import create_app
from trestle.server.main import create_kernel


def run_ops_server(
    *,
    port: int = 18733,
    home: Path | None = None,
    cli_plugin_dirs: list[Path] | None = None,
) -> int:
    kernel = create_kernel(home=home, cli_plugin_dirs=cli_plugin_dirs)
    # a full kernel: it registers and reaps like any server (v0.3.1)
    kernel.start_service(port=port)
    app = create_app(kernel)
    try:
        uvicorn.run(app, host=LOOPBACK_HOST, port=port, log_level="warning")
    finally:
        kernel.stop_service()
    return 0
