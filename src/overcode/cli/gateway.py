"""``overcode gateway``: set up, check and run the local spend gateway.

``setup`` writes ``billing.gateway`` and the secrets and starts the gateway;
the monitor daemon keeps it running (``gateway_supervisor``). ``status``
says how it is. ``serve`` runs it in the foreground by hand.
"""

import json
import os
import sys
import time
from typing import Annotated, List, Optional

import typer
from rich import print as rprint

from ._shared import gateway_app


@gateway_app.command("serve")
def gateway_serve(
    port: Annotated[Optional[int], typer.Option("--port", "-p", help="Port (default: billing.gateway.port, 8787)")] = None,
    host: Annotated[Optional[str], typer.Option("--host", help="Address to bind (default: billing.gateway.bind, 127.0.0.1)")] = None,
    upstream: Annotated[Optional[str], typer.Option("--upstream", help="Upstream URL (default: billing.gateway.upstream.url, https://api.openai.com)")] = None,
    upstream_key_env: Annotated[Optional[str], typer.Option("--upstream-key-env", help="Env var holding the upstream key (default: the configured key_file / secrets store)")] = None,
    admin_key_env: Annotated[Optional[str], typer.Option("--admin-key-env", help="Env var holding the admin key (default: ~/.overcode/secrets/gateway-admin)")] = None,
    state_dir: Annotated[Optional[str], typer.Option("--state-dir", help="Where the usage log lives (default ~/.overcode/gateway)")] = None,
    timeout: Annotated[Optional[float], typer.Option("--timeout", help="Upstream timeout, seconds")] = None,
):
    """Run the spend gateway in the foreground (by hand; the daemon normally runs it).

    Reads billing.gateway (upstream, auth, CA bundle, port) and the secrets
    in ~/.overcode/secrets; the options override them. Evals call it with
    their agent's gateway token as the API key; it calls the upstream with
    the upstream's own auth, meters the usage, and refuses agents past their
    budget (429).
    """
    from ..gateway_server import serve_from_config

    code = serve_from_config(port=port, host=host, upstream_url=upstream,
                             upstream_key_env=upstream_key_env, admin_key_env=admin_key_env,
                             state_dir=state_dir, timeout=timeout)
    if code:
        raise typer.Exit(code=code)


# ── setup ───────────────────────────────────────────────────────────────


def _port_free(host: str, port: int) -> bool:
    import socket

    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host if host not in ("*",) else "0.0.0.0", port))
        except OSError:
            return False
    return True


def _free_port(host: str) -> int:
    import socket

    with socket.socket() as s:
        s.bind((host if host not in ("0.0.0.0", "*") else "127.0.0.1", 0))
        return s.getsockname()[1]


def _ask(prompt: str, default: str) -> str:
    answer = input(f"{prompt} [{default}]: ").strip()
    return answer or default


def _http_json(url: str, key: Optional[str], timeout: float = 30.0):
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    # The gateway is local (or the configured remote one): no proxy for it
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return {"_status": e.code, **json.loads(e.read())}
        except ValueError:
            return {"_status": e.code}
    except Exception as e:
        return {"_error": f"{type(e).__name__}: {getattr(e, 'reason', e)}"}


def _daemon_running() -> Optional[int]:
    """The pid of a monitor daemon supervising the gateway, if one says so and is alive."""
    from ..gateway_server import default_state_dir
    from ..gateway_supervisor import _alive, read_info

    info = read_info(default_state_dir()) or {}
    pid = info.get("daemon_pid")
    return pid if _alive(pid) else None


def restart_gateway(wait_s: float = 15.0) -> Optional[str]:
    """Stop the supervised gateway (if one runs) and start it with the current config.

    A gateway someone runs by hand is left alone (returns a note). The new
    one is marked supervised: a running daemon adopts it, and one started
    later restarts it if it dies. Returns None, or a note for the person.
    """
    from ..gateway_server import default_state_dir, read_serve_info, serve_lock_held
    from ..gateway_supervisor import spawn_gateway, stop_pid

    state_dir = default_state_dir()
    if serve_lock_held(state_dir):
        info = read_serve_info(state_dir) or {}
        if not info.get("supervised"):
            return (f"a gateway you started by hand is running (pid {info.get('pid', '?')}): "
                    "stop it and run setup again (or restart it) for these settings to apply")
        if info.get("pid"):
            stop_pid(int(info["pid"]))
    end = time.time() + wait_s
    while serve_lock_held(state_dir) and time.time() < end:
        time.sleep(0.1)
    spawn_gateway(state_dir, None)
    return None


@gateway_app.command("setup")
def gateway_setup(
    upstream_url: Annotated[Optional[str], typer.Option("--upstream-url", help="The next hop (default https://api.openai.com; a corp AI gateway's URL)")] = None,
    auth: Annotated[Optional[str], typer.Option("--auth", help="How to authenticate upstream: none | bearer | header")] = None,
    header_name: Annotated[Optional[str], typer.Option("--header-name", help="The key's header for --auth header (default X-Api-Key)")] = None,
    key_file: Annotated[Optional[str], typer.Option("--key-file", help="A file holding the upstream key (a mounted secret); read on each start, never copied")] = None,
    key_from_env: Annotated[Optional[str], typer.Option("--key-from-env", help="Import the upstream key once from this env var into ~/.overcode/secrets")] = None,
    ca_bundle: Annotated[Optional[str], typer.Option("--ca-bundle", help="A PEM CA bundle to trust upstream (a corp CA), on top of the system's")] = None,
    header: Annotated[Optional[List[str]], typer.Option("--header", help="A static header for the upstream, NAME=VALUE (repeatable)")] = None,
    advertise_url: Annotated[Optional[str], typer.Option("--advertise-url", help="The URL agents are given (agents in containers: http://host.docker.internal:PORT)")] = None,
    bind: Annotated[Optional[str], typer.Option("--bind", help="Address to listen on (default 127.0.0.1; 0.0.0.0 for containers)")] = None,
    port: Annotated[Optional[int], typer.Option("--port", help="Port (default 8787, or a free one if that is taken)")] = None,
    no_start: Annotated[bool, typer.Option("--no-start", help="Write the config and secrets only")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print the result as JSON")] = False,
):
    """Set up the local spend gateway: config, secrets, start, health check.

    Non-interactive with flags (a devcontainer, a script); with no flags on
    a terminal it asks three short questions. Writes billing.gateway in
    config.yaml (other settings untouched), generates the admin secret in
    ~/.overcode/secrets, starts the gateway (the monitor daemon keeps it
    running) and checks it can reach the upstream. Run it again to change
    anything.

    \b
    Home (OpenAI with your key):
        overcode gateway setup --key-from-env OPENAI_API_KEY
    Corp AI gateway that adds its own credentials:
        overcode gateway setup --upstream-url https://aigw.corp.example --auth none \\
            --ca-bundle /etc/ssl/corp-ca.pem
    Devcontainer with a mounted key:
        overcode gateway setup --key-file /run/secrets/openai
    """
    from .. import secrets_store
    from ..config import (GATEWAY_DEFAULT_PORT, UPSTREAM_AUTHS, UPSTREAM_DEFAULT_URL,
                          _clear_config_cache, get_gateway_config, load_config, save_config)

    def fail(message: str) -> None:
        if as_json:
            print(json.dumps({"ok": False, "error": message}))
        else:
            rprint(f"[red]Error: {message}[/red]")
        raise typer.Exit(code=1)

    given = any(v is not None for v in (upstream_url, auth, header_name, key_file, key_from_env,
                                         ca_bundle, header, advertise_url, bind, port))
    if not given and sys.stdin.isatty() and sys.stdout.isatty() and not as_json:
        rprint("[bold]overcode spend gateway setup[/bold] (Enter keeps the default)")
        upstream_url = _ask("Upstream URL (OpenAI, or your corp AI gateway)", UPSTREAM_DEFAULT_URL)
        is_openai = upstream_url.rstrip("/") in (UPSTREAM_DEFAULT_URL, UPSTREAM_DEFAULT_URL + "/v1")
        auth = _ask("Upstream auth: none (it adds its own credentials) | bearer | header",
                    "bearer" if is_openai else "none")
        if auth != "none":
            source = _ask("The key: a file path, or the name of an env var to import it from",
                          "OPENAI_API_KEY")
            if os.path.sep in source or source.startswith((".", "~")):
                key_file = source
            else:
                key_from_env = source
        bundle = _ask("A CA bundle to trust upstream (Enter for none)", "")
        ca_bundle = bundle or None

    if auth is not None and auth not in UPSTREAM_AUTHS:
        fail(f"--auth must be one of {', '.join(UPSTREAM_AUTHS)}")
    if key_file and key_from_env:
        fail("give --key-file or --key-from-env, not both")
    extra = {}
    for item in header or []:
        name, eq, value = item.partition("=")
        if not eq or not name.strip():
            fail(f"--header {item!r}: use NAME=VALUE")
        extra[name.strip()] = value
    if key_file:
        key_file = os.path.abspath(os.path.expanduser(key_file))
        try:
            secrets_store.read_file(key_file)
        except secrets_store.SecretError as e:
            fail(str(e))
    imported = None
    if key_from_env:
        imported = (os.environ.get(key_from_env) or "").strip()
        if not imported:
            fail(f"${key_from_env} is not set (or empty)")
    if ca_bundle:
        ca_bundle = os.path.abspath(os.path.expanduser(ca_bundle))
        import ssl
        try:
            ssl.create_default_context().load_verify_locations(cafile=ca_bundle)
        except (OSError, ssl.SSLError) as e:
            fail(f"cannot load CA bundle {ca_bundle}: {e}")
    if advertise_url and not advertise_url.lower().startswith(("http://", "https://")):
        fail("--advertise-url must be an http(s) URL")

    # The config: billing.gateway only; every other key is kept as it was
    config = load_config()
    billing = config.get("billing")
    billing = dict(billing) if isinstance(billing, dict) else {}
    old = billing.get("gateway")
    gw = dict(old) if isinstance(old, dict) else {}
    notes = []
    for legacy in ("url", "admin_key_env"):
        if legacy in gw:
            notes.append(f"removed billing.gateway.{legacy} (the local gateway's URL and admin "
                         "secret are now set up for you)")
            gw.pop(legacy)
    gw["mode"] = "local"
    up = gw.get("upstream")
    up = dict(up) if isinstance(up, dict) else ({"url": up} if isinstance(up, str) else {})
    if upstream_url:
        up["url"] = upstream_url.rstrip("/")
    if auth:
        up["auth"] = auth
    if header_name:
        up["header_name"] = header_name
    if key_file:
        up["key_file"] = key_file
    if imported:
        up.pop("key_file", None)  # the stored key: a stale file must not win over it
    if ca_bundle:
        up["ca_bundle"] = ca_bundle
    if extra:
        up["headers"] = {**(up.get("headers") or {}), **extra}
    if up.get("url") == UPSTREAM_DEFAULT_URL:
        up.pop("url")
    if up.get("auth") == "bearer":
        up.pop("auth")
    if up:
        gw["upstream"] = up
    else:
        gw.pop("upstream", None)
    if bind:
        gw["bind"] = bind
    if advertise_url:
        gw["advertise_url"] = advertise_url.rstrip("/")
    from ..gateway_server import default_state_dir, read_serve_info, serve_lock_held
    ours = serve_lock_held(default_state_dir())
    running_port = (read_serve_info(default_state_dir()) or {}).get("port") if ours else None
    if port:
        gw["port"] = port
    elif "port" not in gw:
        host = gw.get("bind") or "127.0.0.1"
        if running_port != GATEWAY_DEFAULT_PORT and not _port_free(host, GATEWAY_DEFAULT_PORT):
            gw["port"] = _free_port(host)
            notes.append(f"port {GATEWAY_DEFAULT_PORT} is taken: using {gw['port']}")

    # Will the upstream have a key?
    effective_auth = up.get("auth", "bearer")
    if effective_auth != "none" and not (key_file or imported or up.get("key_file")):
        stored = secrets_store.read(secrets_store.GATEWAY_UPSTREAM)
        env_name = up.get("key_env") or "OPENAI_API_KEY"
        if not stored and not (os.environ.get(env_name) or "").strip():
            fail(f"upstream auth '{effective_auth}' needs a key: --key-file <path> or "
                 f"--key-from-env <VAR> (or --auth none for a gateway that adds its own)")
        if not stored:
            notes.append(f"the upstream key comes from ${env_name} in the gateway's "
                         "environment; --key-from-env imports it so nothing depends on that")

    # Secrets, then the config
    try:
        secrets_store.ensure(secrets_store.GATEWAY_ADMIN)
        if imported:
            secrets_store.write(secrets_store.GATEWAY_UPSTREAM, imported)
    except (OSError, secrets_store.SecretError) as e:
        fail(f"cannot write the secrets store: {e}")
    billing["gateway"] = "local" if gw == {"mode": "local"} else gw
    config["billing"] = billing
    save_config(config)
    _clear_config_cache()
    cfg = get_gateway_config()
    for warning in (cfg or {}).get("warnings") or []:
        notes.append(f"config: {warning}")

    result = {"ok": True, "url": cfg["url"], "advertise_url": cfg["advertise_url"],
              "upstream": cfg["upstream"]["url"], "auth": cfg["upstream"]["auth"],
              "started": False, "notes": notes}
    if not no_start:
        note = restart_gateway()
        if note:
            notes.append(note)
        from ..gateway import admin_key
        from ..gateway_server import wait_ready
        up_ok = wait_ready(cfg["url"], 20)
        result["started"] = up_ok
        if up_ok:
            key = admin_key(cfg)
            health = _http_json(cfg["url"] + "/health", key)
            check = _http_json(cfg["url"] + "/overcode/check", key)
            result["health"] = {k: health.get(k) for k in ("ok", "agents", "events", "pid")}
            result["upstream_check"] = check
        else:
            from ..gateway_supervisor import log_tail
            result["ok"] = False
            result["error"] = f"the gateway did not come up: {log_tail(default_state_dir(), 5)}"
        result["daemon_pid"] = _daemon_running()
    if as_json:
        print(json.dumps(result))
        if not result["ok"]:
            raise typer.Exit(code=1)
        return
    rprint(f"[green]✓[/green] billing.gateway written ({_config_where()})")
    rprint(f"  gateway   {cfg['url']}" + (f"  (agents use {cfg['advertise_url']})"
                                         if cfg["advertise_url"] != cfg["url"] else ""))
    rprint(f"  upstream  {cfg['upstream']['url']}  auth {cfg['upstream']['auth']}"
           + (f"  CA {cfg['upstream']['ca_bundle']}" if cfg["upstream"].get("ca_bundle") else ""))
    for note in notes:
        rprint(f"  [yellow]note[/yellow] {note}")
    if no_start:
        rprint("  not started (--no-start): the monitor daemon starts it on its next tick")
        return
    if not result["started"]:
        rprint(f"[red]✗ {result.get('error')}[/red]")
        raise typer.Exit(code=1)
    check = result.get("upstream_check") or {}
    rprint(f"[green]✓[/green] gateway up (pid {result['health'].get('pid')}, "
           f"{result['health'].get('agents')} agents)")
    if check.get("ok"):
        rprint(f"[green]✓[/green] upstream reachable (GET /v1/models: HTTP {check.get('status')})")
    else:
        rprint(f"[yellow]⚠[/yellow] upstream check failed: {check.get('message') or check}")
    if result.get("daemon_pid"):
        rprint(f"  the monitor daemon (pid {result['daemon_pid']}) keeps it running")
    else:
        rprint("  no monitor daemon yet: once overcode runs, it keeps the gateway running "
               "and syncs usage")
    rprint("  agents launched from now get OPENAI_BASE_URL / OPENAI_API_KEY for the gateway; "
           "anything else: overcode spend run -- <cmd>")


def _config_where() -> str:
    from ..config import config_path
    return str(config_path())


# ── status ──────────────────────────────────────────────────────────────


def gateway_status_data() -> dict:
    """Everything ``gateway status`` shows (no secrets)."""
    from ..config import get_gateway_config
    from ..gateway import admin_key
    from ..gateway_server import (config_fingerprint, default_state_dir, read_serve_info,
                                  resolve_upstream_key, serve_lock_held)
    from ..gateway_supervisor import read_info

    cfg = get_gateway_config()
    if not cfg:
        return {"configured": False, "up": False}
    data = {"configured": True, "mode": cfg["mode"], "url": cfg["url"],
            "advertise_url": cfg["advertise_url"], "warnings": cfg.get("warnings") or []}
    if cfg["mode"] == "local":
        state_dir = default_state_dir()
        serving = serve_lock_held(state_dir)
        info = read_serve_info(state_dir) if serving else None
        data.update({"port": cfg["port"], "bind": cfg["bind"], "serving": serving,
                     "pid": (info or {}).get("pid"),
                     "supervised": (info or {}).get("supervised"),
                     "stale_config": bool(info) and info.get("fingerprint") != config_fingerprint(cfg),
                     "supervisor": read_info(state_dir)})
        ucfg = cfg["upstream"]
        try:
            _, source = (resolve_upstream_key(ucfg) if ucfg["auth"] != "none" else (None, "-"))
        except Exception as e:
            source = f"error: {e}"
        data["upstream"] = {k: ucfg.get(k) for k in ("url", "auth", "header_name", "ca_bundle")}
        data["upstream"]["headers"] = sorted(ucfg.get("headers") or {})
        data["upstream"]["key_source"] = source
    health = _http_json(cfg["url"] + "/health", admin_key(cfg), timeout=5)
    data["up"] = bool(health.get("ok"))
    data["health"] = health
    return data


def _key_note(source: Optional[str]) -> str:
    if source in (None, "-"):
        return ""
    if source == "none":
        return "  [red]no key[/red] (overcode gateway setup --key-file … / --key-from-env …)"
    return f"  key from {source}"


@gateway_app.command("status")
def gateway_status(
    as_json: Annotated[bool, typer.Option("--json", help="Print as JSON")] = False,
):
    """Is the spend gateway up: port, upstream, formats, agents, last sync, last error.

    Exits 1 when it is down or not configured.
    """
    data = gateway_status_data()
    if as_json:
        print(json.dumps(data, default=str))
        if not data["up"]:
            raise typer.Exit(code=1)
        return
    if not data["configured"]:
        rprint("[dim]No spend gateway configured. Set one up: overcode gateway setup[/dim]")
        raise typer.Exit(code=1)
    health = data["health"]
    mark = "[green]up[/green]" if data["up"] else "[red]down[/red]"
    rprint(f"spend gateway: {mark}  {data['url']}  ({data['mode']})")
    if data["advertise_url"] != data["url"]:
        rprint(f"  agents use   {data['advertise_url']}")
    up = health.get("upstream") or data.get("upstream") or {}
    if up:
        rprint(f"  upstream     {up.get('url')}  auth {up.get('auth')}"
               + (f" ({up.get('header_name')})" if up.get("header_name") else "")
               + (f"  CA {up.get('ca_bundle')}" if up.get("ca_bundle") else "")
               + _key_note(data.get("upstream", {}).get("key_source")))
    rprint(f"  formats      {', '.join(health.get('formats') or ['openai'])}")
    if data["up"]:
        rprint(f"  pid          {health.get('pid', '?')}"
               + ("  (supervised)" if data.get("supervised") else ""))
        rprint(f"  agents       {health.get('agents')}   usage events {health.get('events')}")
        rprint(f"  last sync    {health.get('allowances_at') or 'never'}")
        err = health.get("last_error")
        rprint("  last error   " + (f"{err['t']} {err['message']}" if err else "none"))
    elif health.get("_error"):
        rprint(f"  [red]{health['_error']}[/red]")
    sup = data.get("supervisor") or {}
    if sup.get("last_exit"):
        last = sup["last_exit"]
        rprint(f"  last exit    {last.get('t')} code {last.get('code')}"
               + (f": {last['log']}" if last.get("log") else ""))
    if sup:
        rprint(f"  restarts     {sup.get('restarts', 0)}  (daemon pid {sup.get('daemon_pid')})")
    if data.get("stale_config"):
        rprint("  [yellow]running with older settings: the daemon restarts it on its next tick "
               "(or run overcode gateway setup)[/yellow]")
    for warning in data.get("warnings") or []:
        rprint(f"  [yellow]⚠[/yellow] {warning}")
    if not data["up"]:
        raise typer.Exit(code=1)
