"""``overcode gateway serve``: the local spend gateway (``gateway_server``)."""

from typing import Annotated, Optional

import typer
from rich import print as rprint

from ._shared import gateway_app


@gateway_app.command("serve")
def gateway_serve(
    port: Annotated[int, typer.Option("--port", "-p", help="Port to listen on")] = 8787,
    host: Annotated[str, typer.Option("--host", help="Address to bind (keep 127.0.0.1 unless you mean it)")] = "127.0.0.1",
    upstream: Annotated[Optional[str], typer.Option("--upstream", help="Where /v1/* goes (default https://api.openai.com/v1)")] = None,
    upstream_key_env: Annotated[str, typer.Option("--upstream-key-env", help="Env var holding the upstream API key")] = "OPENAI_API_KEY",
    admin_key_env: Annotated[Optional[str], typer.Option("--admin-key-env", help="Env var holding the admin key (default: billing.gateway.admin_key_env)")] = None,
    state_dir: Annotated[Optional[str], typer.Option("--state-dir", help="Where the usage log lives (default ~/.overcode/gateway)")] = None,
    timeout: Annotated[float, typer.Option("--timeout", help="Upstream timeout, seconds")] = 600.0,
):
    """Run the spend gateway in the foreground (a tmux window, or an `overcode bash` job).

    An OpenAI-compatible proxy: evals call it with their agent's gateway
    token as the API key; it calls OpenAI with the real key, meters the
    usage, and refuses agents past their budget (429). overcode's daemon
    pushes allowances and reads usage through billing.gateway.url.

    Example (docs/experiment-billing.md):
        export OVERCODE_GATEWAY_KEY=$(openssl rand -hex 24)   # also in the daemon's env
        overcode gateway serve --port 8787
    """
    import logging
    import os
    from pathlib import Path

    from ..config import GATEWAY_ADMIN_KEY_ENV, get_gateway_config
    from ..gateway_server import DEFAULT_UPSTREAM, GatewayState, default_state_dir, make_server

    cfg = get_gateway_config() or {}
    key_env = admin_key_env or cfg.get("admin_key_env") or GATEWAY_ADMIN_KEY_ENV
    admin_key = os.environ.get(key_env) or ""
    upstream_key = os.environ.get(upstream_key_env) or ""
    if not admin_key:
        rprint(f"[red]Error: set the admin key in ${key_env} (the daemon needs the same value)[/red]")
        raise typer.Exit(code=1)
    if not upstream_key:
        rprint(f"[red]Error: no upstream key in ${upstream_key_env}[/red]")
        raise typer.Exit(code=1)
    state = GatewayState(Path(state_dir) if state_dir else default_state_dir())
    try:
        server = make_server(state, host=host, port=port, upstream=upstream or DEFAULT_UPSTREAM,
                             upstream_key=upstream_key, admin_key=admin_key, timeout=timeout)
    except OSError as e:
        rprint(f"[red]Error: cannot listen on {host}:{port}: {e}[/red]")
        raise typer.Exit(code=1)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    rprint(f"[green]overcode gateway[/green] on http://{host}:{port}  "
           f"(proxy /v1 → {upstream or DEFAULT_UPSTREAM}; usage log {state.usage_path}; "
           f"{len(state.agents)} agents, {len(state.offsets)} events)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
