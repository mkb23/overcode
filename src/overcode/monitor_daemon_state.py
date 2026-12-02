"""
Monitor Daemon state management.

This module defines the official interface between the Monitor Daemon
and its consumers (TUI, Supervisor Daemon).

The Monitor Daemon is the single source of truth for:
- Agent status detection
- Time tracking (green_time_seconds, non_green_time_seconds)
- Agent stats (tokens, interactions)
- User presence state
"""

import json
import logging
import os
import tempfile
import threading
import time
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .status_constants import is_green_status

from .settings import (
    DAEMON,
    get_monitor_daemon_state_path,
)
from .stat_gate import FileSignature, StatGatedCache

logger = logging.getLogger(__name__)

# One parse cache per state-file path, shared by every consumer in this
# process (audit R4): the TUI loads the file from its 4 Hz fast path, its
# 1 Hz status bar and its 10 s refresh while the daemon rewrites it once a
# tick, so the parse rate should follow the write rate. See
# :mod:`overcode.stat_gate` for the gate and its aliasing contract.
_LOAD_CACHES: Dict[str, StatGatedCache] = {}
_LOAD_CACHES_LOCK = threading.Lock()


def _load_cache_for(path: Path) -> StatGatedCache:
    key = str(path)
    with _LOAD_CACHES_LOCK:
        cache = _LOAD_CACHES.get(key)
        if cache is None:
            cache = _LOAD_CACHES[key] = StatGatedCache()
        return cache


def reset_load_cache() -> None:
    """Forget every remembered parse; the next ``load`` of each path re-reads.

    For tests and benchmarks that want a cold load on purpose — production
    code never needs it, the file's stat signature drives invalidation.
    """
    with _LOAD_CACHES_LOCK:
        _LOAD_CACHES.clear()


@dataclass
class SessionDaemonState:
    """Per-session state published by Monitor Daemon.

    This is the authoritative source for session metrics.
    The TUI and Supervisor Daemon should read from here,
    not from the agent CLI's own files directly.
    """

    # Session identity
    session_id: str = ""
    name: str = ""
    tmux_window: str = ""
    # What the row is (agent-observability-0.6.1 §3.1): "agent" for an
    # overcode agent or child; "claude_bg" for a Claude background session
    # the engine adopted (claude_bg.py), published to views only, never to
    # the state file.
    kind: str = "agent"
    # A "claude_bg" row's identity and attribution: {"id": short id the
    # claude CLI takes, "session_id", "parent_id": the fleet agent it is
    # nested under, "via": "hooks" | "conversation" | "directory", "cwd"}.
    claude_bg: Optional[dict] = None

    # Status (from the status detector)
    current_status: str = "unknown"  # running, waiting_user, waiting_approval, waiting_heartbeat, terminated
    current_activity: str = ""
    status_since: Optional[str] = None  # ISO timestamp

    # Time tracking (authoritative - only Monitor Daemon updates these)
    green_time_seconds: float = 0.0
    non_green_time_seconds: float = 0.0
    sleep_time_seconds: float = 0.0

    # Agent stats (synced through the backend's StatsReader)
    interaction_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0
    estimated_cost_usd: float = 0.0
    estimated_energy_j: float = 0.0  # see energy.py (#522)
    median_work_time: float = 0.0
    current_context_tokens: int = 0  # Current context window usage

    # Session metadata
    repo_name: Optional[str] = None
    branch: Optional[str] = None
    # Linked git worktree (#544; git_context.WORKTREE_KEYS), None in a main checkout
    worktree: Optional[dict] = None
    standing_instructions: str = ""
    standing_orders_complete: bool = False
    steers_count: int = 0

    # Additional session info (for sister parity with TUI)
    start_time: Optional[str] = None  # ISO timestamp when session started
    permissiveness_mode: str = "normal"  # normal, permissive, bypass
    start_directory: Optional[str] = None  # For git diff stats
    is_asleep: bool = False  # Agent is paused and excluded from stats (#70)
    asleep_auto: bool = False  # the engine put it to sleep (idle.sleep_after); wakes by itself
    enhanced_context_enabled: bool = False  # Per-agent enhanced context toggle

    # Agent priority value (#61)
    agent_value: int = 1000  # Default 1000, higher = more important

    # Activity summaries (from SummarizerComponent)
    # Short: current activity - what's happening right now (~50 chars)
    activity_summary: str = ""
    activity_summary_updated: Optional[str] = None  # ISO timestamp
    # Context: wider context - what's being worked on overall (~80 chars)
    activity_summary_context: str = ""
    activity_summary_context_updated: Optional[str] = None  # ISO timestamp

    # Heartbeat state (#171)
    heartbeat_enabled: bool = False
    heartbeat_frequency_seconds: int = 300
    heartbeat_paused: bool = False
    last_heartbeat_time: Optional[str] = None
    next_heartbeat_due: Optional[str] = None  # Computed
    running_from_heartbeat: bool = False  # True if agent started running from heartbeat
    waiting_for_heartbeat: bool = False  # True if waiting but heartbeat will auto-resume

    # Cost budget (#173)
    cost_budget_usd: float = 0.0  # 0 = unlimited
    budget_exceeded: bool = False  # True when charged cost (own + evals) >= budget
    # Spend outside its conversation that it is charged for: the evals and
    # sims it ran (external_spend; gateway-metered or recorded). Not inside
    # estimated_cost_usd; the budget counts both. Holds still between syncs.
    external_cost_usd: float = 0.0
    # Its split (ext_spend_view): by category, its subagents' sub-tokens vs
    # its own token (direct), and who probably spent the direct part
    external_by_category: Dict[str, float] = field(default_factory=dict)
    external_subs_usd: float = 0.0
    external_direct_usd: float = 0.0
    external_direct_hint: Optional[str] = None
    subtree_cost_usd: float = 0.0  # self + all descendants, evals included (0 = leaf)
    # The trip counter (trip.trip_view): spend since the agent's trip was
    # reset, {"reset_at", TRIP_FIELDS..., "pp7d"?}; None if never reset.
    # Rows show it; the totals above keep counting (budgets use them).
    trip: Optional[dict] = None
    # SUB$ on trips: the subtree's $ as its rows show it; None when no
    # member was reset (SUB$ is then subtree_cost_usd)
    subtree_trip_cost_usd: Optional[float] = None

    # Agent hierarchy (#244)
    parent_name: Optional[str] = None  # Name of parent agent (None = root)
    depth: int = 0  # Computed by daemon each cycle
    children_count: int = 0  # Computed by daemon each cycle

    # Model and provider
    model: Optional[str] = None  # Model (e.g. "sonnet", "openai/gpt-4o-mini")
    effort: Optional[str] = None  # Reasoning effort, e.g. "high" (#497)
    provider: str = "web"  # API provider: "web" or "bedrock"
    backend: str = "claude-code"  # Agent CLI backend (see overcode.backends)
    # Serialized BackendCapability member names for ``backend``. Published so
    # a sister's TUI can gate actions (fork, skills, sandbox…) on what the
    # *remote* backend can do, even for a backend it doesn't have locally.
    # Empty means "not reported" — consumers fall back to claude-code-full,
    # which is what pre-Phase-6 sisters effectively were.
    backend_capabilities: List[str] = field(default_factory=list)

    # User-applied tags for grouping/filtering (#356).
    tags: List[str] = field(default_factory=list)

    # Multi-repo focal subdir (#170). When non-empty, git_diff / branch /
    # repo_name reads should sample ``start_directory/focal_repo_subdir``
    # rather than ``start_directory`` directly.
    focal_repo_subdir: Optional[str] = None

    # Last user command (from history.jsonl)
    last_command: Optional[str] = None
    # Open PR for the agent's branch (transcript pr-link or pane, #489)
    pr_number: Optional[int] = None

    # Oversight system
    oversight_policy: str = "wait"
    oversight_timeout_seconds: float = 0.0
    oversight_deadline: Optional[str] = None
    # A child's task outcome, the ``l`` result mode (child_lifecycle.task_result):
    # "unreported" | "success" | "failure" | "timeout", None while it works
    # or for a top-level agent; task_reason is the report's full reason
    task_result: Optional[str] = None
    task_reason: str = ""
    # A parent's children by state, for the 👶 column: {"working",
    # "unreported", "success", "failure"} counts (a timeout is a failure).
    # None for an agent without children.
    children_rollup: Optional[dict] = None
    # Work a Claude agent delegated inside its session (subagents, forks,
    # workflows, teammates), for the 👥 column (swarm.rollup): {"total",
    # "running", "waiting", "idle", "ok", "failed", "workflows",
    # "workflows_running"} counts. None for an agent that never delegated.
    swarm_rollup: Optional[dict] = None
    # Its background shells, classified (#515, background_shells.survey):
    # [{"id", "kind": batch|watcher|service, "command", "since", "description"?,
    # "pid"?, "target"?, "target_state"?, "stuck_since"?}], oldest first.
    # None when it has none. Holds still between ticks.
    background_shells: Optional[list] = None
    # What it has spinning (#555, status_history.spin_units): itself when
    # green, plus its running subagents and batch background shells. The
    # status bar's Spin sums it; the history row records it for the mean.
    # None from an engine older than #555 (spin_of falls back to green).
    spin_units: Optional[int] = None
    # What that delegated work cost: the subagents' share of
    # estimated_cost_usd (already inside it), for the $ hover's split.
    # None when nothing was delegated or it cost nothing yet.
    subagent_cost_usd: Optional[float] = None
    # Its Claude Code Workflow runs' progress (#498, workflow_progress):
    # every running run and the newest finished ones, oldest first, each
    # {"name", "status", "started_at", "ended_at", "started", "done",
    # "failed", "phase", "phase_index", "phase_count", "phases": [{"title",
    # "started", "done", "failed"}], "source"}. Counts and absolute times
    # only. None for an agent that never ran a workflow.
    workflow_progress: Optional[list] = None
    # The weft tasks it holds a live claim on (weft_claims.WeftClaims), oldest
    # first, each {"task", "title", "status", "since", "until", "actor",
    # "project"}; "until" is when the lease lapses (absolute, so a held
    # claim publishes nothing until it is renewed). None if it holds none.
    weft_claims: Optional[list] = None

    # Skills (#252)
    available_skills: List[str] = field(default_factory=list)  # All skills in ~/.claude/skills
    loaded_skills: List[str] = field(default_factory=list)     # Skills currently loaded by Claude

    # Wrapper/sandbox badges (#437, #451)
    wrapper: Optional[str] = None          # Wrapper script path, or None
    sandbox_enabled: Optional[bool] = None  # /sandbox live state, None = unknown
    skill_profile: Optional[str] = None    # Skill profile applied at launch (#499)
    # The name of the code the ledger bills new spend to
    # (ledger.billing_name_of). Changes on `overcode rebill` and when the
    # code is renamed or merged (`overcode billing rename`).
    billing_code: Optional[str] = None

    # Resource usage (summed across the agent process tree)
    cpu_percent: float = 0.0
    rss_bytes: int = 0

    # The engine's colour model (#507, docs/design/engine-0.6.md). The live
    # colour is this tick's; the episode is the recorded one (blips merged
    # at G), which timers, history and the bell use. Times are epoch
    # seconds. status_detail is the 4-colour detail with its badges; a
    # badge's countdown is published as eta_at (epoch) so it doesn't change
    # every tick.
    # Git working-tree stats for the agent's (focal) directory, refreshed
    # every GIT_SYNC_SECONDS while attended: [files, insertions, deletions]
    # and the untracked-file count. None until first read.
    git_diff: Optional[list] = None
    git_untracked: Optional[int] = None
    # Burn over each window a view asked for, keyed by window hours as a
    # string: {"1.0": {"input_tokens", "output_tokens", ..., "cost_usd",
    # "energy_j"}}. Computed only while attended.
    burn: Optional[dict] = None
    # Subscription quota (cost model Phase B, quota_engine): {"pp7d": its
    # predicted points of the weekly quota this week, "w7": the account's
    # observed %, "conf": the model's
    # confidence}. None for an agent off the subscription (API key,
    # Bedrock, another backend) or before the first usage reading.
    quota: Optional[dict] = None
    live_colour: Optional[str] = None
    live_since: Optional[float] = None
    episode_colour: Optional[str] = None
    episode_start: Optional[float] = None
    status_detail: Optional[dict] = None
    # Attention (#507): when the recorded input-needed (red/orange) stretch
    # began, and when the person last visited the agent (epoch seconds). A
    # stretch that began after the visit is "unvisited": the 🔔 highlight.
    input_needed_since: Optional[float] = None
    visited_at: Optional[float] = None
    # When a plain idle began (needs input, nothing pending; epoch seconds),
    # None otherwise: views turn 📥 into 😴 after idle.drowsy_after
    # (idle_stages.py). Holds still while the agent idles.
    idle_since: Optional[float] = None
    # When the hook event behind current_status was written (epoch seconds;
    # None when the pane decided). Holds still between events, so views can
    # tell a status hooks reported a moment ago from one that is hours old.
    last_hook_at: Optional[float] = None
    # The session name Claude still shows (its prompt box, /resume) for an
    # agent renamed since; None once overcode's /rename lands (namer.py).
    # Views mark the name meanwhile.
    cli_title_lag: Optional[str] = None

    # Transcript-derived values the views render beside the token columns
    # (synced with them, every STATS_SYNC_*). stats_available is False for
    # a backend whose reader reports nothing (its columns show "-"), None
    # before the first sync.
    stats_available: Optional[bool] = None
    work_median_seconds: float = 0.0  # median prompt-to-prompt work cycle
    context_window: Optional[int] = None  # the model's window, None if unknown
    file_subagent_count: int = 0  # subagents whose transcripts moved lately (#256)

    # Pane-derived signals (status_patterns.extract_from_pane) from the
    # text the tick's detection read.
    background_bash_count: int = 0
    bash_count_ambiguous: bool = False
    live_subagent_count: int = 0
    in_session_mode: str = ""  # "accept_edits" | "auto" | "plan" | "" (#444)

    # Green / non-green / sleep seconds as of time_base_at (epoch), re-based
    # only when the status changes. Views add the time since, in
    # current_status, so the published values hold still between changes
    # (green_time_seconds etc. grow every tick and are not published).
    time_base: Optional[list] = None
    time_base_at: Optional[float] = None

    def spin_of(self) -> int:
        """Its spin units; 1 if green when the engine published none."""
        if self.spin_units is not None:
            return self.spin_units
        return 1 if is_green_status(self.current_status) else 0

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "SessionDaemonState":
        """Create from dictionary, ignoring unknown keys."""
        fields = {f.name for f in dataclasses.fields(cls)}
        known = {k: v for k, v in data.items() if k in fields}
        return cls(**known)


@dataclass
class MonitorDaemonState:
    """State published by Monitor Daemon for TUI and Supervisor Daemon.

    This is the official interface for reading monitoring data.
    Consumers should use MonitorDaemonState.load() to get current state.
    """

    # Daemon metadata
    pid: int = 0
    status: str = "stopped"  # starting, active, idle, sleeping, stopped
    loop_count: int = 0
    current_interval: int = field(default_factory=lambda: DAEMON.interval_fast)
    last_loop_time: Optional[str] = None  # ISO timestamp
    # last_loop_time in epoch seconds: places the naive stamp in the
    # repeated autumn hour (clock.stamp_epoch); older files lack it
    last_loop_at: Optional[float] = None
    # Tick timing. ``tick_started_at`` is when the tick that produced this
    # state began; ``last_tick_duration_seconds`` is the wall time of the
    # previous complete tick. The loop is tick-then-sleep, so consecutive
    # publishes are ~(tick duration + interval) apart and is_stale() adds the
    # duration to its window: a slow-but-alive daemon is not declared dead.
    tick_started_at: Optional[str] = None  # ISO timestamp
    last_tick_duration_seconds: float = 0.0
    # The last tick's duration when it overran current_interval, else None:
    # what views show as "daemon slow" (the duration itself moves every tick
    # and is not published on engine.sock).
    slow_tick_seconds: Optional[float] = None
    # "attended" (interval_fast) or "unattended" (DAEMON.interval_unattended:
    # no client on the tmux session, no fresh TUI heartbeat, no TUI touching
    # its attended file). current_interval is the number; this is the why.
    interval_mode: str = "attended"
    started_at: Optional[str] = None  # ISO timestamp
    daemon_version: int = 0  # Version of daemon code

    # Session states (one per agent)
    sessions: List[SessionDaemonState] = field(default_factory=list)

    # Presence state
    presence_available: bool = False
    presence_state: Optional[int] = None  # 0=asleep, 1=locked, 2=idle, 3=active, 4=tui_active
    presence_idle_seconds: Optional[float] = None

    # Summary metrics (computed from sessions)
    total_green_time: float = 0.0
    total_non_green_time: float = 0.0
    total_sleep_time: float = 0.0
    green_sessions: int = 0
    non_green_sessions: int = 0

    # Supervisor aggregates (from SupervisorStats + sessions)
    total_supervisions: int = 0      # Sum of steers_count across sessions
    supervisor_launches: int = 0     # Times daemon claude was launched
    supervisor_tokens: int = 0       # Total tokens used by daemon claude

    # Daemon Claude run status (from SupervisorStats)
    supervisor_claude_running: bool = False
    supervisor_claude_started_at: Optional[str] = None  # ISO timestamp
    supervisor_claude_total_run_seconds: float = 0.0   # Cumulative run time

    # Supervisor health (from SupervisorStats)
    supervisor_consecutive_timeouts: int = 0
    supervisor_last_timeout_at: Optional[str] = None

    # Summarizer status
    summarizer_enabled: bool = False
    summarizer_available: bool = False
    summarizer_calls: int = 0
    summarizer_cost_usd: float = 0.0

    # Untracked tmux windows (#344)
    untracked_window_count: int = 0

    # The fleet default detection mode as the daemon resolved it this tick
    # ("hooks" or "polling"; per-agent overrides win over it). Published so
    # views show it without resolving it themselves.
    detection_mode: Optional[str] = None

    # Why the last state-file save failed (None: it succeeded). The views
    # still get every update over engine.sock; this says the file, which
    # the CLI and a restarted view read, is falling behind.
    state_file_error: Optional[str] = None

    # The account's subscription usage, polled by the engine (quota_engine):
    # {"w7", "r7", "w7f", "fetched_at", "src", "plan", "conf",
    # "pp_attributed", "pp_unattributed", "error"}. None without a
    # subscription login, or with quota.enabled off.
    usage: Optional[dict] = None

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "MonitorDaemonState":
        """Create from dictionary."""
        sessions = [
            SessionDaemonState.from_dict(s)
            for s in data.get("sessions", [])
        ]
        fields = {f.name for f in dataclasses.fields(cls)}
        known = {k: v for k, v in data.items() if k in fields and k != "sessions"}
        return cls(sessions=sessions, **known)

    # Fields that change on every tick whether or not anything happened.
    # They are liveness, not news: views learn the engine is alive from its
    # pings, so pushing these would turn every quiet tick into a delta.
    ENGINE_TICK_FIELDS = frozenset({
        "loop_count", "last_loop_time", "last_loop_at", "tick_started_at", "last_tick_duration_seconds",
        # sums of the per-agent accumulators below
        "total_green_time", "total_non_green_time", "total_sleep_time",
    })
    # Per-agent accumulators that grow every tick; views get them as
    # time_base / time_base_at instead.
    ENGINE_TICK_AGENT_FIELDS = frozenset({
        "green_time_seconds", "non_green_time_seconds", "sleep_time_seconds",
    })

    def to_engine_snapshot(self, now: Optional[float] = None):
        """This state as the engine publishes it on engine.sock (0.6.0).

        Agents are keyed by session id with their SessionDaemonState fields;
        fleet fields are everything else except ENGINE_TICK_FIELDS. ``seq``
        is assigned by the server on publish.
        """
        from .engine_protocol import Snapshot

        fleet = {
            k: v for k, v in self.to_dict().items()
            if k != "sessions" and k not in self.ENGINE_TICK_FIELDS
        }
        # Idle seconds grow every tick; when idleness began only changes when
        # the person does something. Views compute the seconds from it.
        idle = fleet.pop("presence_idle_seconds", None)
        # From the tick's own time, so a frozen test clock freezes it too
        now = time.time() if now is None else now
        fleet["presence_idle_since"] = (
            int(now - idle) if isinstance(idle, (int, float)) else None
        )
        skip = self.ENGINE_TICK_AGENT_FIELDS
        agents = {
            s.session_id: {k: v for k, v in s.to_dict().items() if k not in skip}
            for s in self.sessions if s.session_id
        }
        return Snapshot(agents=agents, fleet=fleet)

    def update_summaries(self) -> None:
        """Recompute summary metrics from session data."""
        self.total_green_time = sum(s.green_time_seconds for s in self.sessions)
        self.total_non_green_time = sum(s.non_green_time_seconds for s in self.sessions)
        self.total_sleep_time = sum(s.sleep_time_seconds for s in self.sessions)
        self.green_sessions = sum(1 for s in self.sessions if s.current_status in ("running", "running_heartbeat"))
        self.non_green_sessions = len(self.sessions) - self.green_sessions
        self.total_supervisions = sum(s.steers_count for s in self.sessions)

    def get_session(self, session_id: str) -> Optional[SessionDaemonState]:
        """Get session state by ID."""
        for session in self.sessions:
            if session.session_id == session_id:
                return session
        return None

    def get_session_by_name(self, name: str) -> Optional[SessionDaemonState]:
        """Get session state by its published name (exact, and a tick behind a rename).

        A caller holding the agent's record looks it up by id (``get_session``).
        """
        for session in self.sessions:
            if session.name == name:
                return session
        return None

    def save(self, state_file: Optional[Path] = None) -> None:
        """Save state to file for consumers to read.

        Args:
            state_file: The state file (default: the default tmux session's)
        """
        path = state_file or get_monitor_daemon_state_path(DAEMON.default_tmux_session)
        path.parent.mkdir(parents=True, exist_ok=True)

        # Update summaries before saving
        self.update_summaries()

        # Atomic write: temp file + fsync + rename
        fd, tmp_path = tempfile.mkstemp(dir=path.parent, suffix='.tmp')
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump(self.to_dict(), f, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            Path(tmp_path).rename(path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError as e:
                logger.debug("Failed to clean up temp file %s: %s", tmp_path, e)
            raise

    @classmethod
    def load(cls, state_file: Optional[Path] = None) -> Optional["MonitorDaemonState"]:
        """Load state from file, parsing only when the file changed.

        While the file's ``(st_mtime_ns, st_size, st_ino)`` matches the
        previous load of the same path, every caller in this process gets
        the previous object back for the cost of one ``os.stat``. Treat it
        as a read-only snapshot: the daemon is the only writer, and it
        publishes a whole new file each tick (``save`` is mkstemp + rename).

        Args:
            state_file: Optional path override (for testing)

        Returns:
            MonitorDaemonState if file exists and is valid, None otherwise
        """
        path = state_file or get_monitor_daemon_state_path(DAEMON.default_tmux_session)
        return _load_cache_for(path).get(path, lambda: cls._read_state_file(path))

    @classmethod
    def _read_state_file(
        cls, path: Path
    ) -> Tuple[Optional[FileSignature], Optional["MonitorDaemonState"]]:
        """Parse ``path`` now — uncached — with the fstat signature of the bytes read.

        The signature is ``None`` only when there is no file to sign, so a
        missing file is never remembered; a corrupt file is remembered as
        ``None`` until it changes, rather than re-parsed on every call.
        """
        try:
            f = open(path)
        except (FileNotFoundError, NotADirectoryError):
            return None, None
        with f:
            sig = FileSignature.of(os.fstat(f.fileno()))
            try:
                return sig, cls.from_dict(json.load(f))
            except (json.JSONDecodeError, KeyError, ValueError, TypeError):
                return sig, None

    def expected_publish_gap(self) -> float:
        """Seconds between consecutive publishes if the daemon is healthy.

        The daemon runs a tick, publishes near its end, then sleeps
        ``current_interval``; so the gap is the tick's own duration plus the
        interval. Before ``last_tick_duration_seconds`` was published the
        duration was assumed to be zero, and any tick slower than the
        caller's buffer (5 s in the TUI fast path) flipped consumers into
        "daemon dead" mode — at 50 agents that meant 4N capture-pane calls a
        second on the shared tmux server (audit R6).
        """
        duration = self.last_tick_duration_seconds
        if not isinstance(duration, (int, float)) or duration < 0:
            duration = 0.0
        return float(self.current_interval) + float(duration)

    def is_stale(self, buffer_seconds: float = 30.0, now: Optional[float] = None) -> bool:
        """Check if the state is stale (daemon may have crashed).

        The state is fresh while its age is at most the expected gap between
        publishes (``current_interval`` plus the last tick's duration, see
        :meth:`expected_publish_gap`) plus ``buffer_seconds``. This way a
        daemon sleeping for 300 s isn't stale after 30 s, and one whose tick
        takes 8 s isn't stale either.

        Args:
            buffer_seconds: Extra time beyond the expected gap before considered stale

        Returns:
            True if state is older than (expected gap + buffer_seconds)
        """
        from .clock import stamp_epoch, to_epoch

        # Epoch seconds: the stamp is naive local (aware in a file a
        # pre-release 0.6.0 wrote), placed by last_loop_at in the repeated
        # autumn hour, else read as the pass nearest ``now`` (the caller's
        # wall clock)
        now_at = time.time() if now is None else now
        last_at = (stamp_epoch(self.last_loop_time, self.last_loop_at)
                   if self.last_loop_at is not None
                   else to_epoch(self.last_loop_time, near=now_at))
        if last_at is None:
            return True
        age = now_at - last_at
        return age > self.expected_publish_gap() + buffer_seconds


def get_monitor_daemon_state(session: Optional[str] = None) -> Optional[MonitorDaemonState]:
    """Get the current monitor daemon state from file.

    Convenience function for TUI and other consumers.

    Args:
        session: tmux session name. If None, uses default from config.

    Returns:
        MonitorDaemonState if daemon is running and state file exists, None otherwise
    """
    if session is None:
        session = DAEMON.default_tmux_session
    state_path = get_monitor_daemon_state_path(session)
    return MonitorDaemonState.load(state_path)
