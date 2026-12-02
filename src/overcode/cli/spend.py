"""
Spend commands: record what an agent's evals and sims spent (experiment billing).
"""

from typing import Annotated, List, Optional

import typer
from rich import print as rprint

from ._shared import spend_app


# Exit status of a record that landed with the agent's tree at or over its budget
OVER_BUDGET_EXIT = 3


def _parse(fields: dict, defaults: dict):
    """The ``Spend`` and the billing arguments of one record (validated, nothing written).

    Returns ``(spend, where)``: ``where`` has agent, code, run, label,
    token, category, resource, note, id, and ``period`` ((start, seconds) or None).
    """
    from ..external_spend import (RecordError, Spend, parse_period, parse_rate, rate_cost)

    def num(key):
        value = fields.get(key) or 0
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or (isinstance(value, float) and not value.is_integer())):
            raise ValueError(f"{key} must be a whole number of tokens, not {value!r}")
        return int(value)

    def opt(key):
        value = fields.get(key)
        return value if value not in (None, "") else defaults.get(key)

    usd = fields.get("usd")
    if usd is not None and (isinstance(usd, bool) or not isinstance(usd, (int, float))):
        raise ValueError(f"usd must be a number, not {usd!r}")
    rate, period_text = opt("rate"), opt("period")
    period = parse_period(str(period_text)) if period_text else None
    if rate is not None:
        if usd is not None:
            raise RecordError("give --usd or --rate, not both")
        if period is None:
            raise RecordError("--rate needs --period <start>/<duration> (like 2026-12-02T18:00/1h)")
        usd = rate_cost(parse_rate(str(rate)), period[1])
    spend = Spend(model=fields.get("model") or defaults.get("model"),
                  tok_in=num("in"), tok_out=num("out"), tok_cw=num("cache_write"),
                  tok_cr=num("cache_read"),
                  usd=float(usd) if usd is not None else None,
                  provider=fields.get("provider") or defaults.get("provider"))
    spend.validate()
    category = opt("category")
    if category is not None:
        category = str(category).strip().lower()
        if not category or not category.replace("-", "").replace("_", "").isalnum() \
                or len(category) > 24:
            raise RecordError(f"not a category: {category!r} (a word: llm, compute, storage, other...)")
    where = {key: opt(key) for key in ("agent", "code", "run", "label", "token",
                                        "resource", "note", "id")}
    where["category"] = category
    where["period"] = period
    return spend, where


def _item(manager, spend, where, env):
    """The ``external_spend.Item`` of one parsed record: who it bills, its run and key."""
    from ..external_spend import Item, period_key, resolve_target, resolve_token, safe_run_id
    from ..gateway import TOKEN_VAR

    sub = None
    explicit = (where.get("agent") or "").strip() or (where.get("code") or "").strip()
    token = (where.get("token") or "").strip() or (None if explicit else (env.get(TOKEN_VAR) or "").strip())
    if token and not (where.get("agent") or "").strip():
        target, sub = resolve_token(manager, token)
        if (where.get("code") or "").strip():
            target.code_name = where["code"].strip()
    else:
        target = resolve_target(manager, agent=where.get("agent"), code=where.get("code"), env=env)
    who = (target.agent_id or "") + (f".{sub}" if sub else "") or f"code:{target.code_name}"
    resource = (where.get("resource") or "").strip() or None
    period = where.get("period")
    key = (where.get("id") or "").strip() or None
    if key is None and resource and period:
        key = f"{who}|{resource}|{period_key(*period)}"
    run = where.get("run")
    if not run and resource:
        run = safe_run_id(f"{resource}@{who}")  # a rental adds up to one run per payer
    label = where.get("label") or (f"{resource}" if resource else None)
    source = {}
    for name in ("resource", "note"):
        if where.get(name):
            source[name] = where[name]
    if period:
        source["period"] = period_key(*period)
    return Item(target, spend,
                run, label, source or None, category=where.get("category"), sub=sub,
                at=period[0].timestamp() if period else None, key=key,
                note=where.get("note"))


def _tree_room(manager, agent_id):
    """What the agent's tree may still spend (None: no budget at or above it)."""
    from ..gateway import tree_remaining

    sessions = [s for s in manager.list_sessions() if getattr(s, "is_remote", False) is not True]
    if not any(s.id == agent_id for s in sessions):
        return None
    return tree_remaining(sessions).get(agent_id)


@spend_app.command("record")
def spend_record(
    model: Annotated[Optional[str], typer.Option("--model", "-m", help="Model the tokens were spent on")] = None,
    tok_in: Annotated[int, typer.Option("--in", help="Input tokens")] = 0,
    tok_out: Annotated[int, typer.Option("--out", help="Output tokens")] = 0,
    cache_write: Annotated[int, typer.Option("--cache-write", help="Cache write tokens")] = 0,
    cache_read: Annotated[int, typer.Option("--cache-read", help="Cache read tokens")] = 0,
    usd: Annotated[Optional[float], typer.Option("--usd", help="The cost, when known (overrides token pricing)")] = None,
    rate: Annotated[Optional[str], typer.Option("--rate", help="A price per time (2.40/h, 0.05/min, 40/day); needs --period")] = None,
    period: Annotated[Optional[str], typer.Option("--period", help="<start>/<duration> or <start>/<end>, ISO (2026-12-02T18:00/1h)")] = None,
    category: Annotated[Optional[str], typer.Option("--category", help="llm, compute, storage, other, or your own word (default: llm for tokens, else other)")] = None,
    resource: Annotated[Optional[str], typer.Option("--resource", help="What was paid for (gpu-a100-1); with --period it makes the record idempotent")] = None,
    note: Annotated[Optional[str], typer.Option("--note", help="A free note kept with the record")] = None,
    record_id: Annotated[Optional[str], typer.Option("--id", help="Idempotency key: a record with an id already recorded is a no-op")] = None,
    token: Annotated[Optional[str], typer.Option("--token", help="Bill whoever this gateway token belongs to (default: $OVERCODE_GATEWAY_TOKEN)")] = None,
    provider: Annotated[Optional[str], typer.Option("--provider", help="anthropic, bedrock, openai... (default: the agent's)")] = None,
    agent: Annotated[Optional[str], typer.Option("--agent", "-a", help="Agent to bill (default: the token's, else this process's agent or job owner)")] = None,
    code: Annotated[Optional[str], typer.Option("--code", help="Billing code to bill (default: the agent's)")] = None,
    run: Annotated[Optional[str], typer.Option("--run", help="Run id: records sharing one add up to one run")] = None,
    label: Annotated[Optional[str], typer.Option("--label", help="What the run is called in reports")] = None,
    stdin: Annotated[bool, typer.Option("--stdin", help="Read records as JSON lines from stdin")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print what was recorded as JSON")] = False,
):
    """Record spend made outside an agent's conversation: an eval, a sim, a rented box.

    Billed to the agent whose gateway token is given (--token, else
    $OVERCODE_GATEWAY_TOKEN; a sub-token bills its subagent), or --agent /
    --code, else the agent this runs in. Charged to its budget. A record
    always lands (the money is spent); when the agent's tree is then at or
    over its budget the command exits 3, so a cron job can tear down what it
    rented.

    The amount: --usd, or --rate with --period, or tokens priced at --model.
    Idempotent on --id, or on --resource with --period: recording the same
    key again is a no-op (a cron retry or a double tick never counts twice).

    With --stdin, each line is a JSON object with any of: model, in, out,
    cache_write, cache_read, usd, rate, period, category, resource, note,
    id, token, provider, agent, code, run, label (the flags are defaults).

    Examples:
        overcode spend record --resource gpu-a100-1 --rate 2.40/h --period 2026-12-02T18:00/1h --category compute
        overcode spend record --model gpt-4o-mini --in 120000 --out 8000 --label sweep-a
        overcode spend record --usd 3.20 --category storage --note "s3 egress"
    """
    import json
    import os
    import sys

    from ..external_spend import RecordError, default_source, record_batch
    from ..session_manager import SessionManager

    manager = SessionManager()
    defaults = {"model": model, "provider": provider, "agent": agent, "code": code,
                "run": run, "label": label, "rate": rate, "period": period,
                "category": category, "resource": resource, "note": note, "id": record_id,
                "token": token}
    if stdin:
        batch = []
        for n, line in enumerate(sys.stdin, 1):
            if not line.strip():
                continue
            try:
                fields = json.loads(line)
            except ValueError as e:
                rprint(f"[red]Error: line {n}: not JSON ({e})[/red]")
                raise typer.Exit(code=1)
            if not isinstance(fields, dict):
                rprint(f"[red]Error: line {n}: not a JSON object[/red]")
                raise typer.Exit(code=1)
            batch.append(fields)
    else:
        batch = [{"in": tok_in, "out": tok_out, "cache_write": cache_write,
                  "cache_read": cache_read, "usd": usd}]
    try:
        # Every line is checked before any is recorded: a caller that retries
        # a refused batch must not count its first lines twice
        items = []
        for fields in batch:
            spend, where = _parse(fields, defaults)
            item = _item(manager, spend, where, os.environ)
            item.source = {**default_source(), **(item.source or {})}
            items.append(item)
        results = record_batch(manager, items)
    except (RecordError, ValueError) as e:
        if as_json:
            print(json.dumps({"error": str(e), "recorded": []}, default=str))
        else:
            rprint(f"[red]Error: {e}[/red]")
        raise typer.Exit(code=1)
    over = []
    for r in results:
        if r.get("agent"):
            room = _tree_room(manager, r["agent"])
            r["tree_left"] = room
            if room is not None and room <= 0:
                over.append(r)
            elif r.get("over_budget"):
                over.append(r)
    if as_json:
        print(json.dumps(results[-1] if len(results) == 1 else results, default=str))
    else:
        for r in results:
            who = f"'{r['agent_name']}'" if r.get("agent_name") else "no agent"
            if r.get("duplicate"):
                rprint(f"[yellow]= already recorded[/yellow] (key {r['key']}, "
                       f"${float(r.get('recorded_cost') or 0):.4f} at {r.get('recorded_at')}): "
                       f"nothing added")
                continue
            note_ = " [yellow](model not in the price table: fallback rates)[/yellow]" \
                if r["priced"] == "fallback" else ""
            rprint(f"[green]✓[/green] ${r['cost']:.4f} {r.get('category') or ''} to run {r['run']} "
                   f"(${r['run_cost']:.4f} so far), {who}, code [bold]{r['code_name']}[/bold]{note_}")
    if over:
        r = over[-1]
        if not as_json:
            rprint(f"[red]'{r['agent_name']}' is at or over its budget "
                   f"(its tree has ${max(0.0, r.get('tree_left') or 0.0):.2f} left; external spend included). "
                   f"Recorded anyway: stop what is spending.[/red]")
        raise typer.Exit(code=OVER_BUDGET_EXIT)


@spend_app.command("helper-path")
def spend_helper_path():
    """Print the path of the stdlib-only Python helper (copy it into an eval's tree).

    The helper (`SpendMeter`) batches usage and records it with `overcode
    spend record --stdin`; it needs no overcode import, only `overcode` on
    PATH. Inside overcode's own environment: from overcode.spend_client
    import SpendMeter.
    """
    from .. import spend_client

    print(spend_client.__file__)


@spend_app.command("sync")
def spend_sync(
    as_json: Annotated[bool, typer.Option("--json", help="Print the counts as JSON")] = False,
):
    """Sync with the spend gateway now (the daemon does it every sync_seconds).

    Pushes every live agent's token and spending limit, then records the
    usage the gateway metered since the last sync. Needs billing.gateway.url
    in config.yaml and the gateway's key in its admin_key_env variable.
    """
    import json

    from ..config import get_gateway_config
    from ..gateway import GatewayClient, GatewayError, sync
    from ..session_manager import SessionManager

    cfg = get_gateway_config()
    if not cfg or not cfg.get("url"):
        rprint("[red]Error: no spend gateway configured (billing.gateway.url)[/red]")
        raise typer.Exit(code=1)
    try:
        counts = sync(SessionManager(), GatewayClient.from_config(cfg))
    except GatewayError as e:
        rprint(f"[red]Error: {e}[/red]")
        raise typer.Exit(code=1)
    if counts is None:
        rprint("[dim]Another sync is running[/dim]")
        return
    if as_json:
        print(json.dumps(counts))
        return
    rprint(f"[green]✓[/green] {counts['agents']} agents' limits pushed; "
           f"{counts['events']} usage events recorded (${counts['recorded_usd']:.4f})")


@spend_app.command("env")
def spend_env(
    agent: Annotated[Optional[str], typer.Argument(help="Agent (default: this process's agent)")] = None,
):
    """Print the spend gateway's variables for an agent, as shell exports.

    For a process started outside the agent's own tree that should still
    bill to it: eval "$(overcode spend env my-agent)".
    """
    import shlex

    from ..external_spend import RecordError, resolve_target
    from ..gateway import configured_worker_env
    from ..session_manager import SessionManager

    manager = SessionManager()
    try:
        target = resolve_target(manager, agent=agent)
    except RecordError as e:
        rprint(f"[red]Error: {e}[/red]")
        raise typer.Exit(code=1)
    if not target.agent_id:
        rprint("[red]Error: give an agent[/red]")
        raise typer.Exit(code=1)
    env = configured_worker_env(manager.ledger.dir, target.agent_id)
    if not env:
        rprint("[red]Error: no spend gateway variables configured (billing.gateway.env)[/red]")
        raise typer.Exit(code=1)
    for key, value in env.items():
        print(f"export {key}={shlex.quote(value)}")


@spend_app.command("token")
def spend_token(
    sub: Annotated[Optional[str], typer.Option("--sub", help="Issue a sub-token for this subagent (a short label)")] = None,
    agent: Annotated[Optional[str], typer.Option("--agent", "-a", help="Agent (default: this process's agent)")] = None,
):
    """Print a gateway token: the agent's own, or a sub-token for one subagent.

    Put a sub-token in the subagent's prompt; it uses it for its eval runs
    (OPENAI_API_KEY=<token>), and their spend shows on its row. A sub-token
    draws on the agent's own budget. The same label gives the same token.
    """
    from ..external_spend import RecordError, resolve_target
    from ..gateway import issue_sub, token_for
    from ..session_manager import SessionManager

    manager = SessionManager()
    try:
        target = resolve_target(manager, agent=agent)
    except RecordError as e:
        rprint(f"[red]Error: {e}[/red]")
        raise typer.Exit(code=1)
    if not target.agent_id or not target.live:
        rprint("[red]Error: give a live agent[/red]")
        raise typer.Exit(code=1)
    if sub is None:
        print(token_for(manager.ledger.dir, target.agent_id))
        return
    print(issue_sub(manager.ledger.dir, target.agent_id, sub))
    _push_now(manager)


def _push_now(manager) -> None:
    """Push allowances at once so a new sub-token works before the next sync (best effort)."""
    from ..config import get_gateway_config
    from ..gateway import GatewayClient, GatewayError, push_allowances

    cfg = get_gateway_config()
    if not cfg or not cfg.get("url"):
        return
    try:
        push_allowances(manager, GatewayClient.from_config(cfg))
    except GatewayError as e:
        import sys
        print(f"The gateway was not told yet ({e}): the token works after its next sync",
              file=sys.stderr)


@spend_app.command("run", context_settings={"ignore_unknown_options": True,
                                            "allow_interspersed_args": False})
def spend_run(
    command: Annotated[List[str], typer.Argument(help="The command to run, after --")],
    token: Annotated[Optional[str], typer.Option("--token", help="Bill this gateway token (default: $OVERCODE_GATEWAY_TOKEN, else the agent's)")] = None,
    sub: Annotated[Optional[str], typer.Option("--sub", help="Bill a sub-token for this subagent label (issued now)")] = None,
    agent: Annotated[Optional[str], typer.Option("--agent", "-a", help="Bill this agent (default: this process's agent)")] = None,
):
    """Run a command with the spend gateway's variables set: its LLM calls are metered.

    \b
        overcode spend run -- python eval.py
        overcode spend run --sub sweep -- python sweep.py
        overcode spend run --agent exp1 -- python eval.py      # from cron, nohup, a container

    Sets OPENAI_BASE_URL and OPENAI_API_KEY (the token) and
    OVERCODE_GATEWAY_TOKEN, then replaces itself with the command. Works
    where nothing inherited an agent's env (cron, nohup, ssh, containers).
    """
    import os

    from ..config import get_gateway_config
    from ..external_spend import RecordError, resolve_target, resolve_token
    from ..gateway import TOKEN_VAR, issue_sub, parse_token, token_env, token_for
    from ..session_manager import SessionManager

    if not command:
        rprint("[red]Error: give the command after --, like: overcode spend run -- python eval.py[/red]")
        raise typer.Exit(code=2)
    cfg = get_gateway_config()
    if not cfg:
        rprint("[red]Error: no spend gateway configured: overcode gateway setup[/red]")
        raise typer.Exit(code=1)
    manager = SessionManager()
    ledger = manager.ledger.dir
    try:
        if token:
            target, _ = resolve_token(manager, token)
            agent_id = target.agent_id
        else:
            agent_id = None
            env_token = (os.environ.get(TOKEN_VAR) or "").strip()
            if not agent and env_token:
                parsed = parse_token(ledger, env_token)
                if parsed is None:
                    raise RecordError(f"${TOKEN_VAR} does not verify (not one of this overcode's)")
                agent_id = parsed[0]
                token = env_token
            if agent_id is None:
                target = resolve_target(manager, agent=agent)
                if not target.agent_id:
                    raise RecordError("give --agent or --token")
                agent_id = target.agent_id
                token = token_for(ledger, agent_id)
            if sub:
                token = issue_sub(ledger, agent_id, sub)
                _push_now(manager)
    except (RecordError, ValueError) as e:
        rprint(f"[red]Error: {e}[/red]")
        raise typer.Exit(code=1)
    env = dict(os.environ)
    env.update(token_env(cfg, token, agent_id))
    try:
        os.execvpe(command[0], command, env)
    except OSError as e:
        rprint(f"[red]Error: cannot run {command[0]}: {e.strerror or e}[/red]")
        raise typer.Exit(code=127)
