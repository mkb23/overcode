"""
Diagnose agents whose running agent process is missing overcode's hook
injection (#435). Used by `overcode doctor`.

An agent is "healthy" when its backend says its observability is wired up —
for Claude Code, that the process was launched with --settings (which carries
the overcode hook commands); for opencode, that the telemetry plugin is
staged in the project. Agents whose process was
started manually in the tmux window — or whose last relaunch predates the
--settings injection commit (#435, 40d1376) — carry no hooks, so the monitor
daemon sees no state changes.
"""

import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Dict, List, Optional, Sequence

from .clock import from_iso
from .session_manager import Session

if TYPE_CHECKING:
    from .history_reader import AgentSessionStats


VERDICT_OK = "ok"
VERDICT_MISSING_SETTINGS = "missing-settings"
VERDICT_NO_AGENT_PROCESS = "no-claude-process"  # wire value kept for compat
VERDICT_NO_CLAUDE = VERDICT_NO_AGENT_PROCESS  # pre-Phase-6 name
VERDICT_WINDOW_GONE = "window-gone"
VERDICT_REMOTE = "remote"
VERDICT_UNKNOWN = "unknown"
# A backend whose telemetry a user has deliberately turned off via
# ``backend_telemetry`` in config.yaml (config.get_backend_telemetry_enabled)
# reads as this instead of VERDICT_MISSING_SETTINGS — same underlying fact
# (no hook state, pane polling only) but an intentional, informational one
# rather than a broken launch. Never emitted for claude-code, which is
# exempt from that config knob.
VERDICT_TELEMETRY_DISABLED = "telemetry-disabled"


FINDING_TOKENS_ZERO = "tokens_zero"
FINDING_CONTEXT_ZERO = "context_zero"
FINDING_COST_ZERO = "cost_zero"
FINDING_SID_ORPHAN = "sid_orphan"
FINDING_DAEMON_DOWN = "daemon_down"
FINDING_STALE_ACTIVITY = "stale_activity"
FINDING_OVERSIGHT_OVERDUE = "oversight_overdue"
FINDING_SLEEP_BUT_ACTIVE = "sleep_but_active"
FINDING_HEARTBEAT_OVERDUE = "heartbeat_overdue"
FINDING_BUDGET_EXCEEDED = "budget_exceeded"
FINDING_SIDS_EMPTY = "sids_empty_with_interactions"
FINDING_MODEL_DRIFT = "model_drift"
FINDING_UNPRICED_BUDGET = "unpriced_model_with_budget"
FINDING_PRICE_GUESS = "price_from_family_row"
FINDING_SPEND_DRIFT = "spend_drift"
FINDING_CONVERSATION = "unknown_conversation"

SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"

# last_activity older than this on a "running" agent is suspicious —
# a healthy monitor bumps it whenever a hook fires.
STALE_ACTIVITY_SECONDS = 4 * 3600

# current_state values in which hooks keep firing: a working agent
WORKING_STATES = frozenset({"running", "running_heartbeat"})

# current_state values that mean "agent is doing something" — if we see any
# of these while the session is flagged asleep, something is wrong.
ACTIVE_STATES = frozenset({
    "running",
    "running_heartbeat",
    "waiting_user",
    "waiting_approval",
    "waiting_heartbeat",
    "waiting_oversight",
})


@dataclass
class Finding:
    """One data-quality concern about an agent."""
    code: str        # e.g. FINDING_TOKENS_ZERO
    severity: str    # SEVERITY_ERROR | SEVERITY_WARNING
    message: str     # human-readable explanation


@dataclass
class AgentHealth:
    """Health snapshot for one agent's claude process."""
    name: str
    tmux_window: str
    launcher_version: str
    claude_pid: Optional[int]
    claude_argv: str
    verdict: str
    details: str
    data_findings: List[Finding] = field(default_factory=list)
    session_id: str = ""  # the agent, should it be renamed while inspected

    @property
    def ok(self) -> bool:
        return self.verdict == VERDICT_OK and not self.data_findings


def _snapshot_process_table() -> List[tuple[int, int, str]]:
    """Return a list of (pid, ppid, argv) for every process visible via `ps`.

    We rely on `ps -eo pid,ppid,args` rather than `pgrep -P` because pgrep's
    BSD variant on macOS has returned empty results in practice (observed
    inside Claude Code's sandboxed shell), while `ps` reliably exposes the
    full ppid graph. A single ps call also avoids an O(N) fork-storm.
    """
    try:
        result = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,args="],
            capture_output=True, text=True, timeout=5,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if result.returncode != 0:
        return []
    rows: List[tuple[int, int, str]] = []
    for raw in result.stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        argv = parts[2] if len(parts) >= 3 else ""
        rows.append((pid, ppid, argv))
    return rows


def _build_child_index(
    rows: List[tuple[int, int, str]],
) -> tuple[Dict[int, List[int]], Dict[int, str]]:
    """Index `rows` into {ppid -> [child pids]} and {pid -> argv}."""
    children: Dict[int, List[int]] = {}
    argv_by_pid: Dict[int, str] = {}
    for pid, ppid, argv in rows:
        children.setdefault(ppid, []).append(pid)
        argv_by_pid[pid] = argv
    return children, argv_by_pid


def get_descendant_pids(
    root_pid: int,
    children: Dict[int, List[int]],
    max_depth: int = 6,
) -> List[int]:
    """BFS the process tree under `root_pid` using a precomputed child index.

    Does not include root_pid itself. Bounded depth prevents runaway on
    pathological trees.
    """
    seen: set[int] = set()
    frontier = [(root_pid, 0)]
    descendants: List[int] = []
    while frontier:
        pid, depth = frontier.pop()
        if depth >= max_depth:
            continue
        for child in children.get(pid, []):
            if child in seen:
                continue
            seen.add(child)
            descendants.append(child)
            frontier.append((child, depth + 1))
    return descendants


def find_agent_process(
    pane_pid: int,
    children: Dict[int, List[int]],
    argv_by_pid: Dict[int, str],
    expected_basenames: Optional[Sequence[str]] = None,
    expected_argv_markers: Optional[Sequence[str]] = None,
) -> tuple[Optional[int], str]:
    """Find the agent CLI process in the tmux pane's process tree.

    Returns (pid, argv) of the first process — the pane's own, then its
    descendants — whose argv's first token
    basename is one of `expected_basenames` (defaulting to the default
    backend's, i.e. `claude`) — or whose argv contains one of
    `expected_argv_markers`, for a backend that runs under an interpreter
    whose basename is not distinctive (hermes: a venv `python` running
    `.../hermes-agent/hermes`). Returns (None, '') if none is found under
    pane_pid.

    We search by argv rather than by stored PID because the user may have
    manually relaunched the agent, in which case any PID we recorded at
    launch is stale — and that's precisely the case we want to diagnose.
    """
    if expected_basenames is None:
        from .backends import get_backend
        expected_basenames = get_backend().process_basenames
    wanted = set(expected_basenames)
    markers = [m for m in (expected_argv_markers or ()) if m]
    # The pane's own process first: a plain-shell row (#496) `exec`s its
    # shell, so the pane root *is* the process. For an agent the root is
    # the window's login shell, which no agent backend's basenames name.
    for pid in [pane_pid] + get_descendant_pids(pane_pid, children):
        argv = argv_by_pid.get(pid, "")
        if not argv:
            continue
        tokens = argv.split()
        if not tokens:
            continue
        basename = tokens[0].rsplit("/", 1)[-1]
        if basename in wanted:
            return pid, argv
        # A console script (pip, uv, a venv) runs as `<interpreter> <path to
        # script> ...`: the kernel puts the shebang's interpreter first, so the
        # agent's own name is the basename of the script it runs.
        if _runs_console_script(tokens, wanted):
            return pid, argv
        if any(marker in argv for marker in markers):
            return pid, argv
    return None, ""


# Compat alias — callers that only ever look for Claude.
find_claude_process = find_agent_process


# A Python interpreter's basename: python, python3, python3.12, the
# free-threaded python3.13t, and macOS framework builds' `Python` (python.org
# and Homebrew re-exec into .../Python.app/Contents/MacOS/Python, which is
# what ps shows for a venv script on those installs).
_INTERPRETER_RE = re.compile(r"python(\d+(\.\d+)*t?)?", re.IGNORECASE)

# Interpreter options that take their value as the next argv token.
_INTERPRETER_OPTIONS_WITH_VALUE = frozenset({"-X", "-W", "-Q"})
# Options after which there is no script: the code is a module or a string.
_INTERPRETER_OPTIONS_WITHOUT_SCRIPT = frozenset({"-m", "-c"})

# How many whitespace-split tokens one path may span (a path with spaces).
_MAX_PATH_TOKENS = 8


def _is_interpreter(basename: str) -> bool:
    """True for a Python interpreter's basename (see ``_INTERPRETER_RE``)."""
    return _INTERPRETER_RE.fullmatch(basename) is not None


def _runs_console_script(tokens: List[str], wanted: set) -> bool:
    """True when ``tokens`` (a process's argv, split on whitespace) is a
    Python interpreter running a script whose basename is in ``wanted``.

    Handles interpreter options before the script (a distro shebang's
    ``python3 -s``, ``-X utf8``), and an interpreter or script path that
    contains spaces. ps joins argv with spaces, so such a path spans several
    tokens; a multi-token candidate counts only if that path exists on
    disk, which keeps an argument that merely *looks* like a path
    (``python run.py /tmp/hermes``, ``node x.js /usr/bin/python3 …``) from
    matching. The common single-token case touches no filesystem: the
    daemon runs this for every agent pane on each resource sweep.
    """
    script_at = _after_interpreter(tokens)
    if script_at is None:
        return False
    i = script_at
    while i < len(tokens) and tokens[i].startswith("-"):
        if tokens[i] in _INTERPRETER_OPTIONS_WITHOUT_SCRIPT:
            return False
        i += 2 if tokens[i] in _INTERPRETER_OPTIONS_WITH_VALUE else 1
    if i >= len(tokens):
        return False
    if tokens[i].rsplit("/", 1)[-1] in wanted:
        return True
    # A script path with spaces: join forward, but only a path that exists.
    for end in range(i + 2, min(len(tokens), i + _MAX_PATH_TOKENS) + 1):
        candidate = " ".join(tokens[i:end])
        if candidate.rsplit("/", 1)[-1] in wanted and os.path.isfile(candidate):
            return True
    return False


def _after_interpreter(tokens: List[str]) -> Optional[int]:
    """Index of the first token after a leading Python interpreter path, or
    None when argv does not start with one."""
    if not tokens:
        return None
    if _is_interpreter(tokens[0].rsplit("/", 1)[-1]):
        return 1
    # An interpreter path with spaces (a venv under "My Projects").
    if not tokens[0].startswith("/"):
        return None
    for end in range(2, min(len(tokens), _MAX_PATH_TOKENS) + 1):
        candidate = " ".join(tokens[:end])
        if _is_interpreter(candidate.rsplit("/", 1)[-1]) and os.path.isfile(candidate):
            return end
    return None


def session_process_basenames(session) -> Sequence[str]:
    """Process basenames to look for under an agent's pane."""
    from .backends import get_backend
    return get_backend(getattr(session, "backend", None)).process_basenames


def session_process_argv_markers(session) -> Sequence[str]:
    """argv substrings that identify an agent's process (see find_agent_process)."""
    from .backends import get_backend
    backend = get_backend(getattr(session, "backend", None))
    return tuple(backend.process_argv_markers)


def gather_data_findings(
    session: Session,
    live_stats: Optional["AgentSessionStats"] = None,
    *,
    daemon_running: bool = True,
    now: Optional[datetime] = None,
    stale_threshold_seconds: float = STALE_ACTIVITY_SECONDS,
) -> List[Finding]:
    """Return data-quality concerns for one agent.

    These checks catch "the monitor isn't wiring data through" bugs that
    a clean hook verdict alone would miss — e.g. a zeroed token count
    despite visible interactions, an orphaned active_agent_session_id,
    or a dead monitor daemon starving all agents at once.

    Checks are self-gating: the function is safe to call on any session
    (including ones with no live_stats); conditions that require data
    simply don't fire when the data is absent.
    """
    findings: List[Finding] = []
    now_dt = now or datetime.now()

    if not daemon_running:
        findings.append(Finding(
            code=FINDING_DAEMON_DOWN,
            severity=SEVERITY_ERROR,
            message=(
                f"monitor daemon not running for tmux session "
                f"'{session.tmux_session}' — stats won't update"
            ),
        ))

    active = session.active_agent_session_id
    if active and active not in session.agent_session_ids:
        findings.append(Finding(
            code=FINDING_SID_ORPHAN,
            severity=SEVERITY_WARNING,
            message=(
                f"active_agent_session_id {active[:8]}… not in tracked "
                f"agent_session_ids — context window may be miscalculated"
            ),
        ))

    # Token/context/cost checks assume the backend writes readable
    # transcripts; without them "0" means unknown, not broken.
    from .backends import BackendCapability, session_supports
    has_transcripts = session_supports(session, BackendCapability.TRANSCRIPT_STATS)

    if live_stats is not None and has_transcripts:
        if live_stats.interaction_count >= 2 and live_stats.total_tokens == 0:
            findings.append(Finding(
                code=FINDING_TOKENS_ZERO,
                severity=SEVERITY_WARNING,
                message=(
                    f"{live_stats.interaction_count} interactions but "
                    f"0 total tokens — token parser may be broken"
                ),
            ))
        if live_stats.total_tokens > 0 and live_stats.current_context_tokens == 0:
            findings.append(Finding(
                code=FINDING_CONTEXT_ZERO,
                severity=SEVERITY_WARNING,
                message=(
                    f"{live_stats.total_tokens} tokens used but "
                    f"current_context_tokens is 0"
                ),
            ))
        if live_stats.total_tokens > 1000 and session.stats.estimated_cost_usd == 0:
            findings.append(Finding(
                code=FINDING_COST_ZERO,
                severity=SEVERITY_WARNING,
                message=(
                    f"{live_stats.total_tokens} tokens used but "
                    f"estimated_cost is $0.00 — cost tracker may be stuck"
                ),
            ))

    # Only an agent the daemon says is working: one waiting at its prompt
    # (or at rest) has no hooks to fire, however long it sits there
    if (
        session.status == "running"
        and session.stats.current_state in WORKING_STATES
        and session.stats.last_activity
        and not session.is_asleep
    ):
        try:
            last = from_iso(session.stats.last_activity)
            age = (now_dt - last).total_seconds()
            if age > stale_threshold_seconds:
                findings.append(Finding(
                    code=FINDING_STALE_ACTIVITY,
                    severity=SEVERITY_WARNING,
                    message=(
                        f"last_activity {int(age / 60)} min ago — "
                        f"hooks may not be firing"
                    ),
                ))
        except (ValueError, TypeError):
            pass

    if session.status == "running" and session.oversight_deadline:
        try:
            deadline = from_iso(session.oversight_deadline)
            overdue = (now_dt - deadline).total_seconds()
            if overdue > 0:
                findings.append(Finding(
                    code=FINDING_OVERSIGHT_OVERDUE,
                    severity=SEVERITY_WARNING,
                    message=(
                        f"oversight_deadline passed {int(overdue / 60)} min "
                        f"ago but status is still 'running'"
                    ),
                ))
        except (ValueError, TypeError):
            pass

    # An asleep agent whose hook-derived state says it's still active is a
    # desync bug: either the sleep flag was set without quiescing the agent,
    # or a hook fired without clearing the flag. Either way, treat as error
    # since it can cause the agent to keep spending while reported "asleep".
    if session.is_asleep and session.stats.current_state in ACTIVE_STATES:
        findings.append(Finding(
            code=FINDING_SLEEP_BUT_ACTIVE,
            severity=SEVERITY_ERROR,
            message=(
                f"marked asleep but current_state is "
                f"'{session.stats.current_state}' — a sleeping agent "
                f"should not be active"
            ),
        ))

    if (
        session.heartbeat_enabled
        and not session.heartbeat_paused
        and not session.is_asleep
        and session.status == "running"
        and session.last_heartbeat_time
        and session.heartbeat_frequency_seconds > 0
    ):
        try:
            last_hb = from_iso(session.last_heartbeat_time)
            overdue_by = (
                (now_dt - last_hb).total_seconds()
                - session.heartbeat_frequency_seconds
            )
            # 2× cadence guards against one-cycle slop from scheduling jitter.
            if overdue_by > session.heartbeat_frequency_seconds:
                findings.append(Finding(
                    code=FINDING_HEARTBEAT_OVERDUE,
                    severity=SEVERITY_WARNING,
                    message=(
                        f"heartbeat overdue by {int(overdue_by / 60)} min "
                        f"(cadence {session.heartbeat_frequency_seconds}s)"
                    ),
                ))
        except (ValueError, TypeError):
            pass

    if (
        session.cost_budget_usd > 0
        and session.stats.estimated_cost_usd > session.cost_budget_usd
        and session.status == "running"
    ):
        findings.append(Finding(
            code=FINDING_BUDGET_EXCEEDED,
            severity=SEVERITY_ERROR,
            message=(
                f"cost ${session.stats.estimated_cost_usd:.2f} exceeds "
                f"budget ${session.cost_budget_usd:.2f} but agent is still running"
            ),
        ))

    # agent_session_ids should accumulate one sid per Claude Code session
    # owned by this agent. If we see interactions via directory+timestamp
    # fallback matching but none are tracked, the SessionStart hook likely
    # never wired this agent to its sid — context window calc is then wrong.
    if (
        live_stats is not None
        and live_stats.interaction_count > 0
        and not session.agent_session_ids
        and session.status == "running"
    ):
        findings.append(Finding(
            code=FINDING_SIDS_EMPTY,
            severity=SEVERITY_WARNING,
            message=(
                f"{live_stats.interaction_count} interactions detected but "
                f"agent_session_ids is empty — falling back to directory matching"
            ),
        ))

    if (
        live_stats is not None
        and session.model
        and getattr(live_stats, "model", None)
        and session.model.lower() not in live_stats.model.lower()
    ):
        findings.append(Finding(
            code=FINDING_MODEL_DRIFT,
            severity=SEVERITY_WARNING,
            message=(
                f"launched with model '{session.model}' but Claude Code "
                f"session reports '{live_stats.model}'"
            ),
        ))

    # An unknown model is priced at $0, so a cost budget on it never trips
    from .pricing import is_priced

    model = (getattr(live_stats, "model", None) if live_stats is not None else None) \
        or getattr(session, "transcript_model", None) or session.model
    if getattr(session, "cost_budget_usd", 0) and model and not is_priced(model):
        findings.append(Finding(
            code=FINDING_UNPRICED_BUDGET,
            severity=SEVERITY_WARNING,
            message=(
                f"has a ${session.cost_budget_usd:.2f} budget but model '{model}' "
                f"has no known price: its cost reads $0, so the budget can't trip"
            ),
        ))

    findings.extend(spend_findings(session, live_stats))
    findings.extend(conversation_findings(session, now_dt))
    return findings


def conversation_findings(session: Session, now: datetime) -> List[Finding]:
    """A conversation overcode never saw ran in the agent's name in the last day
    (``conversation_warning``): resumed into and adopted, another agent's, or
    one it could not place and ignored."""
    from . import conversation_warning
    from .paths import agent_path

    tmux_session = getattr(session, "tmux_session", None)
    if not tmux_session:
        return []
    try:
        import json

        path = agent_path(tmux_session, session.id, session.name, "hook_state")
        hook_state = json.loads(path.read_text())
    except (OSError, ValueError, KeyError):
        return []
    warning = conversation_warning.current(hook_state, now.timestamp(),
                                           within=conversation_warning.DOCTOR_SECONDS)
    if warning is None:
        return []
    at = datetime.fromtimestamp(float(warning["at"])).strftime("%H:%M")
    return [Finding(code=FINDING_CONVERSATION, severity=SEVERITY_WARNING,
                    message=f"{conversation_warning.text(warning)} (at {at})")]


def spend_findings(session: Session, live_stats) -> List[Finding]:
    """Cost checks of one agent (cost model 0.6.1): a Claude model priced by a
    family row (no price-table row of its own), and spend that drifts from
    Claude Code's own ``cost-state`` (``cost_check``)."""
    from .pricing import priced_by_family

    reads = getattr(live_stats, "per_conversation", None) if live_stats is not None else None
    if not isinstance(reads, dict) or not reads:
        return []
    findings: List[Finding] = []
    guessed = sorted({r.get("model") for r in reads.values()
                      if isinstance(r, dict) and priced_by_family(r.get("model"))})
    for model in guessed:
        findings.append(Finding(
            code=FINDING_PRICE_GUESS,
            severity=SEVERITY_WARNING,
            message=(f"model '{model}' has no price-table row: priced by a family row, "
                     f"which may be wrong for it (overcode models lookup {model})"),
        ))
    if getattr(session, "backend", "claude-code") != "claude-code":
        return findings
    try:
        from .cost_check import drift_messages, spend_drift
        from .settings import get_model_pricing, get_user_config

        config = get_user_config()
        drifts = spend_drift(
            session, reads, lambda model: get_model_pricing(model, config).per_million())
    except Exception:
        return findings
    for message in drift_messages(drifts):
        findings.append(Finding(code=FINDING_SPEND_DRIFT, severity=SEVERITY_WARNING,
                                message=message))
    return findings


def inspect_agent(
    session: Session,
    pane_pid: Optional[int],
    children: Dict[int, List[int]],
    argv_by_pid: Dict[int, str],
    *,
    live_stats: Optional["AgentSessionStats"] = None,
    daemon_running: bool = True,
    now: Optional[datetime] = None,
) -> AgentHealth:
    """Diagnose one agent's claude process for --settings health.

    `pane_pid` is the PID of the tmux pane's shell process, or None if the
    window is gone. `children`/`argv_by_pid` come from a single
    `snapshot_process_table()` call so that inspecting N agents does not
    spawn N*M subprocesses.

    `live_stats` and `daemon_running` feed the data-quality checks
    (zero tokens, empty context, dead monitor, etc.). Both are optional
    so call sites that only want the hook verdict can omit them.
    """
    base = dict(
        name=session.name,
        session_id=session.id,
        tmux_window=session.tmux_window,
        launcher_version=session.launcher_version or "",
    )

    if getattr(session, "is_remote", False):
        return AgentHealth(
            **base,
            claude_pid=None,
            claude_argv="",
            verdict=VERDICT_REMOTE,
            details="remote agent — cannot inspect locally",
        )

    findings = gather_data_findings(
        session, live_stats, daemon_running=daemon_running, now=now,
    )

    if pane_pid is None:
        return AgentHealth(
            **base,
            claude_pid=None,
            claude_argv="",
            verdict=VERDICT_WINDOW_GONE,
            details="tmux window no longer exists",
            data_findings=findings,
        )

    claude_pid, argv = find_agent_process(
        pane_pid, children, argv_by_pid, session_process_basenames(session),
        session_process_argv_markers(session),
    )
    if claude_pid is None:
        return AgentHealth(
            **base,
            claude_pid=None,
            claude_argv="",
            verdict=VERDICT_NO_CLAUDE,
            details=(
                f"no {session_process_basenames(session)[0]} process under pane "
                "— agent may have exited"
            ),
            data_findings=findings,
        )

    # Each backend answers "was observability wired into this process?" its
    # own way — Claude Code inspects --settings; opencode's telemetry plugin
    # leaves no trace on the command line, so it gets a second look with the
    # session (and therefore its project directory) in hand.
    from .backends import get_backend, session_backend_name
    backend_name = session_backend_name(session)
    backend = get_backend(backend_name)
    verdict, details = backend.health_verdict(argv)
    try:
        verdict, details = backend.refine_health_verdict(session, verdict, details)
    except Exception:
        pass

    # A "missing" telemetry footprint is expected, not broken, when the
    # user turned this backend's telemetry off in config.yaml — say so
    # instead of implying the launch is unhealthy (claude-code is exempt
    # from the knob, so it never lands here).
    if verdict == VERDICT_MISSING_SETTINGS:
        from .config import get_backend_telemetry_enabled
        if not get_backend_telemetry_enabled(backend_name):
            verdict = VERDICT_TELEMETRY_DISABLED
            details = (
                f"telemetry disabled by config (backend_telemetry.{backend_name}: "
                "off) — status falls back to pane polling, this is expected"
            )

    return AgentHealth(
        **base,
        claude_pid=claude_pid,
        claude_argv=argv,
        verdict=verdict,
        details=details,
        data_findings=findings,
    )


def _dir_usage(path, *, depth: int = 0) -> tuple[int, int]:
    """(entries, bytes) of a directory: one scandir, plus one per subdirectory if ``depth``."""
    count = size = 0
    try:
        entries = list(os.scandir(path))
    except OSError:
        return 0, 0
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                count += 1
                if depth:
                    size += _dir_usage(entry.path, depth=depth - 1)[1]
            else:
                count += 1
                size += entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
    return count, size


# agents/ holding more than this many directories beyond the live agents
# (and more than twice their number) is worth a warning: the orphan sweep
# or archiving is not keeping up
AGENT_DIRS_SLACK = 50


def storage_report(tmux_session: str, session_manager) -> dict:
    """Where a tmux session's agent storage stands (``overcode doctor``).

    Counts and bytes of the live agents' directories (``agents/``), the
    day bundles, the archive and the ledger, the layout version, the
    name-keyed files still to migrate, and orphan directories (no live
    record). One scandir per directory: the size of the live fleet, plus
    one per day, month and agent.
    """
    from .layout_migration import layout_version, legacy_files
    from .paths import agent_dir, agents_dir, bundles_dir

    sessions = [s for s in session_manager.list_sessions() if s.tmux_session == tmux_session]
    live = {s.id for s in sessions}
    # Live agents launched before the upgrade: their hooks still write the
    # name-keyed files, which move when the agent is next launched
    prior = {s.name for s in sessions if not agent_dir(tmux_session, s.id).is_dir()}
    legacy = set(legacy_files(tmux_session))
    try:
        agent_ids = [e.name for e in os.scandir(agents_dir(tmux_session)) if e.is_dir()]
    except OSError:
        agent_ids = []
    _, agent_bytes = _dir_usage(agents_dir(tmux_session), depth=1)
    bundles, bundle_bytes = _dir_usage(bundles_dir(tmux_session))
    archive_files, archive_bytes = _dir_usage(session_manager.archive_dir)
    ledger_files, ledger_bytes = _dir_usage(session_manager.ledger.dir)
    return {
        "live": len(live),
        "agent_dirs": len(agent_ids),
        "agent_bytes": agent_bytes,
        "orphans": sum(1 for sid in agent_ids if sid not in live),
        "bundles": bundles,
        "bundle_bytes": bundle_bytes,
        "archive_files": archive_files,
        "archive_bytes": archive_bytes,
        "ledger_files": ledger_files,
        "ledger_bytes": ledger_bytes,
        "layout": layout_version(tmux_session),
        "legacy_names": len(legacy - prior),
        "legacy_live": len(legacy & prior),
    }


def pricing_config_findings(config: dict) -> List[str]:
    """config.yaml's pricing, globally: a ``model_pricing:`` row that does not
    say whether it is a list or a net rate while a bedrock discount is set.

    Before 0.6.1 the discount applied on top of every row, and the docs
    told users to put net rates there; now a row is a list price unless it
    says ``net: true``, so an unmarked net row is discounted twice.
    """
    if not isinstance(config, dict):
        return []
    bedrock = config.get("bedrock")
    rows = config.get("model_pricing")
    if not isinstance(bedrock, dict) or not isinstance(rows, dict):
        return []
    discounted = bedrock.get("discount") or bedrock.get("model_discount")
    unmarked = sorted(str(key) for key, row in rows.items()
                      if isinstance(row, dict) and "net" not in row)
    if not discounted or not unmarked:
        return []
    return [f"model_pricing {', '.join(unmarked)}: Bedrock agents get the bedrock discount "
            f"on top of these rates; mark each net: true (a rate you already pay) or "
            f"net: false (a list price)"]


# The quota model's prediction may fall short of the observed weekly figure
# (usage outside overcode is unattributed) but should not exceed it by more
# than this many points, or this share of the observed figure
QUOTA_DRIFT_PP = 2.0
QUOTA_DRIFT_SHARE = 0.2
QUOTA_RMSE_PP = 1.5
QUOTA_STALE_FIT_SECONDS = 2 * 86400


def quota_findings(status: Optional[dict], now: float) -> List[str]:
    """Warnings about the subscription quota model (``quota_engine.quota_status``).

    - drift: the model predicts more of the weekly quota for overcode's
      agents than the account used in all (the weights are too high);
    - a poor fit (RMSE past ``QUOTA_RMSE_PP``, or under half the polls
      inside their whole-percent cell);
    - a fit older than two days while readings keep arriving (the engine
      is not refitting).
    """
    if not status or status.get("latest") is None:
        return []
    findings = []
    model = status["model"]
    observed, attributed = status.get("observed"), status.get("attributed") or 0.0
    if isinstance(observed, (int, float)):
        excess = attributed - observed
        if excess > max(QUOTA_DRIFT_PP, QUOTA_DRIFT_SHARE * observed):
            findings.append(
                f"quota model: overcode's agents are predicted at {attributed:.2f}pp of the "
                f"weekly quota this week but the account shows {observed:.0f}% in all; the "
                f"weights are too high (overcode usage model --refit; check quota.plan)")
    if model.fitted:
        if (model.rmse_pp or 0) > QUOTA_RMSE_PP or (model.coverage is not None and model.coverage < 0.5):
            findings.append(
                f"quota model: poor fit (RMSE {model.rmse_pp}pp, "
                f"{(model.coverage or 0):.0%} of polls in their cell): usage outside overcode, or "
                f"a limit change (quota.breaks)")
        last = (status["latest"] or {}).get("t")
        if (isinstance(last, (int, float)) and model.fitted_at
                and last - model.fitted_at > QUOTA_STALE_FIT_SECONDS):
            findings.append("quota model: last fitted "
                            f"{(now - model.fitted_at) / 86400:.0f} days ago though readings "
                            "keep arriving; is the monitor daemon running?")
    return findings


def billing_findings(session_manager) -> List[str]:
    """Billing codes the registry cannot account for (``codes``).

    A live agent whose code id is not in the registry (its spend reports
    under a bare id), and code strings in id-less ledger rows that no code
    maps (they report as a code of their own until the migration, run by
    the daemon, takes them in). Reads every ledger month.
    """
    codes = session_manager.ledger.codes
    findings = []
    unknown = sorted(s.name for s in session_manager.list_sessions()
                     if s.billing_code_id and codes.get(s.billing_code_id) is None)
    if unknown:
        findings.append(f"{len(unknown)} agent(s) bill to a code missing from ledger/codes.json: "
                        f"{', '.join(unknown[:5])}{' …' if len(unknown) > 5 else ''}")
    legacy = codes.load()["legacy"]
    unmapped = sorted({row["billing_code"] for row in session_manager.ledger.iter_rows()
                       if not row.get("code") and isinstance(row.get("billing_code"), str)
                       and row["billing_code"] not in legacy})
    if unmapped:
        findings.append(f"{len(unmapped)} ledger code string(s) with no billing code: "
                        f"{', '.join(unmapped[:5])}{' …' if len(unmapped) > 5 else ''} "
                        "(the monitor daemon's storage migration maps them)")
    return findings


def gateway_findings() -> List[str]:
    """The spend gateway and its secrets: modes too open, config warnings, a gateway down.

    Never prints a secret: only paths, modes and sources.
    """
    from . import secrets_store
    from .config import get_gateway_config

    findings = [f"secrets: {p}" for p in secrets_store.permission_problems()]
    cfg = get_gateway_config()
    if not cfg:
        return findings
    findings += [f"billing.gateway: {w}" for w in cfg.get("warnings") or []]
    if cfg["mode"] != "local":
        return findings
    from .gateway_server import (UpstreamError, default_state_dir, read_serve_info,
                                 resolve_upstream_key, serve_lock_held)
    from .gateway_supervisor import read_info

    ucfg = cfg["upstream"]
    if ucfg["auth"] != "none":
        try:
            key, _ = resolve_upstream_key(ucfg)
            if not key:
                findings.append(f"spend gateway: upstream auth '{ucfg['auth']}' has no key "
                                "(overcode gateway setup --key-file … or --key-from-env …)")
        except (secrets_store.SecretError, UpstreamError) as e:
            findings.append(f"spend gateway: {e}")
    if ucfg.get("key_file"):
        try:
            mode = os.stat(ucfg["key_file"]).st_mode & 0o777
            if mode & 0o007:
                findings.append(f"spend gateway: key file {ucfg['key_file']} is world-readable "
                                f"(mode {mode:o})")
        except OSError:
            pass
    if ucfg.get("ca_bundle") and not os.path.isfile(ucfg["ca_bundle"]):
        findings.append(f"spend gateway: CA bundle {ucfg['ca_bundle']} does not exist")
    state_dir = default_state_dir()
    if not serve_lock_held(state_dir):
        last = (read_info(state_dir) or {}).get("last_exit") or {}
        findings.append("spend gateway is down (billing.gateway: local): the monitor daemon "
                        "starts it; overcode gateway status says why it stopped"
                        + (f" (last exit code {last.get('code')}: {last.get('log')})"
                           if last else ""))
    else:
        info = read_serve_info(state_dir) or {}
        if info.get("port") and info.get("port") != cfg["port"]:
            findings.append(f"spend gateway serves port {info['port']} but config says "
                            f"{cfg['port']}: it restarts on the daemon's next tick")
    return findings


def storage_findings(report: dict, *, terminated_grace_seconds: float = 0.0) -> List[str]:
    """Warnings about a ``storage_report``: agents/ far above the live count, and why."""
    findings = []
    live, dirs = report["live"], report["agent_dirs"]
    if dirs > max(2 * live, live + AGENT_DIRS_SLACK):
        why = ("archiving is off (session_archive.terminated_grace_seconds < 0), so nothing "
               "bounds it" if terminated_grace_seconds < 0 else
               "the hourly orphan sweep (and `overcode cleanup`) packs and removes them")
        findings.append(f"agents/ holds {dirs} directories for {live} live agents "
                        f"({report['orphans']} orphaned): {why}")
    elif terminated_grace_seconds < 0:
        findings.append("archiving is off (session_archive.terminated_grace_seconds < 0): "
                        "sessions.json and agents/ grow with every agent ever launched")
    if report["legacy_names"] and report["layout"] != "2":
        findings.append(f"{report['legacy_names']} finished agents' files are still in the "
                        "pre-0.6 layout; the monitor daemon packs them a batch at a time")
    return findings


def storage_notes(report: dict) -> List[str]:
    """What a ``storage_report`` says that is fine but worth knowing."""
    notes = []
    if report.get("legacy_live"):
        n = report["legacy_live"]
        notes.append(f"{n} live agent{'s' if n != 1 else ''} launched before the upgrade "
                     "keep the pre-0.6 file layout until relaunched")
    return notes



def snapshot_process_table() -> tuple[Dict[int, List[int]], Dict[int, str]]:
    """Public wrapper used by the CLI — snapshot once, index once."""
    rows = _snapshot_process_table()
    return _build_child_index(rows)
