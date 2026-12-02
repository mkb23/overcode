"""What an agent's row shows of its external spend (experiment billing).

Daemon side: built from ``SessionStats`` (``external_*``, kept by
``external_spend.record_batch``) and the agent's hook state; published in
``SessionDaemonState``. Every value holds still between gateway syncs (sums
and names, no clocks), so a quiet fleet sends no deltas.

* ``external_by_category``: ``{category: usd}`` (llm, compute, storage,
  other, or a word an agent chose).
* ``external_subs_usd``: what its subagents spent on their sub-tokens.
* ``external_direct_usd``: what was spent on its own gateway token (its own
  evals, or a subagent that forgot its sub-token).
* ``external_direct_hint``: "probably <subagent>" when most of the direct
  spend fell in minutes when exactly one delegated agent was running.
"""

from __future__ import annotations

from typing import Optional

# The share of the direct spend one subagent must explain for the hint
HINT_SHARE = 0.5


def _num(value) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def by_category(stats) -> dict:
    raw = getattr(stats, "external_by_category", None)
    if not isinstance(raw, dict):
        return {}
    return {str(k): round(_num(v), 6) for k, v in raw.items() if _num(v) > 0}


def sub_categories(value) -> dict:
    """One sub-token's ``{category: usd}`` (an older flat number reads as llm)."""
    if isinstance(value, dict):
        return {str(k): _num(v) for k, v in value.items() if _num(v) > 0}
    return {"llm": _num(value)} if _num(value) > 0 else {}


def subs_usd(stats) -> float:
    raw = getattr(stats, "external_by_sub", None)
    if not isinstance(raw, dict):
        return 0.0
    return round(sum(sum(sub_categories(v).values()) for v in raw.values()), 6)


def direct_usd(stats) -> float:
    return round(_num(getattr(stats, "external_direct_usd", 0.0)), 6)


def _windows(hook_state) -> list:
    """(start, end or None, name) of each delegated agent the hook state remembers."""
    if not isinstance(hook_state, dict):
        return []
    out = []
    swarm = hook_state.get("swarm") if isinstance(hook_state.get("swarm"), dict) else {}
    for agent_id, entry in (hook_state.get("subagents") or {}).items():
        if isinstance(entry, dict) and _num(entry.get("started_at")) > 0:
            out.append((entry["started_at"], None, entry.get("type") or agent_id))
    for agent_id, entry in (swarm.get("done") or {}).items():
        if isinstance(entry, dict) and _num(entry.get("started_at")) > 0:
            out.append((entry["started_at"], _num(entry.get("ended_at")) or None,
                        entry.get("type") or agent_id))
    return out


def direct_hint(stats, hook_state) -> Optional[str]:
    """"probably <subagent>": who most likely spent the direct gateway spend, or None.

    Each minute's direct spend goes to the one delegated agent running in
    it (none, or several: unexplained). The hint names the agent that
    explains at least half of it.
    """
    times = getattr(stats, "external_direct_times", None)
    if not isinstance(times, list) or not times:
        return None
    windows = _windows(hook_state)
    if not windows:
        return None
    total, credit = 0.0, {}
    for item in times:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        minute, usd = _num(item[0]), _num(item[1])
        total += usd
        running = {name for start, end, name in windows
                   if start < minute + 60 and (end is None or end >= minute)}
        if len(running) == 1:
            name = running.pop()
            credit[name] = credit.get(name, 0.0) + usd
    if total <= 0 or not credit:
        return None
    name, usd = max(credit.items(), key=lambda kv: kv[1])
    if usd < total * HINT_SHARE:
        return None
    return f"probably {str(name)[:40]} (${usd:.2f} of ${total:.2f} in its run)"
