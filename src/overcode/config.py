"""
Configuration loading for overcode.

Config file location: ~/.overcode/config.yaml ($OVERCODE_DIR/config.yaml;
see paths.config_file).

Example config:
    default_standing_instructions: "Approve file read/write permission requests"
    tmux_session: "agents"
"""

import copy
import logging
import os
import re
import socket
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import yaml

from . import paths
from .stat_gate import FileSignature, is_settled, stat_signature

logger = logging.getLogger(__name__)


# A test points this at its own file; None means paths.config_file().
CONFIG_PATH: Optional[Path] = None


def config_path() -> Path:
    """The config.yaml this process reads and writes."""
    return CONFIG_PATH if CONFIG_PATH is not None else paths.config_file()


# The one parse of config.yaml every reader in the process shares (this
# module's getters, load_config's copies and settings.UserConfig), with the
# (path, file signature) it came from. Each read costs one os.stat; the
# file is parsed again only when its signature moves, so a long-lived
# daemon sees an edit on its next read. No TTL.
_config_lock = threading.Lock()
_config_cache: Optional[dict] = None
_config_cache_key: Optional[Tuple[Path, Optional[FileSignature]]] = None


def _clear_config_cache() -> None:
    """Forget the parsed config; the next read parses the file."""
    global _config_cache, _config_cache_key
    with _config_lock:
        _config_cache = None
        _config_cache_key = None


_TOP_LEVEL_KEY = re.compile(r"^([^\s#][^:]*):")


def _is_list_item(line: str) -> bool:
    """A column-0 ``- item`` line: YAML (and PyYAML's default dump) allows a
    key's list items unindented, and they belong to that key's block."""
    return line[:1] == "-" and line[1:2] in (" ", "\t", "\n", "\r", "")


def _top_level_blocks(lines: List[str]) -> dict:
    """{key: (start, end)} line ranges of each top-level mapping entry.

    A block is the key's line plus the indented (and interior blank) lines
    under it; column-0 comments between blocks belong to no block, so an
    edit never touches them.
    """
    blocks: dict = {}
    i = 0
    while i < len(lines):
        m = _TOP_LEVEL_KEY.match(lines[i])
        if not m:
            i += 1
            continue
        start, i = i, i + 1
        while i < len(lines):
            line = lines[i]
            if line[:1] in (" ", "\t") or _is_list_item(line):
                i += 1
            elif not line.strip():
                nxt = next((ln for ln in lines[i:] if ln.strip()), "")
                if nxt[:1] in (" ", "\t") or _is_list_item(nxt):
                    i += 1
                else:
                    break
            else:
                break
        blocks[m.group(1).strip().strip("'\"")] = (start, i)
    return blocks


def _parse_mapping(text: str) -> Optional[dict]:
    """``text`` parsed as a config mapping; None when it is not one.

    An empty or comments-only file is an empty mapping. A YAML error, or a
    top-level list or scalar, is None: the file holds something the person
    wrote that this module cannot read back, so it must not be rewritten.
    """
    try:
        data = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError:
        return None
    if data is None:
        return {}
    return data if isinstance(data, dict) else None


def _merge_into_text(text: str, config: dict) -> str:
    """``text`` (the current config.yaml) with ``config``'s changes applied.

    Only the top-level entries whose values changed are rewritten; every
    other line, comments included, is kept as the person wrote it.
    ``text`` must parse as a mapping (save_config sets anything else aside).
    """
    current = _parse_mapping(text)
    if current is None:
        return yaml.dump(config, default_flow_style=False, sort_keys=False)
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    blocks = _top_level_blocks(lines)
    # Edit from the bottom up so earlier line numbers stay valid
    edits = []
    for key in set(current) | set(config):
        if key in config and current.get(key) == config[key] and key in current:
            continue
        rendered = (yaml.dump({key: config[key]}, default_flow_style=False, sort_keys=False)
                    if key in config else "")
        if key in blocks:
            edits.append((blocks[key], rendered))
        elif key in config:
            edits.append(((len(lines), len(lines)), rendered))
    for (start, end), rendered in sorted(edits, key=lambda e: e[0], reverse=True):
        lines[start:end] = [rendered] if rendered else []
    merged = "".join(lines)
    # Never write a file that doesn't read back as ``config``: a layout the
    # block finder misreads costs the comments, not the config.
    try:
        if yaml.safe_load(merged) == config:
            return merged
    except yaml.YAMLError:
        pass
    return yaml.dump(config, default_flow_style=False, sort_keys=False)


def _set_aside_unreadable(path: Path) -> Path:
    """Rename ``path`` to ``<name>.broken-<timestamp>`` next to it and return
    the new path, so a save never overwrites a config it cannot parse."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    aside = path.with_name(f"{path.name}.broken-{stamp}")
    n = 1
    while aside.exists():
        aside = path.with_name(f"{path.name}.broken-{stamp}-{n}")
        n += 1
    os.replace(path, aside)
    return aside


def save_config(config: dict) -> None:
    """Save ``config`` to ~/.overcode/config.yaml, keeping the person's comments.

    Only the top-level entries that changed are rewritten, and the file is
    replaced atomically, so a crash never leaves a half-written config.

    A symlinked config.yaml is written through to its target, keeping the
    link and the target's mode. A config.yaml that does not parse (load_config
    read it as {}) is never overwritten: it is moved aside to
    ``config.yaml.broken-<timestamp>`` with a warning, and the save then
    writes a fresh file, so the person's text survives to be fixed by hand.
    """
    # Replace the file a symlinked config points at, not the link itself
    path = Path(os.path.realpath(config_path()))
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        old_text = path.read_text()
        old_mode: Optional[int] = stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        old_text, old_mode = "", None
    if _parse_mapping(old_text) is None:
        aside = _set_aside_unreadable(path)
        logger.warning(
            "%s could not be parsed as a YAML mapping; moved it to %s and "
            "saved a new config. Fix the old file and copy your settings back.",
            path, aside,
        )
        old_text = ""
    new_text = _merge_into_text(old_text, config)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(new_text)
            f.flush()
            os.fsync(f.fileno())
        if old_mode is not None:
            os.chmod(tmp, old_mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    # The rename moved the signature already; this only saves the stat
    _clear_config_cache()


def load_config() -> dict:
    """Load configuration from ~/.overcode/config.yaml, as a copy to change and save.

    Returns empty dict if file doesn't exist or is invalid.
    """
    return copy.deepcopy(_cached_config())


def _read_config(path: Path) -> Tuple[Optional[FileSignature], dict]:
    """(signature of the bytes parsed, parsed mapping); {} when missing or invalid."""
    try:
        with open(path) as f:
            sig = FileSignature.of(os.fstat(f.fileno()))
            try:
                data = yaml.safe_load(f)
            except yaml.YAMLError:
                data = None
    except OSError:
        return None, {}
    return sig, data if isinstance(data, dict) else {}


def _cached_config() -> dict:
    """The parsed config, shared by every reader: treat it as read-only.

    One os.stat per call; a parse only when the file's signature (or the
    config path) changed. A parse of a file written in the last instant is
    returned but not remembered (stat_gate.is_settled), so two quick
    same-size writes cannot leave a stale parse behind.
    """
    global _config_cache, _config_cache_key
    path = config_path()
    sig = stat_signature(path)
    with _config_lock:
        if _config_cache is not None and _config_cache_key == (path, sig):
            return _config_cache
        read_sig, data = _read_config(path)
        if read_sig is None or is_settled(read_sig):
            _config_cache, _config_cache_key = data, (path, read_sig)
        else:
            _config_cache, _config_cache_key = None, None
        return data


def _get_config_value(key_path: str, default=None):
    """Load config and traverse a dot-separated key path.

    Example: _get_config_value("web.api_key") loads config["web"]["api_key"].
    Returns default if any key is missing or intermediate value isn't a dict.
    """
    config = _cached_config()
    keys = key_path.split(".")
    value = config
    for key in keys:
        if not isinstance(value, dict):
            return default
        value = value.get(key)
        if value is None:
            return default
    return value


def get_default_standing_instructions() -> str:
    """Get default standing instructions from config.

    Returns empty string if not configured.
    """
    return _get_config_value("default_standing_instructions", "")


def get_summarizer_config() -> dict:
    """Get summarizer configuration for AI summaries.

    Config file takes precedence, environment variables are fallback.

    Config format in ~/.overcode/config.yaml:
        summarizer:
          api_url: https://api.openai.com/v1/chat/completions
          model: gpt-4o-mini
          api_key_var: OPENAI_API_KEY  # env var name containing the key

    Environment variable fallbacks:
        OVERCODE_SUMMARIZER_API_URL
        OVERCODE_SUMMARIZER_MODEL
        OVERCODE_SUMMARIZER_API_KEY_VAR

    Returns:
        Dict with api_url, model, and api_key (resolved from env var)
    """
    import os

    # Defaults
    default_api_url = "https://api.openai.com/v1/chat/completions"
    default_model = "gpt-4o-mini"
    default_api_key_var = "OPENAI_API_KEY"
    default_api_type = "openai"

    # Config file takes precedence, env vars are fallback
    api_type = _get_config_value("summarizer.api_type") or os.environ.get("OVERCODE_SUMMARIZER_API_TYPE") or default_api_type
    api_url = _get_config_value("summarizer.api_url") or os.environ.get("OVERCODE_SUMMARIZER_API_URL") or default_api_url
    model = _get_config_value("summarizer.model") or os.environ.get("OVERCODE_SUMMARIZER_MODEL") or default_model
    api_key_var = _get_config_value("summarizer.api_key_var") or os.environ.get("OVERCODE_SUMMARIZER_API_KEY_VAR") or default_api_key_var

    # Resolve the actual API key from the configured env var
    api_key = os.environ.get(api_key_var)

    # Cost cap: default $100, configurable
    cost_cap = _get_config_value("summarizer.cost_cap")
    if cost_cap is None:
        cost_cap = 100.0
    else:
        cost_cap = float(cost_cap)

    return {
        "api_type": api_type,
        "api_url": api_url,
        "model": model,
        "api_key": api_key,
        "api_key_var": api_key_var,
        "cost_cap": cost_cap,
    }


def get_timeline_config() -> dict:
    """Get timeline display configuration.

    Config format in ~/.overcode/config.yaml:
        timeline:
          hours: 3.0  # How many hours of history to show

    Returns:
        Dict with timeline settings (hours)
    """
    return {
        "hours": _get_config_value("timeline.hours", 3.0),
    }


def get_enhanced_context_config() -> dict:
    """Get enhanced context configuration for the enhanced-context hook.

    Config format in ~/.overcode/config.yaml:
        enhanced_context:
          office_start: 9
          office_end: 17
          heartbeat_interval_minutes: 15  # omit to disable

    Falls back to legacy 'time_context' key for backwards compatibility.

    Returns:
        Dict with office_start (int), office_end (int),
        heartbeat_interval_minutes (Optional[int])
    """
    # Try new key first, fall back to legacy key
    office_start = _get_config_value("enhanced_context.office_start")
    if office_start is None:
        office_start = _get_config_value("time_context.office_start", 9)
    office_end = _get_config_value("enhanced_context.office_end")
    if office_end is None:
        office_end = _get_config_value("time_context.office_end", 17)
    hb_interval = _get_config_value("enhanced_context.heartbeat_interval_minutes")
    if hb_interval is None:
        hb_interval = _get_config_value("time_context.heartbeat_interval_minutes")
    return {
        "office_start": office_start,
        "office_end": office_end,
        "heartbeat_interval_minutes": hb_interval,
    }


def get_hostname() -> str:
    """Get configured hostname or system hostname.

    Config format in ~/.overcode/config.yaml:
        hostname: "mac-studio"

    Returns:
        Configured hostname or socket.gethostname()
    """
    return _get_config_value("hostname") or socket.gethostname()


def get_web_port() -> int:
    """Get configured API server port.

    Config format in ~/.overcode/config.yaml:
        web:
          port: 8081

    Returns:
        Configured port or 8080 (default)
    """
    return int(_get_config_value("web.port", 8080))


def get_web_host() -> str:
    """Get configured API server bind host.

    Config format in ~/.overcode/config.yaml:
        web:
          host: "0.0.0.0"

    Returns:
        Configured host or "127.0.0.1" (default)
    """
    return _get_config_value("web.host", "127.0.0.1")


def get_web_api_key() -> Optional[str]:
    """Get API key for API server authentication.

    Required when binding to non-localhost addresses, and for
    web.allow_control (control routes answer 403 without it).

    Config format in ~/.overcode/config.yaml:
        web:
          api_key: "some-shared-secret"

    Returns:
        API key string or None if not configured
    """
    return _get_config_value("web.api_key") or None


def get_web_allow_control() -> bool:
    """Check if remote control is enabled for the API server.

    When False (default), all POST/PUT/DELETE endpoints return 403. They
    also return 403 when this is True but web.api_key is not set.

    Config format in ~/.overcode/config.yaml:
        web:
          allow_control: true

    Returns:
        True if remote control is enabled, False otherwise
    """
    return bool(_get_config_value("web.allow_control", False))


def get_tmux_toggle_key() -> str | None:
    """Get configured tmux pane toggle key.

    Config format in ~/.overcode/config.yaml:
        tmux:
          toggle_key: "Tab"  # or "C-]", "BTab", etc.

    Returns:
        Configured key name or None if not set.
    """
    return _get_config_value("tmux.toggle_key")


def set_tmux_toggle_key(key: str) -> None:
    """Save the tmux pane toggle key to config.

    Args:
        key: tmux key name (e.g. "Tab", "C-]").
    """
    _set_tmux_value("toggle_key", key)


def _set_tmux_value(name: str, value) -> None:
    config = load_config()
    tmux_section = config.get("tmux", {})
    if not isinstance(tmux_section, dict):
        tmux_section = {}
    tmux_section[name] = value
    config["tmux"] = tmux_section
    save_config(config)


TMUX_LAYOUTS = ("stacked", "sidebar")
SIDEBAR_WIDTH_DEFAULT = 32
SIDEBAR_WIDTH_RANGE = (16, 120)


def get_tmux_layout() -> str:
    """The split's shape (#564): "stacked" (monitor on top, agent below)
    or "sidebar" (a slim monitor on the left, agent on the right).

    Config format in ~/.overcode/config.yaml:
        tmux:
          layout: sidebar
          sidebar_width: 32   # columns
    """
    layout = _get_config_value("tmux.layout")
    return layout if layout in TMUX_LAYOUTS else "stacked"


def set_tmux_layout(layout: str) -> None:
    _set_tmux_value("layout", layout)


def get_tmux_sidebar_width() -> int:
    """The sidebar pane's width in columns, kept within SIDEBAR_WIDTH_RANGE."""
    try:
        width = int(_get_config_value("tmux.sidebar_width", SIDEBAR_WIDTH_DEFAULT))
    except (TypeError, ValueError):
        width = SIDEBAR_WIDTH_DEFAULT
    low, high = SIDEBAR_WIDTH_RANGE
    return max(low, min(high, width))


def set_tmux_sidebar_width(width: int) -> None:
    low, high = SIDEBAR_WIDTH_RANGE
    _set_tmux_value("sidebar_width", max(low, min(high, int(width))))


# Default passthru keys — overcode hotkeys forwarded straight to the focused
# agent's tmux pane rather than being handled locally. Keys are the overcode
# hotkey names; values are the tmux key strings actually sent. A user can
# disable a slot by removing it from config.yaml, or remap it to send a
# different key (e.g. forward ctrl+o as "escape"). Adding fully new keys
# (beyond this default set) requires editing config.yaml — see the commented
# examples section below.
DEFAULT_PASSTHRU_KEYS: dict[str, str] = {
    "enter": "enter",
    "escape": "escape",
    "1": "1",
    "2": "2",
    "3": "3",
    "4": "4",
    "5": "5",
    "ctrl+o": "ctrl+o",
}


def get_passthru_keys() -> dict[str, str]:
    """Return the active passthru-key map.

    Merges defaults with user config. A user can:
      - disable a default slot by setting its value to null/empty in config
      - remap a slot to a different target (e.g. ctrl+o -> escape)
      - add new slots if their key name exists as a class-level BINDING

    Config format in ~/.overcode/config.yaml:
        passthru_keys:
          enter: "enter"
          escape: "escape"
          "1": "1"
          # disable the 5 key:
          "5": null
          # remap ctrl+o to send escape instead:
          ctrl+o: "escape"
    """
    merged = dict(DEFAULT_PASSTHRU_KEYS)
    user = _get_config_value("passthru_keys", {})
    if isinstance(user, dict):
        for k, v in user.items():
            if v in (None, ""):
                merged.pop(k, None)
            elif isinstance(v, str):
                merged[k] = v
    return merged


def save_passthru_keys(mapping: dict[str, str]) -> None:
    """Save the passthru-key overlay to config.yaml.

    Writes only the deltas from DEFAULT_PASSTHRU_KEYS so the config file
    stays small. A slot present in defaults but missing from ``mapping``
    is written as ``null`` to record the user's intent to disable it.
    """
    deltas: dict[str, Optional[str]] = {}
    for k, default_v in DEFAULT_PASSTHRU_KEYS.items():
        new_v = mapping.get(k)
        if new_v is None:
            deltas[k] = None
        elif new_v != default_v:
            deltas[k] = new_v
    # Also persist any user-added slots beyond the defaults
    for k, v in mapping.items():
        if k not in DEFAULT_PASSTHRU_KEYS and v:
            deltas[k] = v

    config = load_config()
    if deltas:
        config["passthru_keys"] = deltas
    else:
        config.pop("passthru_keys", None)
    save_config(config)


def get_new_agent_defaults() -> dict:
    """Get new-agent default settings from config.

    Config format in ~/.overcode/config.yaml:
        new_agent_defaults:
          bypass_permissions: false
          agent_teams: false
          backend: claude-code

    Returns:
        Dict with bypass_permissions (bool), agent_teams (bool), provider,
        wrapper, backend (agent CLI name, always resolved — never empty),
        and backend_explicit (bool: True when config.yaml actually names a
        backend, False when ``backend`` above is just the built-in default
        filled in for a config with no opinion — the G modal in the TUI uses
        this to distinguish "(unset)" from an explicit "claude-code").
    """
    from .backends import DEFAULT_BACKEND

    defaults = _get_config_value("new_agent_defaults", {})
    return {
        "bypass_permissions": bool(defaults.get("bypass_permissions", False)),
        "agent_teams": bool(defaults.get("agent_teams", False)),
        "provider": defaults.get("provider", "web"),
        "wrapper": defaults.get("wrapper", ""),
        "backend": defaults.get("backend") or DEFAULT_BACKEND,
        "backend_explicit": bool(defaults.get("backend")),
        "skill_profile": defaults.get("skill_profile") or None,
    }


def save_new_agent_defaults(defaults: dict) -> None:
    """Save new-agent default settings to config.

    Args:
        defaults: Dict with bypass_permissions and agent_teams booleans.
    """
    config = load_config()
    config["new_agent_defaults"] = defaults
    save_config(config)


def get_backend_telemetry_enabled(backend_name: str) -> bool:
    """Whether a backend should install its telemetry footprint at launch.

    Config format in ~/.overcode/config.yaml:
        backend_telemetry:
          opencode: off   # skip installing .opencode/plugins/overcode-telemetry.js
          opencode2: off  # skip installing .opencode/plugins/overcode-telemetry-v2/ (bundled plugin)
          codex: on       # (default) inject -c hooks.*=... overrides
          grok: off       # skip installing ~/.grok/hooks/overcode.json

    Default is "on" for every backend, so existing installs are unaffected
    until a user opts a backend out. ``claude-code`` is exempt and always
    returns True regardless of config: its hooks ride per-launch
    ``--settings`` flags and leave no on-disk footprint, so there is nothing
    to opt out of.

    Returns:
        True unless config.yaml explicitly turns this backend's telemetry
        off (accepts "off"/"false"/"0"/"no", case-insensitively, or a
        literal boolean False).
    """
    if backend_name == "claude-code":
        return True
    value = _get_config_value(f"backend_telemetry.{backend_name}")
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("off", "false", "0", "no")
    return True


def get_sync_branch() -> str:
    """Get the branch name used by the `cc` sync-to-main chord.

    Config format in ~/.overcode/config.yaml:
        sync:
          branch: master   # or main, or any branch name

    Returns:
        Branch name to check out during sync (default: "main").
    """
    value = _get_config_value("sync.branch", "main")
    return str(value).strip() or "main"


def get_bedrock_config() -> dict:
    """Get AWS Bedrock configuration.

    Config format in ~/.overcode/config.yaml:
        bedrock:
          region: us-east-1
          routing: global      # optional: the inference-profile prefix in use

    Returns:
        Dict with region (str) and routing (str or None).
    """
    bedrock = _get_config_value("bedrock", {})
    if not isinstance(bedrock, dict):
        bedrock = {}
    routing = bedrock.get("routing")
    return {
        "region": bedrock.get("region", "us-east-1"),
        "routing": routing if isinstance(routing, str) and routing else None,
    }


def get_jobs_retention_hours() -> float:
    """Get job retention period in hours.

    Config format in ~/.overcode/config.yaml:
        jobs:
          retention_hours: 24

    Returns:
        Retention hours (default 24)
    """
    return float(_get_config_value("jobs.retention_hours", 24))


def get_history_retention_config() -> dict:
    """Get rotation/retention settings for status-history and diagnostic CSVs (#465, #468).

    agent_status_history.csv is archival — it's rotated to a compressed
    .csv.gz alongside the active file and retained for status_history_max_days.
    diagnostics/event_loop_timing.csv is diagnostic-only — it's hard-capped
    at event_loop_timing_cap_mb (oldest rows dropped, not archived) and can
    be disabled outright via event_loop_timing_enabled.

    Config format in ~/.overcode/config.yaml:
        history_retention:
          status_history_max_days: 540    # delete rotated archives older than this (~18 months)
          status_history_rotate_mb: 50    # rotate the active CSV past this size
          event_loop_timing_cap_mb: 100   # hard cap for diagnostics/event_loop_timing.csv
          event_loop_timing_enabled: true # false disables the heartbeat probe entirely

    Returns:
        Dict with the four keys above; missing/invalid entries fall back to
        the defaults shown.
    """
    cfg = _get_config_value("history_retention", {})
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "status_history_max_days": float(cfg.get("status_history_max_days", 540)),
        "status_history_rotate_mb": float(cfg.get("status_history_rotate_mb", 50)),
        "event_loop_timing_cap_mb": float(cfg.get("event_loop_timing_cap_mb", 100)),
        "event_loop_timing_enabled": bool(cfg.get("event_loop_timing_enabled", True)),
    }


def get_model_metadata_config() -> dict:
    """Settings for the models.dev catalog behind CTX%/pricing lookups (#473).

    Off by default: a monitoring daemon should not make unattended outbound
    requests. ``overcode models refresh`` is the on-demand path; this knob
    lets the daemon do the same fetch itself once the local cache is older
    than ``max_age_days``.

    Config format in ~/.overcode/config.yaml:
        model_metadata:
          auto_refresh: false   # daemon refreshes ~/.overcode/cache/model_metadata.json from models.dev
          max_age_days: 7       # ...once the cache is older than this
    """
    cfg = _get_config_value("model_metadata", {})
    if not isinstance(cfg, dict):
        cfg = {}
    try:
        max_age = float(cfg.get("max_age_days", 7))
    except (TypeError, ValueError):
        max_age = 7.0
    return {
        "auto_refresh": bool(cfg.get("auto_refresh", False)),
        "max_age_days": max(0.0, max_age),
    }


def get_session_archive_config() -> dict:
    """How long terminated sessions stay in sessions.json before being archived.

    sessions.json is the shared, whole-file-rewritten state every TUI and
    daemon parses; the monitor daemon moves entries whose status has been
    ``terminated`` for longer than the grace to the append-only
    ``archive.jsonl`` (the same record ``overcode cleanup`` writes), so the
    live file stays the size of the live fleet. The TUI's "show terminated"
    ghosts keep showing a killed agent for the whole grace.

    Config format in ~/.overcode/config.yaml:
        session_archive:
          terminated_grace_seconds: 3600   # -1 (or any negative) disables automatic archiving

    Returns:
        Dict with ``terminated_grace_seconds`` (float); a missing or invalid
        entry falls back to ``settings.DAEMON.terminated_archive_grace_seconds``.
    """
    from .settings import DAEMON

    cfg = _get_config_value("session_archive", {})
    if not isinstance(cfg, dict):
        cfg = {}
    default = float(DAEMON.terminated_archive_grace_seconds)
    try:
        grace = float(cfg.get("terminated_grace_seconds", default))
    except (TypeError, ValueError):
        grace = default
    return {"terminated_grace_seconds": grace}


FINISHED_ROW_SECONDS_DEFAULT = 30.0
RECENT_FINISHED_HOURS_DEFAULT = 6.0


def get_observability_config() -> dict:
    """How the TUI shows the work an agent delegates inside its session.

    docs/design/agent-observability-0.6.1.md, decision 3: a subagent,
    workflow agent or teammate that has finished keeps its own (dimmed) row
    under its parent for ``finished_row_seconds``, then folds into the
    parent's 👥 counts. The counts always include it; the rows arrive with
    expandable groups (phase 2).

    Phase 3: a Claude background session (``claude --bg``, ``/bg``) under
    a fleet agent's directory gets a 🌙 row of its own (decision 1); a
    finished one keeps it for the same ``finished_row_seconds``.

    Config format in ~/.overcode/config.yaml:
        observability:
          finished_row_seconds: 30   # 0 folds a finished agent at once
          recent_finished_hours: 6   # "recent" (visibility dialog): ✅ counts
                                     # only what finished this long ago or less
          background_sessions: true  # false: no 🌙 rows

    Returns:
        Dict with ``finished_row_seconds`` (float, never negative; a
        missing or invalid entry falls back to 30),
        ``recent_finished_hours`` (float, never negative, default 6)
        and ``background_sessions`` (bool, default True). An old
        ``done_rows`` entry (0.6.1 betas' done line) is ignored.
    """
    cfg = _get_config_value("observability", {})
    if not isinstance(cfg, dict):
        cfg = {}
    background = cfg.get("background_sessions", True)
    return {
        "finished_row_seconds": _non_negative(
            cfg.get("finished_row_seconds", FINISHED_ROW_SECONDS_DEFAULT),
            FINISHED_ROW_SECONDS_DEFAULT),
        "recent_finished_hours": _non_negative(
            cfg.get("recent_finished_hours", RECENT_FINISHED_HOURS_DEFAULT),
            RECENT_FINISHED_HOURS_DEFAULT),
        "background_sessions": background if isinstance(background, bool) else True,
    }


def save_finished_row_seconds(seconds: float) -> None:
    """Set ``observability.finished_row_seconds`` in config.yaml (the
    visibility dialog); the engine reads it on its next publish."""
    config = load_config()
    section = config.get("observability")
    if not isinstance(section, dict):
        section = {}
    section["finished_row_seconds"] = float(seconds)
    config["observability"] = section
    save_config(config)


_idle_warned: set = set()


def get_idle_config() -> dict:
    """The idle stages (idle_stages.py): seconds, None for never.

    Config format in ~/.overcode/config.yaml:
        idle:
          drowsy_after: 1h    # 📥 turns 😴 (never / off to keep 📥)
          sleep_after: never  # the engine puts it to sleep (30m, 2h, 3d...)

    An unreadable value is the default, with a warning in the log.
    """
    from .idle_stages import DROWSY_AFTER_DEFAULT, SLEEP_AFTER_DEFAULT, parse_after
    section = _get_config_value("idle", {})
    if not isinstance(section, dict):
        section = {}
    out = {}
    for key, default in (("drowsy_after", DROWSY_AFTER_DEFAULT),
                         ("sleep_after", SLEEP_AFTER_DEFAULT)):
        raw = section.get(key)
        value = parse_after(raw, default)
        warning = f"idle.{key}: not a duration: {raw!r}"
        if parse_after(raw, -1.0) == -1.0 and warning not in _idle_warned:
            _idle_warned.add(warning)
            logging.getLogger(__name__).warning(warning)
        out[key] = value
    return out


def save_idle_setting(key: str, seconds: Optional[float]) -> None:
    """Set ``idle.<key>`` in config.yaml (the visibility dialog)."""
    from .idle_stages import format_after
    config = load_config()
    section = config.get("idle")
    if not isinstance(section, dict):
        section = {}
    section[key] = format_after(seconds)
    config["idle"] = section
    save_config(config)


_SIZE_UNITS = {"": 1, "B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}


def parse_size(value) -> int:
    """Bytes from ``1073741824``, ``"1GB"``, ``"500 MB"`` or ``"64kb"``; 0 if unreadable."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if not isinstance(value, str):
        return 0
    text = value.strip().upper().replace(" ", "")
    number = text.rstrip("KMGTB")
    unit = text[len(number):]
    try:
        return max(0, int(float(number) * _SIZE_UNITS[unit]))
    except (KeyError, ValueError):
        return 0


def _non_negative(value, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 0 else default


def get_agent_history_config() -> dict:
    """How long archived agents' own files (the day bundles) are kept.

    When an agent is archived its directory (hook state, event log, report,
    episode log) is packed into one gzip member of its tmux session's day
    bundle, ``sessions/<tmux>/bundles/<day>.agents.gz``, and removed. Bundles
    are kept for ever unless a limit is set.

    Config format in ~/.overcode/config.yaml:
        agent_history:
          retention_days: 0       # 0 (default) keeps every day; N deletes days older than N
          max_bytes: 0            # 0 (default) no cap; e.g. 1GB drops the oldest days past it
          keep_hook_events: true  # false packs only state, report and episodes

    Returns:
        Dict with ``retention_days`` (float, 0 = for ever), ``max_bytes``
        (int, 0 = no cap) and ``keep_hook_events`` (bool).
    """
    cfg = _get_config_value("agent_history", {})
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "retention_days": _non_negative(cfg.get("retention_days", 0), 0.0),
        "max_bytes": parse_size(cfg.get("max_bytes", 0)),
        "keep_hook_events": bool(cfg.get("keep_hook_events", True)),
    }


def get_archive_config() -> dict:
    """How long the session archive's months are kept.

    Config format in ~/.overcode/config.yaml:
        archive:
          retention_months: 0     # 0 (default) keeps every month; N deletes older months

    Returns:
        Dict with ``retention_months`` (int, 0 = for ever).
    """
    cfg = _get_config_value("archive", {})
    if not isinstance(cfg, dict):
        cfg = {}
    return {"retention_months": int(_non_negative(cfg.get("retention_months", 0), 0))}


def get_transcript_archive_config() -> dict:
    """The transcript archive (``transcript_archive``): Claude Code's own
    transcripts, kept byte-exact and compressed under ~/.overcode/transcripts.

    Config format in ~/.overcode/config.yaml:
        archive:
          transcripts:
            enabled: false        # off (default): nothing is captured on its own;
                                  # `overcode archive` still reads what is kept
            sweep: true           # the daemon's hourly sweep and hook-queue drain
            max_bytes: 0          # 0 (default) no cap; e.g. 5GB warns at 80%
                                  # and stops taking new copies past it
                                  # (nothing is ever deleted)

    Returns:
        Dict with ``enabled`` (bool), ``sweep`` (bool; only with
        ``enabled``) and ``max_bytes`` (int, 0 = no cap).
    """
    cfg = _get_config_value("archive", {})
    cfg = cfg.get("transcripts", {}) if isinstance(cfg, dict) else {}
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "enabled": cfg.get("enabled") is True,
        "sweep": bool(cfg.get("sweep", True)),
        "max_bytes": parse_size(cfg.get("max_bytes", 0)),
    }


def save_transcript_archive_enabled(on: bool) -> None:
    """Set ``archive.transcripts.enabled``, keeping the rest of ``archive:``."""
    config = load_config()
    archive = config.get("archive")
    archive = dict(archive) if isinstance(archive, dict) else {}
    transcripts = archive.get("transcripts")
    transcripts = dict(transcripts) if isinstance(transcripts, dict) else {}
    transcripts["enabled"] = bool(on)
    archive["transcripts"] = transcripts
    config["archive"] = archive
    save_config(config)


def get_ledger_config() -> dict:
    """The spend ledger: how often a long-running agent's spend is checkpointed.

    The ledger itself is kept for ever (there is no retention knob).

    Config format in ~/.overcode/config.yaml:
        ledger:
          checkpoint_minutes: 60  # a row for an agent still running, at most this often

    Returns:
        Dict with ``checkpoint_minutes`` (float, > 0).
    """
    cfg = _get_config_value("ledger", {})
    if not isinstance(cfg, dict):
        cfg = {}
    minutes = _non_negative(cfg.get("checkpoint_minutes", 60), 60.0)
    return {"checkpoint_minutes": minutes if minutes > 0 else 60.0}


# billing.new_agent_code: name (the default) | folder | default
NEW_AGENT_CODE_MODES = ("name", "folder", "default")
DEFAULT_BILLING_CODE = "general"
_BILLING_KEYS = ("codes", "new_agent_code", "default_code", "gateway")


def get_billing_config() -> dict:
    """The billing-code shortlist the TUI cycles through with space.

    Config format in ~/.overcode/config.yaml:
        billing:
          codes: [client-a, client-b, internal]

    Empty by default (the TUI then cycles only the agent's own name). A
    number is taken as its text (``- 1234``). Anything else that is not a
    usable code (a list, a mapping, an empty string), a ``billing`` or
    ``codes`` of the wrong shape and an unknown key under ``billing`` are
    ignored with a warning; this never raises.

    Returns:
        Dict with ``codes`` (list of distinct, stripped strings, in config
        order) and ``warnings`` (list of strings, empty when all is well).
    """
    warnings: List[str] = []
    cfg = _get_config_value("billing", {})
    if not isinstance(cfg, dict):
        return {"codes": [], "warnings": ["billing: should be a mapping with a 'codes' list — ignored"]}
    for key in cfg:
        if key not in _BILLING_KEYS:
            warnings.append(f"billing: unknown key '{key}' — ignored")
    raw = cfg.get("codes")
    if raw is None:
        raw = []
    elif not isinstance(raw, list):
        warnings.append("billing.codes: should be a list of codes — ignored")
        raw = []
    codes: List[str] = []
    for item in raw:
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            item = str(item)
        if not isinstance(item, str) or not item.strip():
            warnings.append(f"billing.codes: {item!r} is not a billing code — ignored")
            continue
        code = item.strip()
        if code not in codes:
            codes.append(code)
    return {"codes": codes, "warnings": warnings}


# billing.gateway: the spend gateway evals and sims spend through
# (docs/design/experiment-billing.md, docs/experiment-billing.md)
GATEWAY_KEYS = ("mode", "url", "port", "bind", "advertise_url", "admin_key_env",
                "admin_key_file", "env", "sync_seconds", "timeout_seconds", "skip_backends",
                "upstream")
GATEWAY_MODES = ("local", "remote")
GATEWAY_ADMIN_KEY_ENV = "OVERCODE_GATEWAY_KEY"
GATEWAY_DEFAULT_PORT = 8787
GATEWAY_DEFAULT_BIND = "127.0.0.1"
UPSTREAM_DEFAULT_URL = "https://api.openai.com"
UPSTREAM_AUTHS = ("none", "bearer", "header")
UPSTREAM_DEFAULT_KEY_ENV = "OPENAI_API_KEY"
UPSTREAM_KEYS = ("url", "auth", "header_name", "key_file", "key_env", "headers", "ca_bundle",
                 "timeout_seconds")
# Named in the design, built in a later increment: accepted with a warning
UPSTREAM_LATER = ("anthropic_url", "bedrock_url", "forward_attribution", "cost_header",
                  "cost_field")


def _gateway_upstream(raw, warnings: List[str]) -> dict:
    """``billing.gateway.upstream`` with its defaults (the next hop after overcode's gateway)."""
    if isinstance(raw, str):
        raw = {"url": raw}
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        warnings.append("billing.gateway.upstream: should be a mapping — defaults used")
        raw = {}
    for key in raw:
        if key in UPSTREAM_LATER:
            warnings.append(f"billing.gateway.upstream.{key}: not supported yet — ignored")
        elif key not in UPSTREAM_KEYS:
            warnings.append(f"billing.gateway.upstream: unknown key '{key}' — ignored")
    url = raw.get("url") or UPSTREAM_DEFAULT_URL
    if not isinstance(url, str) or not url.strip().lower().startswith(("http://", "https://")):
        warnings.append("billing.gateway.upstream.url: should be an http(s) URL — default used")
        url = UPSTREAM_DEFAULT_URL
    auth = raw.get("auth", "bearer")
    if auth is None or auth is False:
        auth = "none"
    if auth not in UPSTREAM_AUTHS:
        warnings.append(f"billing.gateway.upstream.auth: {auth!r} is not one of "
                        f"{', '.join(UPSTREAM_AUTHS)} — bearer used")
        auth = "bearer"
    header_name = raw.get("header_name") or ("X-Api-Key" if auth == "header" else None)
    if header_name is not None and (not isinstance(header_name, str)
                                    or not header_name.replace("-", "").isalnum()):
        warnings.append("billing.gateway.upstream.header_name: not a header name — X-Api-Key used")
        header_name = "X-Api-Key"
    headers: Dict[str, str] = {}
    raw_headers = raw.get("headers") or {}
    if not isinstance(raw_headers, dict):
        warnings.append("billing.gateway.upstream.headers: should be a mapping — ignored")
        raw_headers = {}
    for name, value in raw_headers.items():
        if (not isinstance(name, str) or not name.replace("-", "").isalnum()
                or not isinstance(value, (str, int, float)) or isinstance(value, bool)
                or "\n" in str(value) or "\r" in str(value)):
            warnings.append(f"billing.gateway.upstream.headers: {name!r} — ignored")
            continue
        if name.lower() in ("authorization", "x-api-key", "host", "content-length"):
            warnings.append(f"billing.gateway.upstream.headers: {name} is set by the gateway "
                            "— ignored")
            continue
        headers[name] = str(value)

    def path_or_none(key):
        value = raw.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            warnings.append(f"billing.gateway.upstream.{key}: should be a file path — ignored")
            return None
        return os.path.expanduser(value.strip())

    key_env = raw.get("key_env")
    if key_env is not None and not isinstance(key_env, str):
        warnings.append("billing.gateway.upstream.key_env: should be a variable name — ignored")
        key_env = None
    if key_env is None and auth != "none":
        key_env = UPSTREAM_DEFAULT_KEY_ENV
    return {"url": url.strip().rstrip("/"), "auth": auth, "header_name": header_name,
            "key_file": path_or_none("key_file"), "key_env": key_env, "headers": headers,
            "ca_bundle": path_or_none("ca_bundle"),
            "timeout_seconds": _non_negative(raw.get("timeout_seconds", 600), 600.0) or 600.0}


def get_gateway_config() -> Optional[dict]:
    """The spend gateway, or None when ``billing.gateway`` is not set.

    The one-line form runs overcode's own gateway, supervised by the daemon,
    in front of OpenAI with every default::

        billing:
          gateway: local

    The full block overrides any of it::

        billing:
          gateway:
            mode: local                       # local (the daemon runs it) | remote
            port: 8787
            bind: 127.0.0.1                   # 0.0.0.0 for agents in containers
            advertise_url: http://host.docker.internal:8787   # what agents are given
            upstream:                         # the next hop
              url: https://aigw.corp.example  # default https://api.openai.com
              auth: none                      # none | bearer | header
              header_name: X-Api-Key          # for auth: header
              key_file: /run/secrets/aigw     # else the secrets store, else key_env
              headers: {X-Team: research}
              ca_bundle: /etc/ssl/corp-ca.pem
            env:                              # set in every agent and job
              OPENAI_BASE_URL: "{url}/v1"     # the default: the advertised URL
              OPENAI_API_KEY: "{token}"
            sync_seconds: 30
            skip_backends: [codex, opencode, opencode2, hermes, grok]   # the default

    ``mode: remote`` (the default when ``url`` or ``env`` is given without a
    mode, as phase A configs were) is a gateway someone else runs: ``url``
    is its admin API and overcode starts nothing. ``admin_key_file`` /
    ``admin_key_env`` name the admin secret; without either it lives in
    ``~/.overcode/secrets/gateway-admin``, generated on first use.

    ``skip_backends``: backends whose own conversations read the ``env``
    variables (OPENAI_*): their agents get only OVERCODE_GATEWAY_TOKEN, so
    their own traffic is not metered (and billed twice). ``env`` values may
    use ``{token}`` (the agent's gateway token), ``{agent_id}`` and ``{url}``
    (the advertised URL). Never raises: a malformed entry is dropped with a
    warning in ``warnings``.
    """
    cfg = _get_config_value("billing.gateway", None)
    if cfg is None or cfg is False:
        return None
    if isinstance(cfg, str):
        if cfg.strip().lower() != "local":
            return None
        cfg = {"mode": "local"}
    if not isinstance(cfg, dict):
        return None
    warnings: List[str] = []
    for key in cfg:
        if key not in GATEWAY_KEYS:
            warnings.append(f"billing.gateway: unknown key '{key}' — ignored")
    url = cfg.get("url")
    if url is not None and (not isinstance(url, str) or not url.strip()):
        warnings.append("billing.gateway.url: should be a URL — ignored")
        url = None
    url = url.strip().rstrip("/") if url else None
    env: Dict[str, str] = {}
    raw_env = cfg.get("env") or {}
    if not isinstance(raw_env, dict):
        warnings.append("billing.gateway.env: should be a mapping of variable: value — ignored")
        raw_env = {}
    for name, value in raw_env.items():
        if (not isinstance(name, str) or not name.replace("_", "").isalnum()
                or not isinstance(value, (str, int, float)) or isinstance(value, bool)):
            warnings.append(f"billing.gateway.env: {name!r} — ignored")
            continue
        env[name] = str(value)
    mode = cfg.get("mode")
    if mode is None:
        mode = "remote" if (url or env) else "local"
    if mode not in GATEWAY_MODES:
        warnings.append(f"billing.gateway.mode: {mode!r} is not local or remote — local used")
        mode = "local"
    port, bind = GATEWAY_DEFAULT_PORT, GATEWAY_DEFAULT_BIND
    if mode == "local":
        raw_port = cfg.get("port", GATEWAY_DEFAULT_PORT)
        if (isinstance(raw_port, bool) or not isinstance(raw_port, int)
                or not 0 < raw_port < 65536):
            warnings.append(f"billing.gateway.port: {raw_port!r} is not a port — "
                            f"{GATEWAY_DEFAULT_PORT} used")
            raw_port = GATEWAY_DEFAULT_PORT
        port = raw_port
        raw_bind = cfg.get("bind", GATEWAY_DEFAULT_BIND)
        if not isinstance(raw_bind, str) or not raw_bind.strip():
            warnings.append("billing.gateway.bind: should be an address — 127.0.0.1 used")
            raw_bind = GATEWAY_DEFAULT_BIND
        bind = raw_bind.strip()
        if not url:
            host = "127.0.0.1" if bind in ("0.0.0.0", "::", "*") else bind
            host = f"[{host}]" if ":" in host else host
            url = f"http://{host}:{port}"
    elif not url and not env:
        return None
    advertise = cfg.get("advertise_url")
    if advertise is not None and (not isinstance(advertise, str)
                                  or not advertise.strip().lower().startswith(("http://", "https://"))):
        warnings.append("billing.gateway.advertise_url: should be an http(s) URL — ignored")
        advertise = None
    advertise = advertise.strip().rstrip("/") if advertise else url
    if not env and advertise:
        env = {"OPENAI_BASE_URL": "{url}/v1", "OPENAI_API_KEY": "{token}"}
    skip = cfg.get("skip_backends")
    if skip is not None:
        if isinstance(skip, str):
            skip = [skip]
        if not isinstance(skip, list) or not all(isinstance(b, str) for b in skip):
            warnings.append("billing.gateway.skip_backends: should be a list of backend names "
                            "— default used")
            skip = None
        else:
            from .backends import _BACKENDS
            for name in skip:
                if name not in _BACKENDS:
                    warnings.append(f"billing.gateway.skip_backends: unknown backend '{name}'")
            skip = [b.strip() for b in skip]
    # Local: the secrets file, unless a variable is named. Remote (phase A
    # configs): OVERCODE_GATEWAY_KEY as before, the file when it is unset.
    # A local gateway must not prefer a variable left in tmux's global env
    # by phase A's setup: the daemon and a gateway started from a clean
    # shell would then disagree.
    default_env = GATEWAY_ADMIN_KEY_ENV if mode == "remote" else None
    key_env = cfg.get("admin_key_env") or default_env
    if key_env is not None and not isinstance(key_env, str):
        warnings.append("billing.gateway.admin_key_env: should be a variable name — default used")
        key_env = default_env
    key_file = cfg.get("admin_key_file")
    if key_file is not None and (not isinstance(key_file, str) or not key_file.strip()):
        warnings.append("billing.gateway.admin_key_file: should be a file path — ignored")
        key_file = None
    return {"mode": mode, "url": url, "port": port, "bind": bind, "advertise_url": advertise,
            "admin_key_env": key_env,
            "admin_key_file": os.path.expanduser(key_file.strip()) if key_file else None,
            "env": env,
            "upstream": _gateway_upstream(cfg.get("upstream"), warnings),
            "sync_seconds": _non_negative(cfg.get("sync_seconds", 30), 30.0) or 30.0,
            "timeout_seconds": _non_negative(cfg.get("timeout_seconds", 10), 10.0) or 10.0,
            "skip_backends": skip, "warnings": warnings}


def get_billing_defaults() -> dict:
    """Where a new root agent's billing code comes from.

    Config format in ~/.overcode/config.yaml:
        billing:
          new_agent_code: name      # name | folder | default
          default_code: general     # the code ``default`` bills to; collapse folds into it

    ``name`` (the default): the code named after the agent, following its
    auto name while only its tree uses it. ``folder``: the git repository's
    name (a worktree's main repository), else the directory's. ``default``:
    ``default_code``. A bad value is ignored with a warning; never raises.

    Returns:
        Dict with ``new_agent_code``, ``default_code`` and ``warnings``.
    """
    warnings: List[str] = []
    cfg = _get_config_value("billing", {})
    if not isinstance(cfg, dict):
        cfg = {}
    mode = cfg.get("new_agent_code", NEW_AGENT_CODE_MODES[0])
    if mode not in NEW_AGENT_CODE_MODES:
        warnings.append(f"billing.new_agent_code: {mode!r} is not one of "
                        f"{', '.join(NEW_AGENT_CODE_MODES)} — using name")
        mode = NEW_AGENT_CODE_MODES[0]
    code = cfg.get("default_code", DEFAULT_BILLING_CODE)
    if isinstance(code, (int, float)) and not isinstance(code, bool):
        code = str(code)
    if not isinstance(code, str) or not code.strip():
        warnings.append(f"billing.default_code: {code!r} is not a billing code "
                        f"— using {DEFAULT_BILLING_CODE}")
        code = DEFAULT_BILLING_CODE
    return {"new_agent_code": mode, "default_code": code.strip(), "warnings": warnings}


def save_billing_defaults(new_agent_code: str, default_code: str) -> None:
    """Save ``billing.new_agent_code`` and ``billing.default_code``, keeping ``billing.codes``."""
    if new_agent_code not in NEW_AGENT_CODE_MODES:
        raise ValueError(f"new_agent_code must be one of {', '.join(NEW_AGENT_CODE_MODES)}")
    default_code = (default_code or "").strip() or DEFAULT_BILLING_CODE
    config = load_config()
    billing = config.get("billing")
    billing = dict(billing) if isinstance(billing, dict) else {}
    billing["new_agent_code"] = new_agent_code
    billing["default_code"] = default_code
    config["billing"] = billing
    save_config(config)


BUDGET_RECLAIM_MODES = ("auto", "manual")


def get_budget_reclaim_mode() -> str:
    """``children.budget_reclaim`` (#546): ``auto`` (default) refunds a
    finished child's unused budget to its parent; ``manual`` leaves it with
    the child until the parent runs ``overcode budget reclaim <child>``, so
    the child can be talked to again without running out."""
    section = _get_config_value("children", {})
    mode = section.get("budget_reclaim", "auto") if isinstance(section, dict) else "auto"
    mode = str(mode).strip().lower()
    return mode if mode in BUDGET_RECLAIM_MODES else "auto"


def save_budget_reclaim_mode(mode: str) -> None:
    """Set ``children.budget_reclaim`` in config.yaml, keeping the rest of ``children:``."""
    if mode not in BUDGET_RECLAIM_MODES:
        raise ValueError(f"budget_reclaim must be one of {BUDGET_RECLAIM_MODES}, not {mode!r}")
    config = load_config()
    children = config.get("children")
    children = dict(children) if isinstance(children, dict) else {}
    children["budget_reclaim"] = mode
    config["children"] = children
    save_config(config)


def get_prefer_claude_messaging() -> bool:
    """``send.prefer_claude_messaging`` (#553, default off): ``overcode send``
    from a Claude Code agent to a Claude Code agent refuses a message, without
    ``--force``, and points the sender at Claude's own SendMessage tool."""
    section = _get_config_value("send", {})
    return isinstance(section, dict) and section.get("prefer_claude_messaging") is True


def save_prefer_claude_messaging(on: bool) -> None:
    """Set ``send.prefer_claude_messaging`` in config.yaml, keeping the rest of ``send:``."""
    config = load_config()
    section = config.get("send")
    section = dict(section) if isinstance(section, dict) else {}
    section["prefer_claude_messaging"] = bool(on)
    config["send"] = section
    save_config(config)


def get_typing_guard_enabled() -> bool:
    """``tui.typing_guard`` (#560, default on): prose typed into the TUI pane by
    mistake is ignored and what its keys changed is put back."""
    section = _get_config_value("tui", {})
    return not (isinstance(section, dict) and section.get("typing_guard") is False)


def save_typing_guard_enabled(on: bool) -> None:
    """Set ``tui.typing_guard`` in config.yaml, keeping the rest of ``tui:``."""
    config = load_config()
    section = config.get("tui")
    section = dict(section) if isinstance(section, dict) else {}
    section["typing_guard"] = bool(on)
    config["tui"] = section
    save_config(config)


NAMING_MAX_LENGTH_DEFAULT = 18
NAMING_COST_CAP_DEFAULT = 10.0  # USD a day for the namer's model calls
_NAMING_KEYS = ("enabled", "advice", "max_length", "rules", "first_after", "rename_every",
                "max_renames", "cost_cap_per_day", "provider", "cli_title")
_NAMING_RULE_KEYS = ("pattern", "max_length", "forbid", "require", "no_repo_prefix",
                     "recent_archived_hours", "llm_check", "warn_humans")
_NAMING_FIRST_AFTER = {"minutes": 5.0}
_NAMING_RENAME_EVERY = {"minutes": 30.0}


def _positive_int(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _regex_or_none(value, where: str, warnings: List[str]) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        warnings.append(f"{where}: should be a regex string — ignored")
        return None
    try:
        re.compile(value)
    except re.error as e:
        warnings.append(f"{where}: invalid regex ({e}) — ignored")
        return None
    return value


def save_naming_enabled(enabled: bool) -> None:
    """Turn auto-naming on or off (``naming.enabled``), keeping the rest of ``naming:``."""
    config = load_config()
    naming = config.get("naming")
    naming = dict(naming) if isinstance(naming, dict) else {}
    naming["enabled"] = bool(enabled)
    config["naming"] = naming
    save_config(config)


# naming: keys whose value is {minutes: N} in config.yaml
_NAMING_MINUTES_KEYS = ("first_after", "rename_every")


def save_naming_setting(key: str, value) -> None:
    """Set one ``naming.<key>`` in config.yaml (the auto-naming dialog),
    keeping the rest of ``naming:``. ``first_after`` and ``rename_every``
    take minutes; ``max_renames`` None removes the cap."""
    config = load_config()
    naming = config.get("naming")
    naming = dict(naming) if isinstance(naming, dict) else {}
    if key in _NAMING_MINUTES_KEYS:
        block = naming.get(key)
        block = dict(block) if isinstance(block, dict) else {}
        block["minutes"] = value
        naming[key] = block
    else:
        naming[key] = value
    config["naming"] = naming
    save_config(config)


def describe_auto_naming(cfg: Optional[dict] = None) -> str:
    """Auto-naming in one line, for the palette, the new-agent dialog, the
    naming lab and ``overcode name policy``."""
    cfg = cfg if cfg is not None else get_naming_config()
    if not cfg.get("enabled"):
        return "off: agents keep the names they are launched with"
    first = cfg.get("first_after") or {}
    minutes = float(first.get("minutes") or 0)
    when = (f"{minutes:g} min after its first prompt" if minutes
            else "as soon as it starts on its first prompt")
    every = float((cfg.get("rename_every") or {}).get("minutes") or 0)
    then = (f"; then re-checked every {every:g} min of work, renamed when the work has moved on"
            if every else "")
    cap = cfg.get("max_renames")
    if every and cap is not None:
        then += f" (at most {cap} auto renames)"
    return f"on: a default name is replaced {when}, following the naming advice{then}"


def get_naming_config() -> dict:
    """Auto-naming and the naming policy (#542, docs/design/auto-naming.md §2a, §6).

    Config format in ~/.overcode/config.yaml:
        naming:
          enabled: false        # the daemon's namer; the policy check runs regardless
          advice: |             # free text: the primary policy, read by the namer
            kebab-case, 1-3 words, what the work is about
          max_length: 18        # the namer's target length
          rules:                # optional deterministic checks on names parents give
            pattern: null       # a regex the name must match
            max_length: null    # a hard limit (none by default)
            forbid: []          # words the name may not contain
            require: null       # a regex the name must contain
            no_repo_prefix: false
            recent_archived_hours: 0   # refuse names archived this recently (0 = off)
            llm_check: false    # ask the summarizer model whether the name follows the advice
            warn_humans: false  # warn (never refuse) a human's -n too
          first_after: {minutes: 5}  # the first name, this long after the agent's
                                # first prompt, once it has started on it
          rename_every: {minutes: 30}  # then a check per this much work (0 = never)
          max_renames: null     # a cap on auto renames per agent (null = none)
          cost_cap_per_day: 10.00
          provider: {...}       # api_type/api_url/model/api_key_var; default: the summarizer: block
          cli_title: true       # keep Claude's own session name (--name, /rename) in step

    Every rule is off unless set: only overcode's name pattern and a name
    already taken are always refused. Unknown keys and bad values are
    ignored with a warning; this never raises.

    Returns:
        Dict with the keys above (``rules`` and ``first_after`` as dicts,
        ``forbid`` a list of lower-cased words) and ``warnings`` (list).
    """
    warnings: List[str] = []
    cfg = _get_config_value("naming", {})
    if not isinstance(cfg, dict):
        warnings.append("naming: should be a mapping — ignored")
        cfg = {}
    for key in cfg:
        if key not in _NAMING_KEYS:
            warnings.append(f"naming: unknown key '{key}' — ignored")

    advice = cfg.get("advice")
    if advice is not None and not isinstance(advice, str):
        warnings.append("naming.advice: should be text — ignored")
        advice = None
    max_length = _positive_int(cfg.get("max_length", NAMING_MAX_LENGTH_DEFAULT))
    if max_length is None:
        warnings.append("naming.max_length: should be a positive number — using "
                        f"{NAMING_MAX_LENGTH_DEFAULT}")
        max_length = NAMING_MAX_LENGTH_DEFAULT

    raw_rules = cfg.get("rules") or {}
    if not isinstance(raw_rules, dict):
        warnings.append("naming.rules: should be a mapping — ignored")
        raw_rules = {}
    for key in raw_rules:
        if key not in _NAMING_RULE_KEYS:
            warnings.append(f"naming.rules: unknown key '{key}' — ignored")
    forbid_raw = raw_rules.get("forbid") or []
    if isinstance(forbid_raw, str):
        forbid_raw = [forbid_raw]
    if not isinstance(forbid_raw, list):
        warnings.append("naming.rules.forbid: should be a list of words — ignored")
        forbid_raw = []
    forbid: List[str] = []
    for word in forbid_raw:
        if isinstance(word, (int, float)) and not isinstance(word, bool):
            word = str(word)
        if not isinstance(word, str) or not word.strip():
            warnings.append(f"naming.rules.forbid: {word!r} is not a word — ignored")
            continue
        if word.strip().lower() not in forbid:
            forbid.append(word.strip().lower())
    rule_max = raw_rules.get("max_length")
    if rule_max is not None:
        rule_max = _positive_int(rule_max)
        if rule_max is None:
            warnings.append("naming.rules.max_length: should be a positive number — ignored")
    rules = {
        "pattern": _regex_or_none(raw_rules.get("pattern"), "naming.rules.pattern", warnings),
        "max_length": rule_max,
        "forbid": forbid,
        "require": _regex_or_none(raw_rules.get("require"), "naming.rules.require", warnings),
        "no_repo_prefix": raw_rules.get("no_repo_prefix") is True,
        "recent_archived_hours": _non_negative(raw_rules.get("recent_archived_hours", 0), 0.0),
        "llm_check": raw_rules.get("llm_check") is True,
        "warn_humans": raw_rules.get("warn_humans") is True,
    }

    raw_first = cfg.get("first_after") or {}
    if not isinstance(raw_first, dict):
        warnings.append("naming.first_after: should be a mapping — ignored")
        raw_first = {}
    for key in raw_first:
        if key not in _NAMING_FIRST_AFTER:
            warnings.append(f"naming.first_after: '{key}' is not used — the first name comes "
                            "first_after.minutes after the agent's first prompt")
    first_after = {k: _non_negative(raw_first.get(k, d), d) for k, d in _NAMING_FIRST_AFTER.items()}
    raw_every = cfg.get("rename_every") or {}
    if not isinstance(raw_every, dict):
        warnings.append("naming.rename_every: should be a mapping like {minutes: 30} — ignored")
        raw_every = {}
    for key in raw_every:
        if key not in _NAMING_RENAME_EVERY:
            warnings.append(f"naming.rename_every: '{key}' is not used — names are re-checked "
                            "every rename_every.minutes of work")
    rename_every = {k: _non_negative(raw_every.get(k, d), d) for k, d in _NAMING_RENAME_EVERY.items()}
    max_renames = cfg.get("max_renames")
    if max_renames is not None and not (isinstance(max_renames, int) and not isinstance(
            max_renames, bool) and max_renames >= 0):
        warnings.append("naming.max_renames: should be a whole number or null — no cap")
        max_renames = None
    provider = cfg.get("provider") if isinstance(cfg.get("provider"), dict) else None
    if cfg.get("provider") is not None and provider is None:
        warnings.append("naming.provider: should be a mapping — using the summarizer: block")

    return {
        "enabled": cfg.get("enabled") is True,
        "advice": (advice or "").strip(),
        "max_length": max_length,
        "rules": rules,
        "first_after": first_after,
        "rename_every": rename_every,
        "max_renames": max_renames,
        "cost_cap_per_day": _non_negative(cfg.get("cost_cap_per_day", NAMING_COST_CAP_DEFAULT),
                                          NAMING_COST_CAP_DEFAULT),
        "provider": provider,
        "cli_title": cfg.get("cli_title") is not False,
        "warnings": warnings,
    }


def get_monitor_daemon_config() -> dict:
    """The monitor daemon's loop interval while nobody is watching.

    With no client attached to the agents tmux session, no fresh TUI
    keypress heartbeat and no TUI touching its attended file, the daemon
    stretches its loop from ``interval_fast`` (2 s) to this many seconds.
    Status history is written on change, so the timeline it keeps for the
    user's return has no holes at this resolution. Read once when the
    daemon starts.

    Config format in ~/.overcode/config.yaml:
        monitor_daemon:
          interval_unattended_seconds: 10   # >= interval_fast
          # (the default is settings.DAEMON.interval_unattended)

    Returns:
        Dict with ``interval_unattended`` (int); a missing or invalid entry,
        or one below ``interval_fast``, falls back to the default.
    """
    from .settings import DAEMON

    cfg = _get_config_value("monitor_daemon", {})
    if not isinstance(cfg, dict):
        cfg = {}
    default = int(DAEMON.interval_unattended)
    try:
        interval = int(cfg.get("interval_unattended_seconds", default))
    except (TypeError, ValueError):
        interval = default
    if interval < DAEMON.interval_fast:
        interval = default
    return {"interval_unattended": interval}


QUOTA_PLANS = ("pro", "max5x", "max20x", "max", "team", "team_premium", "enterprise")
_QUOTA_KEYS = ("enabled", "calibration", "plan", "weekly_usd", "weeks", "poll_minutes", "breaks")


def get_quota_config() -> dict:
    """The subscription quota model (cost model Phase B).

    Config format in ~/.overcode/config.yaml:
        quota:
          enabled: true        # poll subscription usage in the engine; the Q% column
          calibration: false   # opt in: statusline samples from agents overcode launches
          plan: max20x         # pro | max5x | max20x | team | team_premium | enterprise
                               # (detected from Claude Code's login when unset)
          weekly_usd: 1550     # the prior's API-equivalent $ per week (else the plan's)
          weeks: 4             # history the calibration fits (2-8)
          poll_minutes: 5      # usage API poll (at least 5)
          breaks: [2026-05-06] # known limit changes: a window never spans one

    Unknown keys and values of the wrong shape are ignored with a warning;
    this never raises.

    Returns:
        Dict with ``enabled``, ``calibration`` (bools), ``plan`` (str or
        None), ``weekly_usd`` (float or None), ``weeks`` (int),
        ``poll_minutes`` (float), ``breaks`` (epoch seconds) and
        ``warnings``.
    """
    warnings: List[str] = []
    cfg = _get_config_value("quota", {})
    if not isinstance(cfg, dict):
        warnings.append("quota: should be a mapping — ignored")
        cfg = {}
    for key in cfg:
        if key not in _QUOTA_KEYS:
            warnings.append(f"quota: unknown key '{key}' — ignored")
    plan = cfg.get("plan")
    if plan is not None and plan not in QUOTA_PLANS:
        warnings.append(f"quota.plan: {plan!r} is not one of {', '.join(QUOTA_PLANS)} — ignored")
        plan = None
    usd = cfg.get("weekly_usd")
    if usd is not None and (isinstance(usd, bool) or not isinstance(usd, (int, float)) or usd <= 0):
        warnings.append("quota.weekly_usd: should be a positive number — ignored")
        usd = None
    try:
        weeks = int(cfg.get("weeks", 4))
    except (TypeError, ValueError):
        weeks = 4
    poll = _non_negative(cfg.get("poll_minutes", 5), 5.0)
    breaks, bad = _quota_breaks(cfg.get("breaks"))
    warnings.extend(bad)
    return {
        "enabled": cfg.get("enabled", True) is not False,
        "calibration": cfg.get("calibration", False) is True,
        "plan": plan,
        "weekly_usd": float(usd) if usd is not None else None,
        "weeks": min(max(weeks, 2), 8),
        "poll_minutes": max(5.0, poll),
        "breaks": breaks,
        "warnings": warnings,
    }


def _quota_breaks(raw) -> Tuple[List[float], List[str]]:
    """``quota.breaks`` as epoch seconds (local midnight of each date), and warnings."""
    from datetime import date, datetime

    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], ["quota.breaks: should be a list of dates — ignored"]
    out: List[float] = []
    warnings: List[str] = []
    for item in raw:
        try:
            if isinstance(item, datetime):
                out.append(item.timestamp())
            elif isinstance(item, date):
                out.append(datetime(item.year, item.month, item.day).timestamp())
            else:
                out.append(datetime.fromisoformat(str(item)).timestamp())
        except (TypeError, ValueError, OverflowError):
            warnings.append(f"quota.breaks: {item!r} is not a date — ignored")
    return out, warnings


def set_quota_calibration(on: bool) -> None:
    """Turn the statusline calibration samples on or off in config.yaml."""
    config = load_config()
    quota = config.get("quota")
    if not isinstance(quota, dict):
        quota = {}
    quota["calibration"] = bool(on)
    config["quota"] = quota
    save_config(config)


def get_sisters_config() -> List[dict]:
    """Get sister instance configuration for cross-machine monitoring.

    Config format in ~/.overcode/config.yaml:
        sisters:
          - name: "macbook-pro"
            url: "http://localhost:15337"
          - name: "desktop"
            url: "http://localhost:25337"
            api_key: "secret"
            ssh: "user@desktop"        # optional: enables tmux attach + auto-provisioning
            tmux_session: "agents"     # optional: remote tmux session name (default: "agents")

    Returns:
        List of dicts with name, url, and optional api_key/ssh/tmux_session. Empty list if unconfigured.
    """
    sisters = _get_config_value("sisters", [])
    if not isinstance(sisters, list):
        return []

    result = []
    for s in sisters:
        if not isinstance(s, dict):
            continue
        name = s.get("name")
        url = s.get("url")
        if not name or not url:
            continue
        entry = {"name": name, "url": url.rstrip("/")}
        api_key = s.get("api_key")
        if api_key:
            entry["api_key"] = api_key
        # SSH connectivity (optional)
        ssh = s.get("ssh")
        if ssh:
            entry["ssh"] = ssh
        tmux_session = s.get("tmux_session")
        if tmux_session:
            entry["tmux_session"] = tmux_session
        result.append(entry)

    return result


def get_sister_by_name(name: str) -> Optional[dict]:
    """Look up a sister config by name.

    Returns:
        Sister config dict (name, url, optional api_key) or None if not found.
    """
    for sister in get_sisters_config():
        if sister["name"] == name:
            return sister
    return None
