"""Spend outside an agent's conversation: the evals and sims it runs.

``docs/design/experiment-billing.md``. A script an agent runs (an eval
calling an LLM API, a sim, a batch job) spends tokens overcode never reads.
``record`` puts that spend in the ledger, under the billing code of the
agent it is attributed to, and charges it to that agent's budget.

**Attribution.** The agent: ``agent`` (an id or name), else
``OVERCODE_BILL_TO`` (an ``overcode bash`` job an agent started exports
it), else ``OVERCODE_JOB_OWNER_ID``, else ``OVERCODE_SESSION_ID`` (every
process an agent runs inherits it). Or no agent and an explicit ``code``.
The code is the agent's *now*: a rebill moves later spend forward.

**Runs.** Spend is recorded to a *run* (an eval invocation; a fresh id
unless one is given). A run is a ledger pseudo-agent: ``sid`` ``ext:<run>``,
``parent`` the agent, rows with ``external: true``. Each record adds its
delta to the run's cumulative spend, kept in ``ledger/external.json``, and
appends the run's new cumulative row as ``final``: the newest closing row of
a segment replaces the last (``ledger._fold``), so a run is counted once and
a crashed eval up to its last record. The run state is saved *before* the
row is appended: a crash between the two is made good by the run's next
record. A rebill of its agent between records starts a new segment on the
new code, based at the cumulative so far.

**Pricing.** ``usd`` given: that cost (``priced: reported``). Else tokens at
``model``'s price (``settings.get_model_pricing``; the agent's provider by
default, Bedrock premiums and discounts applied), ``priced: estimate``, or
``fallback`` for a model the price table does not know.

**The agent.** Its ``stats.external_cost_usd`` / ``external_tokens`` grow in
the same write (sessions lock, then the ledger lock: the usual order), and
the answer says whether it is now over its budget
(``budget_gate.charged_cost``).
"""

from __future__ import annotations

import json
import re
import os
import socket
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, List, Mapping, Optional, Tuple

from . import ledger as ledger_mod
from .agent_identity import BILL_TO_VAR, JOB_OWNER_VAR
from .clock import stamp

STATE_NAME = "external.json"
RUN_PREFIX = "ext:"
# A run's state is forgotten this long after its last record (the totals
# forget its closed share then too, so a later record starts afresh)
FORGET_DAYS = ledger_mod.CLOSED_KEEP_DAYS
_USAGE_KEYS = ("in", "out", "cw", "cr")

# What external spend was on (``--category``); gateway usage is llm
CATEGORY_LLM = "llm"
CATEGORIES = (CATEGORY_LLM, "compute", "storage", "other")
# Idempotency keys recorded (``Item.key``): one JSON line each, kept as long
# as the ledger (a cron job's retry a year later is still a no-op)
KEYS_NAME = "spend_keys.jsonl"
# The direct gateway spend's times an agent keeps, for the "probably
# <subagent>" hint: (minute, usd) buckets, newest last
DIRECT_TIMES_KEEP = 120


class RecordError(ValueError):
    """A record that cannot be made: nobody to bill, no price, bad numbers."""


@dataclass
class Spend:
    """One recorded amount: tokens (priced at ``model``) or a known cost."""
    model: Optional[str] = None
    tok_in: int = 0
    tok_out: int = 0
    tok_cw: int = 0
    tok_cr: int = 0
    usd: Optional[float] = None
    provider: Optional[str] = None

    def usage(self) -> Dict[str, int]:
        return {"in": int(self.tok_in), "out": int(self.tok_out),
                "cw": int(self.tok_cw), "cr": int(self.tok_cr)}

    def validate(self) -> None:
        for name in ("tok_in", "tok_out", "tok_cw", "tok_cr"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise RecordError(f"{name} must be a whole number >= 0, not {value!r}")
        if self.usd is not None and (not isinstance(self.usd, (int, float)) or self.usd < 0):
            raise RecordError(f"usd must be a number >= 0, not {self.usd!r}")
        if self.usd is None and not self.model:
            raise RecordError("give the model the tokens were spent on (--model), or the cost (--usd)")


@dataclass
class Target:
    """Who a record is billed to: an agent (live or archived) and/or a code."""
    agent_id: Optional[str] = None
    agent_name: Optional[str] = None
    live: bool = False
    record: dict = field(default_factory=dict)
    code_name: Optional[str] = None  # an explicit --code


def _env_target(env: Mapping[str, str]) -> Optional[str]:
    for var in (BILL_TO_VAR, JOB_OWNER_VAR, "OVERCODE_SESSION_ID"):
        value = (env.get(var) or "").strip()
        if value:
            return value
    return None


def _find_agent(manager, key: str) -> Optional[dict]:
    """A live record (as a dict, ``_live: True``) or an archived one, by id or name."""
    session = manager.get_session(key) or manager.resolve_session_name(key)
    if session is not None:
        return {"id": session.id, "name": session.name, "_live": True}
    needle = key.encode("utf-8")
    for record in manager.iter_archived_records(newest_first=True, needle=needle):
        if record.get("id") == key or record.get("name") == key:
            return dict(record)
    return None


def resolve_target(manager, *, agent: Optional[str] = None, code: Optional[str] = None,
                   env: Optional[Mapping[str, str]] = None) -> Target:
    """Who a record bills to (see the module docstring); RecordError when nobody."""
    env = os.environ if env is None else env
    key = (agent or "").strip() or None
    if key is None and not (code or "").strip():
        key = _env_target(env)
    if key is None:
        if (code or "").strip():
            return Target(code_name=code.strip())
        raise RecordError(
            "nothing to bill: run inside an overcode agent or job, or give --agent or --code "
            f"(or set {BILL_TO_VAR})")
    found = _find_agent(manager, key)
    if found is None:
        raise RecordError(f"no agent '{key}' (live or archived)")
    return Target(agent_id=found["id"], agent_name=found.get("name"),
                  live=bool(found.get("_live")), record=found,
                  code_name=(code or "").strip() or None)


def price_spend(spend: Spend, provider: Optional[str] = None,
                routing: Optional[str] = None) -> tuple:
    """``(cost, priced, provider)`` of a spend (see the module docstring)."""
    if spend.usd is not None:
        return float(spend.usd), "reported", spend.provider or provider
    from .pricing import is_priced
    from .settings import get_model_pricing, get_user_config

    provider = spend.provider or provider
    mp = get_model_pricing(spend.model, get_user_config(), provider=provider, routing=routing)
    px = [float(mp.input), float(mp.output), float(mp.cache_write), float(mp.cache_read)]
    cost = ledger_mod.price(px, spend.usage())
    return cost, ("estimate" if is_priced(spend.model) else "fallback"), provider


def _state_path(ledger):
    return ledger.dir / STATE_NAME


def _load_state(ledger) -> dict:
    try:
        data = json.loads(_state_path(ledger).read_text())
    except (OSError, ValueError):
        return {"v": 1, "runs": {}}
    if not isinstance(data, dict) or not isinstance(data.get("runs"), dict):
        return {"v": 1, "runs": {}}
    return data


def _save_state(ledger, data: dict, now: datetime) -> None:
    cutoff = stamp(now - timedelta(days=FORGET_DAYS))
    data["runs"] = {k: v for k, v in data["runs"].items()
                    if isinstance(v, dict) and str(v.get("t", "")) >= cutoff}
    path = _state_path(ledger)
    tmp = path.with_name(f".{STATE_NAME}.{os.getpid()}.tmp")
    with open(tmp, "w") as f:
        f.write(json.dumps(data, sort_keys=True))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _empty_cum() -> dict:
    return {"cost": 0.0, "in": 0, "out": 0, "cw": 0, "cr": 0}


def _tokens(cum: Mapping) -> int:
    return sum(int(cum.get(k, 0) or 0) for k in _USAGE_KEYS)


def _row(run_id: str, run: dict, *, now: datetime, source: Optional[dict]) -> dict:
    cum, base = run["cum"], run.get("base") or _empty_cum()
    return {
        "t": stamp(now), "seq": time.time_ns(),
        "sid": RUN_PREFIX + run_id, "name": run.get("name") or run_id,
        "parent": run.get("agent"),
        **({"code": run["code"]} if run.get("code_is_id") else {}),
        "billing_code": run.get("code_name") or run.get("code"),
        "seg": int(run.get("seg", 0)), "model": run.get("model"),
        "cost": float(cum["cost"]), "tokens": _tokens(cum),
        "tok_in": int(cum["in"]), "tok_out": int(cum["out"]),
        "tok_cache": int(cum["cw"]) + int(cum["cr"]),
        "tok_cw": int(cum["cw"]), "tok_cr": int(cum["cr"]), "px": None,
        "base_cost": float(base["cost"]), "base_tokens": _tokens(base),
        "base_usage": {k: int(base.get(k, 0) or 0) for k in _USAGE_KEYS},
        "kind": "final", "external": True, "category": run.get("category") or CATEGORY_LLM,
        "provider": run.get("provider"), "priced": run.get("priced"),
        **({"source": source} if source else {}),
    }


def default_source() -> dict:
    """Where a record came from: the recording process's parent (the eval), host."""
    return {"pid": os.getppid(), "host": socket.gethostname()}


@dataclass
class Item:
    """One amount to record in a batch (``record_batch``).

    ``category``: llm, compute, storage or other (default: llm for tokens,
    other for a bare cost). ``sub``: the subagent label a sub-token named
    (its spend is that subagent's); ``direct``: the agent's own gateway
    token (direct eval spend). ``at``: when it was spent (epoch seconds).
    ``key``: an idempotency key; an item whose key was recorded before is
    not recorded again (``duplicate`` in its answer).
    """
    target: Target
    spend: Spend
    run: Optional[str] = None
    label: Optional[str] = None
    source: Optional[dict] = None
    category: Optional[str] = None
    sub: Optional[str] = None
    at: Optional[float] = None
    direct: bool = False
    key: Optional[str] = None
    note: Optional[str] = None


def category_of(item: "Item") -> str:
    if item.category:
        return item.category
    return CATEGORY_LLM if item.spend.usd is None else "other"


def _keys_path(ledger):
    return ledger.dir / KEYS_NAME


def _recorded_keys(ledger) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    try:
        with open(_keys_path(ledger), encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue  # a torn last line
                if isinstance(entry, dict) and isinstance(entry.get("k"), str):
                    out[entry["k"]] = entry
    except OSError:
        pass
    return out


def _append_keys(ledger, entries: List[dict]) -> None:
    if not entries:
        return
    with open(_keys_path(ledger), "a", encoding="utf-8") as f:
        f.write("".join(json.dumps(e, sort_keys=True) + "\n" for e in entries))
        f.flush()
        os.fsync(f.fileno())


def _bump(stats: dict, field: str, key: str, cost: float) -> None:
    by = stats.get(field)
    by = dict(by) if isinstance(by, dict) else {}
    by[key] = round(float(by.get(key, 0.0) or 0.0) + cost, 6)
    stats[field] = by


def _note_direct(stats: dict, at: float, cost: float) -> None:
    """Add a direct gateway spend to its minute's bucket (``external_direct_times``)."""
    minute = int(at // 60) * 60
    times = [list(x) for x in (stats.get("external_direct_times") or [])
             if isinstance(x, (list, tuple)) and len(x) == 2]
    if times and times[-1][0] == minute:
        times[-1][1] = round(times[-1][1] + cost, 6)
    else:
        times.append([minute, round(cost, 6)])
        times.sort(key=lambda x: x[0])
    stats["external_direct_times"] = times[-DIRECT_TIMES_KEEP:]


def record(manager, spend: Spend, *, agent: Optional[str] = None, code: Optional[str] = None,
           run: Optional[str] = None, label: Optional[str] = None,
           source: Optional[dict] = None, env: Optional[Mapping[str, str]] = None,
           now: Optional[datetime] = None) -> dict:
    """Record ``spend`` (see the module docstring); returns what was recorded.

    ``{"run", "sid", "agent", "agent_name", "code", "code_name", "cost",
    "priced", "provider", "run_cost", "external_cost", "charged",
    "budget", "over_budget"}``.
    """
    spend.validate()
    target = resolve_target(manager, agent=agent, code=code, env=env)
    return record_batch(manager, [Item(target, spend, run, label, source)], now=now)[0]


def record_batch(manager, items, *, now: Optional[datetime] = None,
                 cursor: Optional[Tuple[str, object]] = None) -> List[dict]:
    """Record several amounts in one write: one sessions transaction, one
    ledger lock, one row per run touched (its last cumulative).

    ``cursor`` (name, value) is saved in the run state in the same write
    (``cursors``), so a source read up to it (a gateway's usage feed) is
    recorded exactly once. A batch whose rows never reached the ledger (a
    crash after the state was saved) has them written by the next batch.
    """
    from .budget_gate import charged_cost
    from .codes import HUMAN, is_code_id

    now = now or datetime.now()
    ledger = manager.ledger
    for item in items:
        item.spend.validate()
    explicit = {item.target.code_name: ledger.codes.resolve(item.target.code_name, source=HUMAN)
                for item in items if item.target.code_name}
    outs: List[dict] = []
    with manager._state_transaction() as txn:
        state = txn.state
        with ledger.locked():
            seen_keys = _recorded_keys(ledger) if any(i.key for i in items) else {}
            new_keys: List[dict] = []
            notes: Dict[str, List[tuple]] = {}  # agent -> (category, sub, direct, at, cost)
            data = _load_state(ledger)
            data.setdefault("cursors", {})
            # Rows a crash kept from the ledger last time
            heal = [(rid, run) for rid, run in data["runs"].items()
                    if isinstance(run, dict) and run.get("unrowed")]
            touched: Dict[str, Tuple[dict, Optional[dict]]] = {}
            agents: Dict[str, float] = {}
            for item in items:
                target, spend = item.target, item.spend
                if item.key and item.key in seen_keys:
                    was = seen_keys[item.key]
                    outs.append({"duplicate": True, "key": item.key, "run": was.get("run"),
                                 "sid": RUN_PREFIX + str(was.get("run")), "agent": target.agent_id,
                                 "agent_name": target.agent_name, "cost": 0.0,
                                 "recorded_cost": was.get("cost"), "recorded_at": was.get("t"),
                                 "code": None, "code_name": was.get("code_name"),
                                 "priced": None, "provider": None, "run_cost": None,
                                 "_tokens": 0})
                    continue
                run_id = (item.run or "").strip() or uuid.uuid4().hex[:12]
                record_ = state.get(target.agent_id) if target.agent_id else None
                if record_ is None and target.agent_id and not target.live:
                    record_ = target.record  # archived: bill to the code it ended on
                provider = record_.get("provider") if record_ is not None else None
                routing = record_.get("bedrock_routing") if record_ is not None else None
                # An agent on claude.ai (a subscription) still runs its evals on an API key
                provider = provider if provider == "bedrock" else "anthropic"
                cost, priced, provider = price_spend(spend, provider, routing)
                existing = data["runs"].get(run_id)
                if target.code_name:
                    code_key = explicit[target.code_name]
                elif record_ is not None:
                    code_key = ledger_mod.billing_code_of(record_)
                elif existing:
                    code_key = existing.get("code")
                else:
                    raise RecordError(f"agent '{target.agent_id}' has no billing code")
                code_name = ledger.codes.name_of(code_key)
                entry = dict(existing) if isinstance(existing, dict) else {
                    "seg": 0, "cum": _empty_cum(), "base": _empty_cum()}
                if existing and existing.get("code") != code_key:
                    # Its agent was rebilled since: later spend goes to the new code
                    entry["seg"] = int(existing.get("seg", 0)) + 1
                    entry["base"] = dict(existing["cum"])
                cum = dict(entry["cum"])
                cum["cost"] = float(cum.get("cost", 0.0)) + cost
                for k, v in spend.usage().items():
                    cum[k] = int(cum.get(k, 0) or 0) + v
                category = category_of(item)
                entry.update(cum=cum, code=code_key, code_is_id=is_code_id(code_key),
                             category=category if entry.get("category") in (None, category)
                             else "mixed",
                             code_name=code_name, agent=target.agent_id or entry.get("agent"),
                             name=item.label or entry.get("name") or run_id,
                             model=spend.model or entry.get("model"), provider=provider,
                             priced=priced if entry.get("priced") in (None, priced) else "mixed",
                             t=stamp(now), unrowed=True)
                data["runs"][run_id] = entry
                touched[run_id] = (entry, item.source)
                if target.agent_id:
                    agents[target.agent_id] = agents.get(target.agent_id, 0.0) + cost
                    notes.setdefault(target.agent_id, []).append(
                        (category, item.sub, item.direct,
                         item.at if item.at is not None else now.timestamp(), cost,
                         bool((item.source or {}).get("gateway"))))
                if item.key:
                    seen_keys[item.key] = {"k": item.key, "t": stamp(now), "run": run_id,
                                           "cost": round(cost, 6), "code_name": code_name}
                    new_keys.append(seen_keys[item.key])
                outs.append({"run": run_id, "category": category, "sid": RUN_PREFIX + run_id,
                             "agent": target.agent_id, "agent_name": target.agent_name,
                             "code": code_key, "code_name": code_name, "cost": cost,
                             "priced": priced, "provider": provider,
                             "run_cost": float(cum["cost"]) - float(entry["base"].get("cost", 0.0)),
                             "_tokens": _tokens(spend.usage())})
            if cursor is not None:
                data["cursors"][cursor[0]] = cursor[1]
            # Run state (and cursor) first: a crash before the rows is healed next batch
            _save_state(ledger, data, now)
            # Then the keys: a crash before them could record a retry again,
            # never lose a record
            _append_keys(ledger, new_keys)
            rows = [_row(rid, run, now=now, source=None) for rid, run in heal
                    if rid not in touched]
            rows += [_row(rid, entry, now=now, source=source)
                     for rid, (entry, source) in touched.items()]
            ledger.append_locked(rows, now=now)
            for _, run in heal:
                run.pop("unrowed", None)
            for entry, _ in touched.values():
                entry.pop("unrowed", None)
            _save_state(ledger, data, now)
            totals = {}
            for run in data["runs"].values():
                if isinstance(run, dict) and run.get("agent") in agents:
                    totals[run["agent"]] = totals.get(run["agent"], 0.0) + float(
                        (run.get("cum") or {}).get("cost", 0.0))
        for agent_id, cost in agents.items():
            live = state.get(agent_id)
            if live is None:
                continue
            stats = live.setdefault("stats", {})
            before = float(stats.get("external_cost_usd", 0.0) or 0.0)
            # The runs' total heals a write a crash lost; never below what it was
            stats["external_cost_usd"] = max(before + cost, totals.get(agent_id, 0.0))
            for category, sub, direct, at, amount, metered in notes.get(agent_id, ()):
                if metered:
                    stats["external_gateway_usd"] = round(
                        float(stats.get("external_gateway_usd", 0.0) or 0.0) + amount, 6)
                _bump(stats, "external_by_category", category, amount)
                if sub:
                    by_sub = dict(stats.get("external_by_sub") or {})
                    mine = by_sub.get(sub)
                    mine = dict(mine) if isinstance(mine, dict) else {}
                    mine[category] = round(float(mine.get(category, 0.0) or 0.0) + amount, 6)
                    by_sub[sub] = mine
                    stats["external_by_sub"] = by_sub
                elif direct:
                    _note_direct(stats, at, amount)
                    stats["external_direct_usd"] = round(
                        float(stats.get("external_direct_usd", 0.0) or 0.0) + amount, 6)
            txn.dirty = True
        for out in outs:
            tokens = out.pop("_tokens")
            live = state.get(out["agent"]) if out["agent"] else None
            if out.get("duplicate"):
                tokens = 0
            if live is None:
                out.update(external_cost=None, charged=None, budget=None, over_budget=False)
                continue
            stats = live["stats"]
            stats["external_tokens"] = int(stats.get("external_tokens", 0) or 0) + tokens
            budget = float(live.get("cost_budget_usd", 0.0) or 0.0)
            charged = charged_cost(stats)
            out.update(external_cost=stats["external_cost_usd"], charged=charged, budget=budget,
                       over_budget=budget > 0 and charged >= budget)
    return outs


# ── miscellaneous spend from the CLI: rates, periods, keys ──────────────

_UNIT_SECONDS = {"s": 1, "sec": 1, "m": 60, "min": 60, "h": 3600, "hr": 3600, "hour": 3600,
                 "d": 86400, "day": 86400, "w": 604800, "week": 604800,
                 "mo": 2592000, "month": 2592000}
_DURATION = re.compile(r"(\d+(?:\.\d+)?)\s*(mo|month|week|w|day|d|hour|hr|h|min|m|sec|s)",
                       re.I)


def parse_rate(text: str) -> float:
    """A rate as dollars per second: ``2.40/h``, ``$0.05/min``, ``40/day`` (bare: per hour)."""
    raw = (text or "").strip().lower().lstrip("$")
    amount, _, unit = raw.partition("/")
    try:
        value = float(amount)
    except ValueError:
        raise RecordError(f"not a rate: {text!r} (like 2.40/h)") from None
    unit = unit.strip() or "h"
    seconds = _UNIT_SECONDS.get(unit)
    if seconds is None:
        raise RecordError(f"unknown rate unit in {text!r}: use s, min, h, day, week or month")
    if value < 0:
        raise RecordError(f"a rate must be >= 0, not {text!r}")
    return value / seconds


def parse_duration(text: str) -> float:
    """Seconds in ``1h``, ``30m``, ``1h30m``, ``1d``, or ISO ``PT1H30M``."""
    raw = (text or "").strip()
    iso = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?"
                       r"(?:(\d+(?:\.\d+)?)S)?)?", raw.upper())
    if iso and any(iso.groups()):
        d, h, m, sec = (float(g) if g else 0.0 for g in iso.groups())
        return d * 86400 + h * 3600 + m * 60 + sec
    pos, total = 0, 0.0
    for match in _DURATION.finditer(raw):
        if raw[pos:match.start()].strip():
            break
        total += float(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()]
        pos = match.end()
    if pos == 0 or raw[pos:].strip() or total <= 0:
        raise RecordError(f"not a duration: {text!r} (like 1h, 30m, 1d or PT1H)")
    return total


def _parse_when(text: str) -> datetime:
    try:
        when = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        raise RecordError(f"not a time: {text!r} (ISO, like 2026-12-02T18:00)") from None
    return when if when.tzinfo else when.astimezone()  # naive: local time


def parse_period(text: str) -> Tuple[datetime, float]:
    """``<start>/<duration>`` or ``<start>/<end>`` (ISO times): (start, seconds)."""
    start_text, slash, rest = (text or "").partition("/")
    if not slash or not start_text.strip() or not rest.strip():
        raise RecordError(f"not a period: {text!r} (like 2026-12-02T18:00/1h)")
    start = _parse_when(start_text)
    try:
        seconds = parse_duration(rest)
    except RecordError:
        end = _parse_when(rest)
        seconds = (end - start).total_seconds()
    if seconds <= 0:
        raise RecordError(f"a period must end after it starts: {text!r}")
    return start, seconds


def period_key(start: datetime, seconds: float) -> str:
    """A period's canonical form (UTC start, whole seconds): the same however it was written."""
    from datetime import timezone
    return f"{start.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}/{int(round(seconds))}s"


def rate_cost(rate_per_second: float, seconds: float) -> float:
    return round(rate_per_second * seconds, 6)


def safe_run_id(text: str) -> str:
    """A run id from free text (a resource name and who it bills to)."""
    return re.sub(r"[^A-Za-z0-9_.@-]+", "-", text).strip("-")[:120] or uuid.uuid4().hex[:12]


def resolve_token(manager, token: str) -> Tuple[Target, Optional[str]]:
    """Who a gateway token bills: (the agent, live or archived; the sub label or None).

    Checked locally (the token's MAC), no gateway needed. RecordError for a
    token that does not verify or whose agent is gone from every record.
    """
    from .gateway import parse_token

    parsed = parse_token(manager.ledger.dir, (token or "").strip())
    if parsed is None:
        raise RecordError("that gateway token does not verify (not one of this overcode's)")
    agent_id, sub = parsed
    found = _find_agent(manager, agent_id)
    if found is None:
        raise RecordError(f"the token's agent ({agent_id}) is in no live or archived record")
    return Target(agent_id=found["id"], agent_name=found.get("name"),
                  live=bool(found.get("_live")), record=found), sub
