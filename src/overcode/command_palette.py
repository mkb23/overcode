"""
Command palette registry and matcher (#482).

Pure logic, no Textual: the list of commands the palette offers, how their
keys are labelled, how each stateful command reports its states, and the
fuzzy matcher that ranks them. The widget in tui_widgets/command_palette.py
only draws what this module decides.

Keys are never written here. They are read from the effective keymap
(keymap.py: SupervisorTUI.BINDINGS plus the key preset and the user's
overrides, #510) at runtime, so the palette cannot drift from what a key
actually does.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple


# ---------------------------------------------------------------------------
# States
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class StateView:
    """What a stateful command is set to right now.

    `options` is the cycle in order and `current` indexes it. A stepper with
    no fixed cycle (the baseline) has one option — its value — at index 0.
    `current` is None when the state is unknown or does not apply (no agent
    focused, no heartbeat configured).
    """
    options: Tuple[str, ...]
    current: Optional[int]
    note: str = ""  # e.g. the agent a per-agent state belongs to

    @property
    def current_label(self) -> Optional[str]:
        if self.current is None or not (0 <= self.current < len(self.options)):
            return None
        return self.options[self.current]


OFF_ON = ("off", "on")


def _toggle(value: Optional[bool], note: str = "") -> StateView:
    return StateView(OFF_ON, None if value is None else int(bool(value)), note)


def _cycle(options: Sequence[str], value: Any, values: Optional[Sequence[Any]] = None) -> StateView:
    values = list(values) if values is not None else list(options)
    try:
        idx: Optional[int] = values.index(value)
    except ValueError:
        idx = None
    return StateView(tuple(options), idx)


def _focused_session(app: Any):
    """The focused agent's Session, or None (jobs view, no agents)."""
    if getattr(app, "tui_mode", "agents") != "agents":
        return None
    try:
        widget = app._get_focused_widget()
    except Exception:
        return None
    return getattr(widget, "session", None)


def _widget_shown(app: Any, widget_id: str) -> Optional[bool]:
    try:
        return bool(app.query_one(f"#{widget_id}").display)
    except Exception:
        return None


def _agent_toggle(attr: str) -> Callable[[Any], StateView]:
    def state(app: Any) -> StateView:
        s = _focused_session(app)
        if s is None:
            return _toggle(None)
        return _toggle(bool(getattr(s, attr, False)), s.name)
    return state


def _heartbeat_state(app: Any) -> StateView:
    s = _focused_session(app)
    options = ("running", "paused")
    if s is None or not getattr(s, "heartbeat_enabled", False):
        return StateView(options, None, "no heartbeat" if s is not None else "")
    return StateView(options, int(bool(s.heartbeat_paused)), s.name)


def _detection_state(app: Any) -> StateView:
    s = _focused_session(app)
    options = ("hooks", "polling")
    if s is None:
        return StateView(options, None)
    try:
        from .status_detector_factory import resolve_session_detection_mode
        mode = resolve_session_detection_mode(s, app.detector.mode)
    except Exception:
        return StateView(options, None)
    return StateView(options, options.index(mode) if mode in options else None, s.name)


def _cost_state(app: Any) -> StateView:
    options = ("tokens", "cost", "joules", "quota", "all")
    try:
        level = app.SUMMARY_LEVELS[app.summary_level_index]
        idx = app._match_cost_preset(app._prefs.column_config.get(level, {}))
    except Exception:
        return StateView(options, None)
    return StateView(options, idx)


def _baseline_state(app: Any) -> StateView:
    minutes = getattr(app, "baseline_minutes", 0) or 0
    if minutes == 0:
        label = "now"
    elif minutes % 60 == 0:
        label = f"-{minutes // 60}h"
    elif minutes < 60:
        label = f"-{minutes}m"
    else:
        label = f"-{minutes // 60}h{minutes % 60}m"
    return StateView((label,), 0)


def _summarizer_state(app: Any) -> StateView:
    try:
        return _toggle(bool(app._summarizer.config.enabled))
    except Exception:
        return _toggle(None)


def _budget_reclaim_state(app: Any) -> StateView:
    try:
        from .config import BUDGET_RECLAIM_MODES, get_budget_reclaim_mode
        return _cycle(BUDGET_RECLAIM_MODES, get_budget_reclaim_mode())
    except Exception:
        return StateView(("auto", "manual"), None)


def _prefer_claude_messaging_state(app: Any) -> StateView:
    try:
        from .config import get_prefer_claude_messaging
        return _toggle(get_prefer_claude_messaging())
    except Exception:
        return _toggle(None)


def _transcript_archive_state(app: Any) -> StateView:
    try:
        from .config import get_transcript_archive_config
        return _toggle(get_transcript_archive_config()["enabled"])
    except Exception:
        return _toggle(None)


def _auto_naming_state(app: Any) -> StateView:
    try:
        from .config import get_naming_config
        return _toggle(bool(get_naming_config()["enabled"]))
    except Exception:
        return _toggle(None)


def _web_state(app: Any) -> StateView:
    try:
        from .web_server import is_web_server_running
        return _toggle(is_web_server_running(app.tmux_session))
    except Exception:
        return _toggle(None)


def _sort_state(app: Any) -> StateView:
    prefs = getattr(app, "_prefs", None)
    if prefs is None:
        return StateView(("?",), None)
    from .tui_logic import get_sort_mode_display_name, sort_descending
    label = get_sort_mode_display_name(prefs.sort_mode)
    if prefs.sort_mode != "by_tree":
        label += " ▼" if sort_descending(prefs.sort_mode, prefs.sort_reversed) else " ▲"
    return StateView((label,), 0)


def _sort_direction_state(app: Any) -> StateView:
    prefs = getattr(app, "_prefs", None)
    options = ("▲ asc", "▼ desc")
    if prefs is None or prefs.sort_mode == "by_tree":
        return StateView(options, None, "tree order" if prefs is not None else "")
    from .tui_logic import sort_descending
    return StateView(options, int(sort_descending(prefs.sort_mode, prefs.sort_reversed)))


def _notifications_state(app: Any) -> StateView:
    options = ("off", "sound", "banner", "both")
    try:
        return _cycle(options, app._notifier.mode)
    except Exception:
        return StateView(options, None)


def _swarm_detail_state(app: Any) -> StateView:
    options = ("off", "groups", "needs you")
    modes = ("off", "groups", "needs_you")
    mode = getattr(app, "swarm_detail", None)
    return StateView(options, modes.index(mode) if mode in modes else None)


def _status_theme_state(app: Any) -> StateView:
    """The preset, "+" marked when lights are changed (status_theme)."""
    try:
        from .status_theme import PRESET_NAMES, active_theme
        theme = active_theme()
        names = tuple(theme.label() if n == theme.preset else n for n in PRESET_NAMES)
        return _cycle(names, theme.label())
    except Exception:
        return StateView(("classic",), None)


def _key_preset_state(app: Any) -> StateView:
    try:
        from .keymap import active, list_presets
        km = getattr(app, "keymap", None) or active()
        return _cycle(tuple(list_presets()), km.preset)
    except Exception:
        return StateView(("default",), None)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PaletteCommand:
    """One command the palette can run.

    action:   the SupervisorTUI action name (method `action_<name>`).
    title:    what the palette shows; nouns for toggles ("Timeline"),
              since the state column already says off/on.
    keywords: extra words the matcher accepts but does not display.
    state:    reports the current state; None for one-shot commands.
    agent:    acts on the focused agent (its state is that agent's).
    """
    action: str
    title: str
    category: str
    keywords: str = ""
    state: Optional[Callable[[Any], StateView]] = field(default=None, compare=False)
    agent: bool = False

    @property
    def repeatable(self) -> bool:
        """Safe to run with the palette left open (Tab): changes a setting
        in place and opens nothing."""
        return self.state is not None


CATEGORIES = (
    "Navigate", "View", "Display", "Agent", "Send to agent",
    "Daemons", "Settings", "App",
)

_C = PaletteCommand

COMMANDS: Tuple[PaletteCommand, ...] = (
    # Navigate
    _C("jump_to_agent", "Jump to agent…", "Navigate", "switch go find goto"),
    _C("jump_to_attention", "Next agent needing you", "Navigate", "bell red stalled waiting"),
    _C("focus_next_session", "Next agent", "Navigate", "down"),
    _C("focus_previous_session", "Previous agent", "Navigate", "up"),
    _C("filter_by_tag", "Filter agents by tag…", "Navigate", "tags"),
    _C("toggle_tui_mode", "Agents / jobs view", "Navigate", "jobs mode",
       state=lambda app: _cycle(("agents", "jobs"), getattr(app, "tui_mode", "agents"))),
    _C("cycle_focal_repo", "Cycle focal repo", "Navigate", "workspace directory", agent=True),

    # View — panels and layout
    _C("toggle_timeline", "Timeline", "View", "tl history bar",
       state=lambda app: _toggle(_widget_shown(app, "timeline"))),
    _C("toggle_daemon", "Daemon panel", "View", "logs supervisor monitor",
       state=lambda app: _toggle(_widget_shown(app, "daemon-panel"))),
    _C("toggle_tui_log", "TUI diagnostic log", "View", "debug logs",
       state=lambda app: _toggle(_widget_shown(app, "tui-log-panel"))),
    _C("toggle_column_headers", "Column headers", "View", "header row",
       state=lambda app: _toggle(getattr(getattr(app, "_prefs", None), "show_column_headers", None))),
    _C("toggle_copy_mode", "Copy mode", "View", "mouse select clipboard text",
       state=lambda app: _toggle(getattr(app, "_copy_mode", False))),
    _C("resize_focused_window", "Resize agent to pane", "View", "fit size", agent=True),
    _C("split_grow", "Grow monitor pane", "View", "split bigger taller wider resize"),
    _C("split_shrink", "Shrink monitor pane", "View", "split smaller shorter narrower resize"),
    _C("toggle_help", "Help and status legend", "View", "keyboard shortcuts cheat sheet"),

    # Display — what the agent list shows
    _C("cycle_summary", "Summary detail", "Display", "level verbosity",
       state=lambda app: _cycle(app.SUMMARY_LEVELS, getattr(app, "summary_level_index", None),
                                range(len(app.SUMMARY_LEVELS)))),
    _C("cycle_summary_content", "Summary content", "Display", "ai orders annotation heartbeat result",
       state=lambda app: _cycle(("short", "context", "orders", "note", "beat", "cmd", "result"),
                                getattr(app, "summary_content_mode", None),
                                app.SUMMARY_CONTENT_MODES)),
    _C("choose_sort", "Sort agents by…", "Display", "order column", state=_sort_state),
    _C("reverse_sort", "Reverse sort", "Display", "order direction ascending descending flip",
       state=_sort_direction_state),
    _C("toggle_cost_display", "Cost units", "Display", "tokens dollars joules energy money quota subscription",
       state=_cost_state),
    _C("cycle_timeline_hours", "Timeline scope", "Display", "hours range window",
       state=lambda app: _cycle(tuple(f"{h}h" for h in app.TIMELINE_PRESETS),
                                getattr(getattr(app, "_prefs", None), "timeline_hours", None),
                                app.TIMELINE_PRESETS)),
    _C("baseline_back", "Baseline 15 min earlier", "Display", "mean spin back", state=_baseline_state),
    _C("baseline_forward", "Baseline 15 min later", "Display", "mean spin forward", state=_baseline_state),
    _C("baseline_reset", "Reset baseline to now", "Display", "mean spin", state=_baseline_state),
    _C("toggle_show_terminated", "Show killed agents", "Display", "terminated ghost",
       state=lambda app: _toggle(getattr(app, "show_terminated", None))),
    _C("toggle_hide_asleep", "Hide sleeping agents", "Display", "asleep",
       state=lambda app: _toggle(getattr(app, "hide_asleep", None))),
    _C("toggle_show_done", "Show done child agents", "Display", "finished children",
       state=lambda app: _toggle(getattr(app, "show_done", None))),
    # ← / → / X: one tree view over every agent kind (overcode children and
    # 🌙 background sessions in tree sort, delegated work in any sort)
    _C("expand_swarm", "Expand row / step in", "Display",
       "expand unfold right children tree delegated work subagents workflow "
       "background swarm rows drill", agent=True),
    _C("collapse_swarm", "Collapse row / to parent", "Display",
       "collapse fold left children tree delegated work subagents workflow "
       "background swarm rows up", agent=True),
    _C("toggle_expand_all", "Expand / collapse all", "Display",
       "expand collapse fold unfold everything children tree delegated work subagents swarm"),
    _C("toggle_collapse_children", "Fold / unfold row", "Display",
       "collapse expand toggle children tree delegated work", agent=True),
    _C("cycle_swarm_detail", "Delegated work detail", "Display",
       "swarm subagents workflow groups needs you orange auto expand off cycle",
       state=_swarm_detail_state),
    _C("toggle_monochrome", "Monochrome", "Display", "black white colour color ansi",
       state=lambda app: _toggle(getattr(app, "monochrome", None))),
    _C("toggle_emoji_free", "Emoji-free", "Display", "ascii",
       state=lambda app: _toggle(getattr(app, "emoji_free", None))),
    _C("toggle_theme", "Theme", "Display", "light dark mode colour color scheme background",
       state=lambda app: _cycle(("dark", "light"), getattr(app, "ui_theme", None))),
    _C("cycle_status_theme", "Status colours", "Display",
       "theme light lights colour color blind colorblind calm classic shapes palette emoji glyph",
       state=_status_theme_state),
    _C("open_column_config", "Configure columns…", "Display", "fields"),
    _C("toggle_activity_recording", "Record activity (usage log)", "Settings",
       "privacy pause telemetry journey keys incognito",
       state=lambda app: _toggle(None if not getattr(app, "_activity", None) or not app._activity.enabled
                                 else not app._activity.paused)),

    # Agent — acts on the focused agent
    _C("open_overagent", "Overagent: ask overcode…", "Navigate",
       "assistant help advice ask chat configure claude"),
    _C("open_journey", "Your journey…", "Navigate",
       "learn learning progress tips skills achievements tutorial discover"),
    _C("new_agent", "New agent…", "Agent", "launch create start remote"),
    _C("new_shell", "New shell", "Agent", "bash zsh terminal prompt command line"),
    _C("rename_focused", "Rename agent…", "Agent", "name", agent=True),
    # "Let overcode name this agent" is one cell too wide for the palette
    _C("name_by_overcode", "Let overcode name it", "Agent",
       "this agent auto naming rename unlock namer", agent=True),
    _C("keep_name", "Keep this name", "Agent", "lock naming rename human", agent=True),
    _C("fork_focused", "Fork agent", "Agent", "clone copy child", agent=True),
    _C("new_agent_in_worktree", "New agent in worktree…", "Agent",
       "git branch sibling fresh clear context checkout parallel", agent=True),
    _C("restart_focused", "Restart agent", "Agent", "revive", agent=True),
    _C("revive_dead_agents", "Revive all dead agents", "Agent",
       "restart resume reboot terminated killed dead crashed bulk restore recover bring back"),
    _C("kill_focused", "Kill / clean up agent", "Agent", "stop delete remove", agent=True),
    # Palette-only, confirmed by running it twice (#520)
    _C("release_focused", "Release from parent", "Agent",
       "child free emancipate detach orphan independent root coming of age report "
       "oversight unparent", agent=True),
    # 🌙 Claude background sessions (0.6.1 phase 3): Enter and x on the row
    # attach and stop; removing is here only
    _C("attach_background_session", "Attach background session", "Agent",
       "claude attach bg moon open", agent=True),
    _C("stop_background_session", "Stop background session", "Agent",
       "claude stop bg moon kill", agent=True),
    _C("remove_background_session", "Remove background session", "Agent",
       "claude rm bg moon delete", agent=True),
    _C("sync_to_main_and_clear", "Sync to main and clear", "Agent", "git reset", agent=True),
    _C("toggle_sleep", "Sleep", "Agent", "asleep wake pause", state=_agent_toggle("is_asleep"), agent=True),
    _C("toggle_heartbeat_pause", "Heartbeat", "Agent", "hb pause resume", state=_heartbeat_state, agent=True),
    _C("configure_heartbeat", "Heartbeat config…", "Agent", "interval instruction", agent=True),
    _C("focus_standing_orders", "Standing orders…", "Agent", "instructions", agent=True),
    _C("focus_human_annotation", "Annotation…", "Agent", "note comment", agent=True),
    _C("edit_agent_value", "Agent value…", "Agent", "priority", agent=True),
    _C("edit_cost_budget", "Cost budget…", "Agent", "money limit dollars", agent=True),
    # #538: the palette lists the fleet's tags (add) or the agent's (remove)
    _C("add_tag", "Add tag…", "Agent", "tags label group hashtag", agent=True),
    _C("remove_tag", "Remove tag…", "Agent", "tags untag label group delete clear", agent=True),
    _C("set_billing_code", "Rebill this agent…", "Agent",
       "billing code rebill client charge spend ledger account", agent=True),
    _C("reset_trip", "Reset trip counter", "Agent",
       "trip meter zero spend cost tokens energy quota odometer since", agent=True),
    _C("reset_trip_tree", "Reset trip + children", "Agent",
       "trip meter zero spend cost tree subtree descendants odometer since", agent=True),
    _C("reset_trip_all", "Reset all trip counters", "Agent",
       "trip meter zero spend cost every fleet odometer since"),
    _C("toggle_enhanced_context", "Enhanced context", "Agent", "hook inject",
       state=_agent_toggle("enhanced_context_enabled"), agent=True),
    _C("toggle_hook_detection", "Status detection", "Agent", "hooks polling mode",
       state=_detection_state, agent=True),
    _C("open_instruction_history", "Instruction history…", "Agent", "sent previous", agent=True),

    # Send to agent — keystrokes forwarded to the focused agent's pane
    _C("focus_command_bar", "Send instruction…", "Send to agent", "message prompt type", agent=True),
    _C("send_enter_to_focused", "Approve (send Enter)", "Send to agent", "yes accept confirm", agent=True),
    _C("send_escape_to_focused", "Interrupt (send Esc)", "Send to agent", "cancel stop", agent=True),
    _C("send_1_to_focused", "Send 1", "Send to agent", "option choice number", agent=True),
    _C("send_2_to_focused", "Send 2", "Send to agent", "option choice number", agent=True),
    _C("send_3_to_focused", "Send 3", "Send to agent", "option choice number", agent=True),
    _C("send_4_to_focused", "Send 4", "Send to agent", "option choice number", agent=True),
    _C("send_5_to_focused", "Send 5", "Send to agent", "option choice number", agent=True),
    _C("send_ctrl_o_to_focused", "Send Ctrl+O", "Send to agent", "passthru expand", agent=True),

    # Daemons and services
    _C("toggle_summarizer", "AI summarizer", "Daemons", "openai summary", state=_summarizer_state),
    _C("open_summary_prompt_lab", "AI summary prompts…", "Daemons", "summarizer edit tune lab"),
    _C("toggle_auto_naming", "Auto-naming", "Daemons",
       "names namer rename default name auto-name agents after work", state=_auto_naming_state),
    _C("open_naming_lab", "Naming lab…", "Daemons", "names advice auto-naming namer tune"),
    _C("toggle_web_server", "API server (sisters)", "Daemons", "web server http api sister", state=_web_state),
    _C("cycle_notifications", "macOS notifications", "Daemons", "sound banner alert",
       state=_notifications_state),
    _C("supervisor_start", "Start supervisor daemon", "Daemons", "run"),
    _C("supervisor_stop", "Stop supervisor daemon", "Daemons", "halt"),
    _C("monitor_restart", "Restart monitor daemon", "Daemons", "reload"),

    # Settings dialogs
    _C("open_new_agent_defaults", "New agent defaults…", "Settings", "launch config"),
    _C("open_skills", "Skill profiles…", "Settings", "skills plugins library pin folder"),
    _C("open_billing_codes", "Billing codes & spend…", "Settings",
       "spend ledger cost bill rename merge bulk collapse client account money month"),
    _C("open_sister_selection", "Sister visibility…", "Settings", "remote hosts machines"),
    _C("open_tmux_config", "Tmux toggle key…", "Settings", "split pane focus"),
    _C("open_passthru_config", "Passthru keys…", "Settings", "forward ctrl"),
    _C("open_status_colours", "Status colours…", "Settings",
       "theme light lights colour color blind colorblind custom glyph emoji legend"),
    _C("toggle_budget_reclaim", "Budget reclaim", "Settings",
       "refund child budget finished done return parent manual auto spend money",
       state=_budget_reclaim_state),
    _C("toggle_prefer_claude_messaging", "Prefer SendMessage", "Settings",
       "overcode send refuse force claude to claude message passing teammate agents",
       state=_prefer_claude_messaging_state),
    _C("toggle_transcript_archive", "Transcript archive", "Settings",
       "keep claude transcripts copy history sessions jsonl capture sweep",
       state=_transcript_archive_state),
    _C("open_auto_naming_settings", "Auto-naming settings…", "Settings",
       "names namer rename auto-name first name re-check every minutes cap cost title"),
    _C("open_agent_visibility", "Agent visibility…", "Settings",
       "show hide killed terminated ghost sleeping asleep done children subagents "
       "delegated work finished failures rows seconds swarm"),

    # App, not Settings: it rewrites the user's keys, so `overcode view
    # toggle` (agents) may not run it.
    _C("cycle_key_preset", "Key preset", "App",
       "keymap keybindings shortcuts vscode bindings remap settings", state=_key_preset_state),
    # The typing guard (#560): App, not Settings, so `overcode view toggle`
    # (which agents may run) can neither switch off the person's guard nor
    # undo what the person changed.
    _C("undo_last_change", "Undo last change", "App",
       "undo revert back restore previous setting toggle ctrl+z mistake"),
    _C("toggle_typing_guard", "Typing guard", "App",
       "prose typing typed keys wrong pane focus protect ignore mistake undo",
       state=lambda app: _toggle(getattr(app, "_typing_enabled", None))),
    _C("quit", "Quit", "App", "exit close detach"),
    # After Quit: they share "exit"/"close", and ties go to registry order,
    # so the everyday quit stays the first answer.
    _C("shutdown_overcode", "Shut down overcode", "App",
       "stop everything exit quit close terminate end halt kill all agents daemons "
       "tmux power off teardown wind down"),
)

COMMANDS_BY_ACTION: Dict[str, PaletteCommand] = {c.action: c for c in COMMANDS}


# ---------------------------------------------------------------------------
# The typing guard (#560)
# ---------------------------------------------------------------------------
#
# Every action a key runs is either reversible or one of these. Reversible
# means a stateful command (it has `state`, so undo can put it back),
# navigation (the guard puts the chosen agent back), or opening a dialog
# (the guard closes it). The rest act outside the TUI with no confirmation
# of their own: a key for one of them in the middle of a typing run waits
# for the run to settle, and is dropped if the run turns out to be typing.
# (Kill, restart, sync and the daemons ask for a second press already.)
IRREVERSIBLE_ACTIONS = frozenset({
    "quit",
    "open_overagent",           # launches one, or hands it the keyboard
    "new_shell",
    "open_journey",             # its panel opens later, from a worker
    "monitor_restart",
    "send_enter_to_focused",
    "send_escape_to_focused",
    "send_ctrl_o_to_focused",
    "send_1_to_focused", "send_2_to_focused", "send_3_to_focused",
    "send_4_to_focused", "send_5_to_focused",
    "attach_background_session",  # hands the bottom pane the keyboard
    "reset_trip", "reset_trip_tree", "reset_trip_all",
    "name_by_overcode", "keep_name",
    "cycle_focal_repo",
})
# One-shots only in the jobs view, where they act with no second press
# (kill the job, clear finished jobs).
IRREVERSIBLE_IN_JOBS = frozenset({"kill_focused", "sync_to_main_and_clear"})

# Undo runs a stateful command again until its state is back. These run
# another command instead, since running them again is not their inverse.
UNDO_INVERSES: Dict[str, str] = {
    "baseline_back": "baseline_forward",
    "baseline_forward": "baseline_back",
    "baseline_reset": "baseline_back",
    "split_grow": "split_shrink",
    "split_shrink": "split_grow",
    "toggle_expand_all": "toggle_expand_all",
}
# No state to read back: undone by running the inverse once.
STATELESS_UNDO = frozenset({"split_grow", "split_shrink", "toggle_expand_all"})


# Commands the palette handles itself by switching list rather than closing.
MODE_SWITCHES = {"jump_to_agent": "agents", "filter_by_tag": "tags", "choose_sort": "sort",
                 "add_tag": "tag_add", "remove_tag": "tag_remove"}


# ---------------------------------------------------------------------------
# Sort choices (#487)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SortChoice:
    """One row of the sort picker (S): a column, or tree order.

    `descending` is the direction choosing it would sort — the current
    direction for the active row, since choosing it again reverses.
    """
    mode: str
    name: str
    header: str = ""
    description: str = ""
    active: bool = False
    descending: bool = False


TREE_CHOICE_DESCRIPTION = "Parents with their children indented beneath (← / → fold)"
TAG_CHOICE_DESCRIPTION = "Grouped by first tag, untagged last (# adds a tag)"


def sort_choices(sort_mode: str, sort_reversed: bool) -> List[SortChoice]:
    """Every sortable column in list order, then tag (#538) and tree order."""
    from .summary_columns import SUMMARY_COLUMNS
    from .tui_logic import sort_descending, sort_mode_for_column

    choices: List[SortChoice] = []
    for col in SUMMARY_COLUMNS:
        if col.sort_key is None or col.cli_only:
            continue
        mode = sort_mode_for_column(col.id)
        active = mode == sort_mode
        choices.append(SortChoice(
            mode=mode, name=col.name or col.id, header=col.header,
            description=col.description, active=active,
            descending=sort_descending(mode, sort_reversed) if active else col.sort_desc,
        ))
    tag_active = sort_mode == "by_tag"
    choices.append(SortChoice(
        mode="by_tag", name="Tag", description=TAG_CHOICE_DESCRIPTION, active=tag_active,
        descending=sort_descending("by_tag", sort_reversed) if tag_active else False,
    ))
    choices.append(SortChoice(
        mode="by_tree", name="Tree", description=TREE_CHOICE_DESCRIPTION,
        active=sort_mode == "by_tree",
    ))
    return choices


def filter_sort_choices(choices: Sequence[SortChoice], query: str) -> List[Tuple[SortChoice, Tuple[int, ...]]]:
    """Choices matching `query`, best first, with name positions to light.

    Each word must match the name (fuzzily, as commands do) or appear in
    the header code or description; an exact header ("cpu", "tok") ranks
    first.
    """
    query = query.strip()
    if not query:
        return [(c, ()) for c in choices]
    words = query.split()
    scored = []
    for i, c in enumerate(choices):
        total, positions = 0, set()
        for w in words:
            m = fuzzy_match(w, c.name)
            if c.header and w.lower() == c.header.lower():
                total += 2000
            elif m is not None:
                total += m[0]
                positions.update(m[1])
            elif w.lower() in f"{c.header} {c.description}".lower():
                total += 300
            else:
                total = None
                break
        if total is not None:
            scored.append((-total, i, c, tuple(sorted(positions))))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [(c, pos) for _, _, c, pos in scored]


# ---------------------------------------------------------------------------
# Key labels
# ---------------------------------------------------------------------------

_KEY_LABELS = {
    "left_square_bracket": "[", "right_square_bracket": "]", "backslash": "\\",
    "question_mark": "?", "colon": ":", "dollar_sign": "$", "comma": ",",
    "full_stop": ".", "less_than_sign": "<", "greater_than_sign": ">",
    "equals_sign": "=", "minus": "-", "slash": "/",
    "down": "↓", "up": "↑", "left": "←", "right": "→",
    "enter": "Enter", "escape": "Esc", "tab": "Tab", "space": "Space",
    "at": "@", "number_sign": "#", "circumflex_accent": "^", "plus": "+",
    "vertical_line": "|", "apostrophe": "'", "semicolon": ";", "ampersand": "&",
    "asterisk": "*", "exclamation_mark": "!", "tilde": "~", "grave_accent": "`",
    "underscore": "_", "percent_sign": "%", "quotation_mark": '"',
    "left_parenthesis": "(", "right_parenthesis": ")",
    "left_curly_bracket": "{", "right_curly_bracket": "}",
    "pageup": "PgUp", "pagedown": "PgDn", "home": "Home", "end": "End",
    "backspace": "Bksp", "delete": "Del",
}


def key_label(key: str) -> str:
    """Display form of a Textual key name: `ctrl+p` → `^P`, `comma` → `,`."""
    if key.startswith("ctrl+"):
        rest = key_label(key[len("ctrl+"):])
        return "^" + (rest.upper() if len(rest) == 1 else rest)
    if key.startswith("shift+"):
        rest = key_label(key[len("shift+"):])
        return "⇧" + (rest.upper() if len(rest) == 1 else rest)
    if key.startswith("alt+"):
        return "M-" + key_label(key[len("alt+"):])
    if key in _KEY_LABELS:
        return _KEY_LABELS[key]
    if len(key) > 1 and key[0] == "f" and key[1:].isdigit():
        return key.upper()
    return key


def keys_by_action(bindings: Iterable[Any]) -> Dict[str, List[str]]:
    """Map each action to its key labels, in binding order (`j` before `↓`)."""
    out: Dict[str, List[str]] = {}
    for b in bindings:
        key, action = (b[0], b[1]) if isinstance(b, tuple) else (b.key, b.action)
        for k in key.split(","):
            out.setdefault(action, []).append(key_label(k.strip()))
    return out


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def fuzzy_match(query: str, text: str) -> Optional[Tuple[int, Tuple[int, ...]]]:
    """Score `query` against `text`; None when it does not match.

    Two ways to match, VSCode-style:
      - a contiguous substring ("mary" in Summary), scored higher at a word
        start and higher still at the very start;
      - word prefixes: each character either starts a word or directly
        follows the previous matched character, so "sd" and "sumdet" find
        Summary detail but "sum" does not find "Stop supervisor daemon".
    Returns (score, positions) — positions index `text` for highlighting.
    """
    if not query:
        return (0, ())
    q, t = query.lower(), text.lower()

    def word_start(i: int) -> bool:
        return i == 0 or (not t[i - 1].isalnum() and t[i].isalnum()) or (
            text[i].isupper() and text[i - 1].islower())

    best = None
    start = t.find(q)
    while start != -1:
        score = 1000 - start + (400 if word_start(start) else 0) + (200 if start == 0 else 0)
        if best is None or score > best[0]:
            best = (score, tuple(range(start, start + len(q))))
        start = t.find(q, start + 1)
    if best is not None:
        return best

    # Word-prefix match: depth-first, trying the earliest candidate first
    # (titles are short and queries shorter, so this stays tiny).
    def search(qi: int, prev: int) -> Optional[List[int]]:
        if qi == len(q):
            return []
        j = t.find(q[qi], prev + 1)
        while j != -1:
            if j == prev + 1 or word_start(j):
                rest = search(qi + 1, j)
                if rest is not None:
                    return [j] + rest
            j = t.find(q[qi], j + 1)
        return None

    found = search(0, -1)
    if found is None or not word_start(found[0]):
        return None
    words = sum(1 for p in found if word_start(p))
    return (600 - 20 * words - found[0], tuple(found))


@dataclass(frozen=True)
class Match:
    command: PaletteCommand
    positions: Tuple[int, ...] = ()  # into command.title
    by_key: bool = False             # query named this command's key


def rank_commands(
    commands: Sequence[PaletteCommand],
    query: str,
    keymap: Dict[str, List[str]],
) -> List[Match]:
    """Commands matching `query`, best first.

    Space-separated words must all match; each is tried against the title
    (highlighted) and then the category and keywords (not highlighted).
    A query that is exactly one of a command's keys, case-sensitively,
    puts that command first — so "S" answers "what does S do?" and "$"
    finds the cost cycle, which no title contains.
    """
    query = query.strip()
    if not query:
        return [Match(c) for c in commands]
    order = {c.action: i for i, c in enumerate(commands)}
    scored: List[Tuple[int, int, Match]] = []
    words = query.split()
    # "^n" names the same key as "^N"; every other key is case-sensitive.
    key_query = "^" + query[1:].upper() if query.startswith("^") and len(query) > 1 else query
    for cmd in commands:
        if key_query in keymap.get(cmd.action, ()):
            scored.append((10_000, order[cmd.action], Match(cmd, (), by_key=True)))
            continue
        total: Optional[int] = 0
        positions: set = set()
        extra = f"{cmd.category} {cmd.keywords}".lower()
        for w in words:
            m = fuzzy_match(w, cmd.title)
            if m is not None:
                total += m[0]
                positions.update(m[1])
            elif w.lower() in extra:  # keywords match as substrings only
                total += 300
            else:
                total = None
                break
        if total is None:
            continue
        scored.append((total, order[cmd.action], Match(cmd, tuple(sorted(positions)))))
    scored.sort(key=lambda s: (-s[0], s[1]))
    return [m for _, _, m in scored]
