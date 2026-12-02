"""The spend gateway: a corp LLM gateway that evals and sims spend through.

``docs/design/experiment-billing.md``. The gateway itself lives on the corp
network (not in overcode). overcode's side:

* **Identity.** Every agent has a gateway *token*, ``ocg_<agent id>.<mac>``:
  the agent's id and an HMAC of it under a secret only this overcode holds
  (``ledger/.gateway_secret``), so a token cannot be made up for another
  agent and needs no storage (a restart or a rename keeps it). The variables
  of ``billing.gateway.env`` (``{token}`` substituted) are set in every
  agent's launch line and every ``overcode bash`` job an agent starts, so
  every process an agent spawns knows the gateway, and only it, by that
  token. A child agent has its own token.
* **overcode → gateway** (``PUT {url}/allowances``): every live agent's
  token, agent, code and ``limit_usd``: what it may still spend through the
  gateway, its budget less its own conversation's spend (``null``: no
  budget). The gateway refuses a token whose metered spend has reached its
  limit, and any token missing from the last push.
* **gateway → overcode** (``GET {url}/usage?after=<cursor>``): metered usage
  events after a cursor. Each sync records them (``external_spend.
  record_batch``) as one run per agent (``gw-<agent id>``), the cursor saved
  in the same write: each event is billed once. A token that does not
  verify is billed to ``billing.default_code`` (the money stays visible).

One sync at a time (``.gateway_sync.lock``, not waited for): the daemon's
housekeeping thread and ``overcode spend sync`` never read the same cursor.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Tuple

try:
    import fcntl
    HAS_FCNTL = True
except ImportError:  # pragma: no cover - Windows
    HAS_FCNTL = False

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "ocg_"
SECRET_NAME = ".gateway_secret"
CURSOR = "gateway"
RUN_PREFIX = "gw-"
UNATTRIBUTED_RUN = "gw-unattributed"
PAGE_LIMIT = 1000
MAX_PAGES = 50


class GatewayError(RuntimeError):
    """The gateway could not be reached, or answered something unusable."""


# ── tokens ──────────────────────────────────────────────────────────────


def _secret(ledger_dir: Path) -> bytes:
    path = Path(ledger_dir) / SECRET_NAME
    try:
        return path.read_bytes().strip()
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_hex(32).encode()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:  # another process made it first
        return path.read_bytes().strip()
    with os.fdopen(fd, "wb") as f:
        f.write(value)
    return value


def _mac(secret: bytes, message: str) -> str:
    return hmac.new(secret, message.encode(), hashlib.sha256).hexdigest()[:32]


# A sub-token's label: what the agent calls the subagent it hands it to
SUB_LABEL = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
# A gateway token anywhere in a text (a subagent's prompt): agent id, an
# optional sub label, the MAC
TOKEN_IN_TEXT = re.compile(r"\bocg_[A-Za-z0-9_-]+(?:\.[a-z0-9][a-z0-9_-]{0,39})?\.[0-9a-f]{32}\b")


def sub_label(text: str) -> str:
    """``text`` as a sub-token label (lower case, ``[a-z0-9_-]``, 40 at most)."""
    label = re.sub(r"[^a-z0-9_-]+", "-", (text or "").strip().lower()).strip("-_")[:40]
    return label or secrets.token_hex(4)


def token_for(ledger_dir: Path, agent_id: str, sub: Optional[str] = None) -> str:
    """The gateway token of ``agent_id`` (``ocg_<id>.<mac>``), or of one of its
    subagents (``ocg_<id>.<sub>.<mac>``, the MAC over ``<id>/<sub>``)."""
    secret = _secret(ledger_dir)
    if sub is None:
        return f"{TOKEN_PREFIX}{agent_id}.{_mac(secret, agent_id)}"
    if not SUB_LABEL.match(sub):
        raise ValueError(f"not a sub-token label: {sub!r}")
    return f"{TOKEN_PREFIX}{agent_id}.{sub}.{_mac(secret, agent_id + '/' + sub)}"


def parse_token(ledger_dir: Path, token) -> Optional[Tuple[str, Optional[str]]]:
    """``(agent id, sub label or None)`` of a token that verifies, else None."""
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        return None
    head, dot, mac = token[len(TOKEN_PREFIX):].rpartition(".")
    if not dot or not head or len(mac) != 32:
        return None
    agent_id, _, sub = head.partition(".")
    if not agent_id or (sub and not SUB_LABEL.match(sub)):
        return None
    message = f"{agent_id}/{sub}" if sub else agent_id
    if not hmac.compare_digest(mac, _mac(_secret(ledger_dir), message)):
        return None
    return agent_id, (sub or None)


def agent_of(ledger_dir: Path, token) -> Optional[str]:
    """The agent id a token (its own or a sub-token) was made for, or None when it does not verify."""
    parsed = parse_token(ledger_dir, token)
    return parsed[0] if parsed else None


# ── sub-tokens issued ───────────────────────────────────────────────────
#
# ``ledger/gateway_subs.json``: {agent id: {label: issued stamp}}. The
# allowance push lists each live agent's sub-tokens under it, and the
# gateway counts them against the agent's one limit.

SUBS_NAME = "gateway_subs.json"
SUBS_KEEP = 200  # per agent: the oldest go first


def _subs_path(ledger_dir: Path) -> Path:
    return Path(ledger_dir) / SUBS_NAME


def issued_subs(ledger_dir: Path) -> Dict[str, Dict[str, str]]:
    try:
        data = json.loads(_subs_path(ledger_dir).read_text())
    except (OSError, ValueError):
        return {}
    return {a: dict(s) for a, s in data.items() if isinstance(s, dict)} if isinstance(data, dict) else {}


def issue_sub(ledger_dir: Path, agent_id: str, label: str, now: Optional[datetime] = None) -> str:
    """Record a sub-token for ``agent_id``'s subagent ``label`` and return it.

    Issuing the same label again returns the same token (it is derived, not stored).
    """
    from .clock import stamp

    label = sub_label(label)
    token = token_for(ledger_dir, agent_id, label)
    path = _subs_path(ledger_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(path.with_name(".gateway_subs.lock")):
        data = issued_subs(ledger_dir)
        mine = data.setdefault(agent_id, {})
        if label not in mine:
            mine[label] = stamp(now or datetime.now())
            if len(mine) > SUBS_KEEP:
                for old in sorted(mine, key=mine.get)[:len(mine) - SUBS_KEEP]:
                    del mine[old]
            tmp = path.with_name(f".{SUBS_NAME}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, sort_keys=True))
            os.replace(tmp, path)
    return token


def forget_subs(ledger_dir: Path, live_ids) -> None:
    """Drop the sub-tokens of agents no longer live (their tokens are refused anyway)."""
    path = _subs_path(ledger_dir)
    if not path.exists():
        return
    live = set(live_ids)
    with _file_lock(path.with_name(".gateway_subs.lock")):
        data = issued_subs(ledger_dir)
        kept = {a: s for a, s in data.items() if a in live}
        if kept != data:
            tmp = path.with_name(f".{SUBS_NAME}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(kept, sort_keys=True))
            os.replace(tmp, path)


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    if not HAS_FCNTL:
        yield
        return
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ── the workers' environment ────────────────────────────────────────────

# Always set when a gateway is configured, on every backend: no agent CLI
# reads it, so a skipped backend's agent still has its token to hand on
TOKEN_VAR = "OVERCODE_GATEWAY_TOKEN"

# Backends whose own conversations read OPENAI_* (billing.gateway.skip_backends
# default; docs/design/experiment-billing.md §2): with the gateway's variables
# in their env, their own traffic would reach the gateway on the agent's token
# and be billed twice (once from the transcript, once metered).
DEFAULT_SKIP_BACKENDS = ("codex", "opencode", "opencode2", "hermes", "grok")


def worker_env(cfg: Optional[Mapping], ledger_dir: Path, agent_id: Optional[str],
               backend: Optional[str] = None) -> Dict[str, str]:
    """The ``billing.gateway.env`` variables for ``agent_id``'s processes ({} without either).

    A backend in ``skip_backends`` gets only ``OVERCODE_GATEWAY_TOKEN``.
    """
    if not cfg or not agent_id or not (cfg.get("env") or cfg.get("url")):
        return {}
    token = token_for(ledger_dir, agent_id)
    skip = cfg.get("skip_backends")
    skip = DEFAULT_SKIP_BACKENDS if skip is None else skip
    if backend is not None and backend in skip:
        return {TOKEN_VAR: token}
    return token_env(cfg, token, agent_id)


def token_env(cfg: Mapping, token: str, agent_id: str = "") -> Dict[str, str]:
    """Every gateway variable for ``token``: ``OVERCODE_GATEWAY_TOKEN`` and
    ``billing.gateway.env`` with ``{token}``, ``{agent_id}`` and ``{url}`` (the
    advertised URL) substituted. What ``overcode spend run`` sets.

    Increment 1 covers the OpenAI family (``OPENAI_BASE_URL`` /
    ``OPENAI_API_KEY``); the Anthropic and Bedrock families join here.
    """
    out = {TOKEN_VAR: token}
    url = cfg.get("advertise_url") or cfg.get("url") or ""
    for name, value in (cfg.get("env") or {}).items():
        out[name] = (value.replace("{token}", token).replace("{agent_id}", agent_id)
                     .replace("{url}", url))
    return out


def configured_worker_env(ledger_dir: Path, agent_id: Optional[str],
                          backend: Optional[str] = None) -> Dict[str, str]:
    """``worker_env`` from config; {} with no gateway configured or a config error."""
    try:
        from .config import get_gateway_config

        return worker_env(get_gateway_config(), ledger_dir, agent_id, backend)
    except Exception as e:  # never fail a launch for the gateway
        logger.warning("gateway env not set: %s", e)
        return {}


def admin_key(cfg: Mapping, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The gateway's admin secret: ``admin_key_file``, else ``$admin_key_env``
    when set, else ``~/.overcode/secrets/gateway-admin`` (generated on first
    use, so the daemon and ``gateway serve`` agree with no shell profile)."""
    from . import secrets_store

    value, _ = secrets_store.resolve(file=cfg.get("admin_key_file"),
                                     env=cfg.get("admin_key_env"),
                                     store=secrets_store.GATEWAY_ADMIN, generate=True,
                                     environ=env)
    return value


# ── the API ─────────────────────────────────────────────────────────────


class GatewayClient:
    """The gateway's overcode API (module docstring), over HTTP(S)."""

    def __init__(self, url: str, key: Optional[str] = None, timeout: float = 10.0):
        self.url = url.rstrip("/")
        self.key = key
        self.timeout = timeout

    @classmethod
    def from_config(cls, cfg: Mapping, env: Optional[Mapping[str, str]] = None) -> "GatewayClient":
        if not cfg.get("url"):
            raise GatewayError("billing.gateway.url is not set")
        return cls(cfg["url"], admin_key(cfg, env), cfg.get("timeout_seconds", 10.0))

    def _call(self, method: str, path: str, body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method)
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if self.key:
            request.add_header("Authorization", f"Bearer {self.key}")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                text = response.read().decode("utf-8")
        except Exception as e:
            raise GatewayError(f"{method} {path}: {e}") from e
        if not text.strip():
            return None
        try:
            return json.loads(text)
        except ValueError as e:
            raise GatewayError(f"{method} {path}: not JSON") from e

    def usage(self, after=None, limit: int = PAGE_LIMIT) -> dict:
        """``{"events": [...], "next": cursor, "more": bool}``: events after ``after``."""
        query = {"limit": limit, **({"after": after} if after is not None else {})}
        page = self._call("GET", "/usage?" + urllib.parse.urlencode(query))
        if not isinstance(page, dict) or not isinstance(page.get("events"), list):
            raise GatewayError("GET /usage: no 'events' list")
        return page

    def put_allowances(self, allowances: List[dict]) -> None:
        self._call("PUT", "/allowances", {"agents": allowances})


# ── sync ────────────────────────────────────────────────────────────────


@contextmanager
def _sync_lock(ledger_dir: Path) -> Iterator[bool]:
    """Whether this process may sync now (another sync holds it: False, no wait)."""
    Path(ledger_dir).mkdir(parents=True, exist_ok=True)
    if not HAS_FCNTL:
        yield True
        return
    fd = os.open(Path(ledger_dir) / ".gateway_sync.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _charged(session) -> float:
    from .budget_gate import charged_cost
    return charged_cost(session.stats)


def tree_remaining(sessions) -> Dict[str, Optional[float]]:
    """What each agent may still spend, budgets anywhere above it counted.

    A budget caps the charged spend (own + external) of its agent's whole
    tree. Budgets are granted down the tree (``budget transfer``), so a
    budgeted agent's *tree budget* is its own budget plus its descendants'
    budgets (what it granted, still held below); its tree's room is that
    less the tree's charged spend (released children's included). An
    agent's room is the least of its own tree's and every budgeted
    ancestor's: ``None`` when nothing above or at it has a budget.
    """
    by_id = {s.id: s for s in sessions}
    children: Dict[str, List[str]] = {}
    for s in sessions:
        parent = s.parent_session_id
        if parent and parent in by_id and parent != s.id:
            children.setdefault(parent, []).append(s.id)
    tree_budget: Dict[str, float] = {}
    tree_spent: Dict[str, float] = {}

    def walk(sid: str, seen: set) -> None:
        seen.add(sid)
        s = by_id[sid]
        budget = float(s.cost_budget_usd or 0.0)
        spent = _charged(s) + float(getattr(s, "released_children_cost_usd", 0.0) or 0.0)
        for child in children.get(sid, []):
            if child in seen:
                continue  # a cycle in corrupt parent links: count each once
            walk(child, seen)
            budget += tree_budget[child]
            spent += tree_spent[child]
        tree_budget[sid], tree_spent[sid] = budget, spent

    roots = [sid for sid in by_id
             if not by_id[sid].parent_session_id or by_id[sid].parent_session_id not in by_id]
    seen: set = set()
    for sid in roots + list(by_id):
        if sid not in seen:
            walk(sid, seen)

    room: Dict[str, Optional[float]] = {}
    for sid, s in by_id.items():
        best: Optional[float] = None
        node: Optional[str] = sid
        chain: set = set()
        while node and node in by_id and node not in chain:
            chain.add(node)
            if float(by_id[node].cost_budget_usd or 0.0) > 0:
                left = tree_budget[node] - tree_spent[node]
                best = left if best is None else min(best, left)
            node = by_id[node].parent_session_id
        room[sid] = best
    return room


def allowances(manager) -> List[dict]:
    """Every live agent's tokens and what they may have metered in total.

    ``limit_usd`` is cumulative, as the gateway counts: what overcode has
    recorded of the gateway's metering for the agent so far
    (``external_gateway_usd``; rentals and other recorded spend are not
    the gateway's to count) plus its room (``tree_remaining``, which does
    count them); ``null`` with no budget at or above it. Its sub-tokens
    (``subs``) draw on the same limit.
    """
    from .ledger import billing_code_of

    ledger = manager.ledger
    sessions = [s for s in manager.list_sessions() if getattr(s, "is_remote", False) is not True]
    room = tree_remaining(sessions)
    subs = issued_subs(ledger.dir)
    out = []
    for session in sessions:
        code = billing_code_of(session)
        metered = float(getattr(session.stats, "external_gateway_usd", 0.0) or 0.0)
        left = room.get(session.id)
        out.append({
            "token": token_for(ledger.dir, session.id),
            "agent_id": session.id, "agent_name": session.name,
            "parent_id": session.parent_session_id,
            "code_id": code, "code_name": ledger.codes.name_of(code),
            "subs": [{"sub": label, "token": token_for(ledger.dir, session.id, label)}
                     for label in sorted(subs.get(session.id, {}))],
            "limit_usd": None if left is None else round(metered + max(0.0, left), 6),
            "metered_usd": metered,
        })
    return out


def _num(event: Mapping, *names: str) -> int:
    for name in names:
        value = event.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            return int(value)
    return 0


def _event_time(event: Mapping) -> Optional[float]:
    t = event.get("t")
    if isinstance(t, (int, float)) and not isinstance(t, bool):
        return float(t)
    if isinstance(t, str) and t:
        try:
            return datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _items(manager, events: List[dict], found: Dict[str, object]):
    """The ``record_batch`` items of usage events; ``found`` caches agent lookups.

    An agent's own token's events go to its run ``gw-<agent>`` (its *direct*
    eval spend); a sub-token's to ``gw-<agent>.<sub>``, the subagent's.
    """
    from .config import get_billing_defaults
    from .external_spend import CATEGORY_LLM, Item, Spend, Target, _find_agent

    ledger_dir = manager.ledger.dir
    items = []
    for event in events:
        if not isinstance(event, dict):
            continue
        cost = event.get("cost_usd")
        cost = (float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool)
                and cost >= 0 else None)
        provider = event.get("provider") or None
        spend = Spend(model=event.get("model") or "unknown",
                      tok_in=_num(event, "input_tokens", "prompt_tokens"),
                      tok_out=_num(event, "output_tokens", "completion_tokens"),
                      tok_cw=_num(event, "cache_creation_input_tokens", "cache_write_tokens"),
                      tok_cr=_num(event, "cache_read_input_tokens", "cache_read_tokens"),
                      usd=cost, provider=provider)
        parsed = parse_token(ledger_dir, event.get("token"))
        agent_id, sub = parsed if parsed else (None, None)
        if agent_id is not None and agent_id not in found:
            found[agent_id] = _find_agent(manager, agent_id)
        record = found.get(agent_id) if agent_id else None
        source = {"gateway": True, **({"event": event["id"]} if event.get("id") else {}),
                  **({"task": event["task"]} if isinstance(event.get("task"), str) else {})}
        when = _event_time(event)
        if record is None:
            code = get_billing_defaults()["default_code"]
            items.append(Item(Target(code_name=code), spend, UNATTRIBUTED_RUN,
                              "gateway: unattributed", source, category=CATEGORY_LLM, at=when))
            continue
        target = Target(agent_id=record["id"], agent_name=record.get("name"),
                        live=bool(record.get("_live")), record=record)
        name = record.get("name") or record["id"][:8]
        if sub:
            items.append(Item(target, spend, f"{RUN_PREFIX}{record['id']}.{sub}",
                              f"gateway ({name}/{sub})", source, category=CATEGORY_LLM,
                              sub=sub, at=when))
        else:
            items.append(Item(target, spend, RUN_PREFIX + record["id"], f"gateway ({name})",
                              source, category=CATEGORY_LLM, at=when, direct=True))
    return items


def push_allowances(manager, client: GatewayClient) -> int:
    """Push the allowances alone (a new sub-token); returns how many agents."""
    pushed = allowances(manager)
    client.put_allowances(pushed)
    return len(pushed)


def sync(manager, client: GatewayClient, *, now: Optional[datetime] = None,
         max_pages: int = MAX_PAGES) -> Optional[dict]:
    """Push allowances, then record usage events up to the gateway's newest.

    Returns ``{"agents", "events", "recorded_usd", "pages"}``, or None when
    another sync is running. Raises GatewayError when the gateway fails;
    whatever pages were recorded before stay recorded.
    """
    from .external_spend import _load_state, record_batch

    ledger = manager.ledger
    with _sync_lock(ledger.dir) as mine:
        if not mine:
            return None
        pushed = allowances(manager)
        client.put_allowances(pushed)
        forget_subs(ledger.dir, [a["agent_id"] for a in pushed])
        counts = {"agents": len(pushed), "events": 0, "recorded_usd": 0.0, "pages": 0}
        found: Dict[str, object] = {}
        for _ in range(max_pages):
            cursor = _load_state(ledger).get("cursors", {}).get(CURSOR)
            page = client.usage(after=cursor)
            events = page["events"]
            following = page.get("next", cursor)
            counts["pages"] += 1
            if events or following != cursor:
                outs = record_batch(manager, _items(manager, events, found), now=now,
                                    cursor=(CURSOR, following))
                counts["events"] += len(events)
                counts["recorded_usd"] += sum(o["cost"] for o in outs)
            if not page.get("more") or not events:
                break
        return counts
