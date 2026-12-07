"""
View action methods for TUI.

Handles display settings, toggles, and visual modes.
"""

from textual.css.query import NoMatches


def _toggle_widget(tui, widget_id: str, widget_class, pref_attr: str, label: str, on_show=None) -> None:
    """Toggle a widget's display visibility, save preference, and notify.

    Args:
        tui: The SupervisorTUI instance
        widget_id: CSS selector ID (e.g. "timeline")
        widget_class: The widget class for query_one type check
        pref_attr: Attribute name on tui._prefs to persist the state
        label: Human-readable label for the notification (e.g. "Timeline")
        on_show: Optional callback(widget) called when widget becomes visible
    """
    try:
        widget = tui.query_one(f"#{widget_id}", widget_class)
        widget.display = not widget.display
        setattr(tui._prefs, pref_attr, widget.display)
        tui._save_prefs()
        if widget.display and on_show:
            on_show(widget)
        state = "shown" if widget.display else "hidden"
        tui.notify(f"{label} {state}", severity="information")
    except NoMatches:
        pass


class ViewActionsMixin:
    """Mixin providing view/display actions for SupervisorTUI."""

    def action_toggle_timeline(self) -> None:
        """Toggle timeline visibility."""
        from ..tui_widgets import StatusTimeline
        _toggle_widget(self, "timeline", StatusTimeline, "timeline_visible", "Timeline")

    def action_toggle_help(self) -> None:
        """Toggle help overlay visibility."""
        from ..tui_widgets import HelpOverlay
        try:
            help_overlay = self.query_one("#help-overlay", HelpOverlay)
            if help_overlay.has_class("visible"):
                help_overlay.remove_class("visible")
                self._dialog_did_close()
            else:
                self._dialog_will_open()
                help_overlay.refresh_content()  # keymap may have changed (#510)
                help_overlay.add_class("visible")
                help_overlay.scroll_home(animate=False)
        except NoMatches:
            pass

    def action_resize_focused_window(self) -> None:
        """Resize the focused agent's tmux window to match the bottom pane size.

        Useful when nested tmux windows get the wrong size after terminal resizes.
        For remote agents with SSH, sends resize via the sister API.
        """
        self.split.resize_focused_window(self._get_focused_widget())

    def action_cycle_summary(self) -> None:
        """Cycle through summary detail levels (low, med, high, full)."""
        new_idx = (self.summary_level_index + 1) % len(self.SUMMARY_LEVELS)
        self._set_summary_level(self.SUMMARY_LEVELS[new_idx])

    def _set_summary_level(self, new_level: str) -> None:
        """Show the rows at one detail level (s, overcode view detail)."""
        from ..summary_columns import SIDEBAR_LEVEL
        from ..tui_widgets import SessionSummary
        self.summary_level_index = self.SUMMARY_LEVELS.index(new_level)

        # Push the right per-level overrides to each widget
        overrides = self._prefs.column_config.get(new_level, {})
        for widget in self.query(SessionSummary):
            widget.summary_detail = SIDEBAR_LEVEL if self.sidebar else new_level
            widget.column_overrides = overrides

        # Save preference
        self._prefs.summary_detail = new_level
        self._save_prefs()

        # Update footer and column headers
        self._update_footer()
        self._column_widths_dirty = True
        self._recompute_cell_column_widths()

        self.notify(f"Summary: {new_level}", severity="information")

    def action_cycle_summary_content(self) -> None:
        """Cycle through summary content modes (ai_short ... last_command, result) (#74)."""
        from ..tui_widgets import SessionSummary
        if self.sidebar:
            self.notify("No summary text in the sidebar layout", severity="information")
            return
        modes = self.SUMMARY_CONTENT_MODES
        current_idx = modes.index(self.summary_content_mode) if self.summary_content_mode in modes else 0
        new_idx = (current_idx + 1) % len(modes)
        self.summary_content_mode = modes[new_idx]

        # Save preference (#98)
        self._prefs.summary_content_mode = self.summary_content_mode
        self._save_prefs()

        # Update all session widgets
        for widget in self.query(SessionSummary):
            widget.summary_content_mode = self.summary_content_mode
        self._paint_swarm_rows()  # delegated-work rows map the mode too (render_virtual)

        mode_names = {
            "ai_short": "AI Summary (short)",
            "ai_long": "AI Summary (context)",
            "orders": "Standing Orders",
            "annotation": "Human Annotation",
            "heartbeat": "Heartbeat Instruction",
            "last_command": "Last User Command",
            "result": "Result",
        }
        self.notify(f"{mode_names.get(self.summary_content_mode, self.summary_content_mode)}", severity="information")

    def action_toggle_show_terminated(self) -> None:
        """Toggle showing killed/terminated sessions in the timeline."""
        self.show_terminated = not self.show_terminated
        self._prefs.show_terminated = self.show_terminated
        self._save_prefs()
        self.update_session_widgets()
        self.update_timeline()

        status = "visible" if self.show_terminated else "hidden"
        count = len(self._terminated_sessions)
        if count > 0:
            self.notify(f"Killed sessions: {status} ({count})", severity="information")
        else:
            self.notify(f"Killed sessions: {status}", severity="information")

    def action_toggle_show_done(self) -> None:
        """Toggle showing 'done' child agents (#244); remembered like the
        other visibility settings (owner, 2026-10-18; not since #319)."""
        self.show_done = not self.show_done
        self._prefs.show_done_children = self.show_done
        self._save_prefs()
        self.update_session_widgets()
        self.update_timeline()

        status = "visible" if self.show_done else "hidden"
        done_count = sum(1 for s in self.sessions if getattr(s, 'status', None) == 'done')
        if done_count > 0:
            self.notify(f"Done agents: {status} ({done_count})", severity="information")
        else:
            self.notify(f"Done agents: {status}", severity="information")

    def action_toggle_hide_asleep(self) -> None:
        """Toggle hiding sleeping agents from display."""
        self.hide_asleep = not self.hide_asleep
        self._prefs.hide_asleep = self.hide_asleep
        self._save_prefs()
        self._update_subtitle()
        self.update_session_widgets()
        self.update_timeline()

        # Count sleeping agents
        asleep_count = sum(1 for s in self.sessions if s.is_asleep)
        if self.hide_asleep:
            self.notify(f"Sleeping agents hidden ({asleep_count})", severity="information")
        else:
            self.notify(f"Sleeping agents visible ({asleep_count})", severity="information")

    def action_choose_sort(self) -> None:
        """Open the palette on sort choices: any column, or tree (#61, #487)."""
        if self.tui_mode == "jobs":
            return
        self._open_palette("sort")

    def action_reverse_sort(self) -> None:
        """Flip the current sort's direction (#487)."""
        if self._prefs.sort_mode == "by_tree":
            self.notify("Tree order has no direction", severity="information")
            return
        self.set_sort_mode(self._prefs.sort_mode)

    def set_sort_mode(self, mode: str) -> None:
        """Sort by `mode`; choosing the current sort again reverses it.

        The one entry point for header clicks, the S picker and the palette
        (#487), so all three agree on what "again" means.
        """
        from ..tui_logic import get_sort_mode_display_name, sort_descending

        if mode == self._prefs.sort_mode and mode != "by_tree":
            self._prefs.sort_reversed = not self._prefs.sort_reversed
        else:
            self._prefs.sort_mode = mode
            self._prefs.sort_reversed = False
        self._save_prefs()

        # Re-sort and refresh (update_session_widgets handles focus preservation)
        self._sort_sessions()
        self.update_session_widgets()
        self._update_column_headers()
        self._update_subtitle()

        label = get_sort_mode_display_name(self._prefs.sort_mode)
        if mode != "by_tree":
            label += " ▼" if sort_descending(mode, self._prefs.sort_reversed) else " ▲"
        self.notify(f"Sort: {label}", severity="information")

    def action_toggle_collapse_children(self) -> None:
        """Fold / unfold the focused row, every kind of child at once (→ / ←
        as one key, #244); on a leaf child, its parent's."""
        widget = self._get_focused_widget()
        if widget is None:
            return
        if self.swarm_cursor is not None:
            self.swarm_cursor = None
            self._sync_swarm_rows()
        has, opened, _ = self._node_state(widget)
        parent_id = widget.session.parent_session_id
        if not has and self._tree_mode() and parent_id:
            for parent in self._get_widgets_in_session_order():
                if parent.session.id == parent_id:
                    widget = parent
                    has, opened, _ = self._node_state(widget)
                    break
        if not has:
            self.notify("No children or delegated work to fold", severity="warning")
            return
        self._set_node(widget, not opened)

    def _fold_children(self, session_id: str, fold: bool, notify: bool = True) -> None:
        """Fold (hide) or unfold a parent's children in tree sort, persisted
        (← / →, X and the palette's "Fold / unfold", via the tree model in
        tui_actions/swarm.py)."""
        parent_session = next((s for s in self.sessions if s.id == session_id), None)
        parent_name = parent_session.name if parent_session else session_id[:8]

        if not fold:
            self.collapsed_parents.discard(session_id)
            if notify:
                self.notify(f"Expanded children of {parent_name}", severity="information")
        else:
            self.collapsed_parents.add(session_id)
            # Move focus to the parent so the user isn't left on a now-hidden widget
            widgets = self._get_widgets_in_session_order()
            for i, w in enumerate(widgets):
                if w.session.id == session_id:
                    # The parent stands in while the chosen child is folded
                    # away; unfolding brings the highlight back to the child
                    self.focused_session_index = i
                    break
            if notify:
                self.notify(f"Collapsed children of {parent_name}", severity="information")

        # Persist so the fold survives a TUI restart (#464). Prune ids of
        # agents that no longer exist so the set can't grow without bound.
        known_ids = {s.id for s in self.sessions}
        self._prefs.collapsed_parents = {
            sid for sid in self.collapsed_parents if sid in known_ids
        }
        self._save_prefs()

        # Re-sort and refresh (update_session_widgets handles focus preservation)
        self._sort_sessions()
        self.update_session_widgets()
        self.update_timeline()

    def action_toggle_copy_mode(self) -> None:
        """Toggle mouse capture to allow native terminal text selection.

        When copy mode is ON:
        - Mouse events pass through to terminal
        - You can select text and Cmd+C to copy
        - Press 'y' again to exit copy mode
        """
        if not hasattr(self, '_copy_mode'):
            self._copy_mode = False

        self._copy_mode = not self._copy_mode

        if self._copy_mode:
            # Write escape sequences directly to the driver's file (stderr)
            driver_file = self._driver._file

            # Disable all mouse tracking modes
            driver_file.write("\x1b[?1000l")  # Disable basic mouse tracking
            driver_file.write("\x1b[?1002l")  # Disable cell motion tracking
            driver_file.write("\x1b[?1003l")  # Disable all motion tracking
            driver_file.write("\x1b[?1015l")  # Disable urxvt extended mode
            driver_file.write("\x1b[?1006l")  # Disable SGR extended mode
            driver_file.flush()

            self.notify("COPY MODE - select with mouse, Cmd+C to copy, 'y' to exit", severity="warning")
        else:
            # Re-enable mouse support using driver's method
            self._driver._mouse = True
            self._driver._enable_mouse_support()
            self.refresh()
            self.notify("Copy mode OFF", severity="information")

    def action_baseline_back(self) -> None:
        """Move baseline back by 15 minutes (max 180 = 3 hours)."""
        new_baseline = min(self.baseline_minutes + 15, 180)
        self.baseline_minutes = new_baseline
        self._prefs.baseline_minutes = new_baseline
        self._save_prefs()
        self._notify_baseline_change()

    def action_baseline_forward(self) -> None:
        """Move baseline forward by 15 minutes (min 0 = now)."""
        new_baseline = max(self.baseline_minutes - 15, 0)
        self.baseline_minutes = new_baseline
        self._prefs.baseline_minutes = new_baseline
        self._save_prefs()
        self._notify_baseline_change()

    def action_baseline_reset(self) -> None:
        """Reset baseline to now (instantaneous)."""
        self.baseline_minutes = 0
        self._prefs.baseline_minutes = 0
        self._save_prefs()
        self._notify_baseline_change()

    def _notify_baseline_change(self) -> None:
        """Notify user and trigger UI updates after baseline change."""
        if self.baseline_minutes == 0:
            label = "now"
        elif self.baseline_minutes < 60:
            label = f"-{self.baseline_minutes}m"
        else:
            hours = self.baseline_minutes // 60
            mins = self.baseline_minutes % 60
            if mins == 0:
                label = f"-{hours}h"
            else:
                label = f"-{hours}h{mins}m"
        self.notify(f"Baseline: {label}", severity="information")
        # The burn window is the baseline: ask the engine for it
        self.engine_link.report_burn_window()
        # Trigger status bar refresh to show updated mean spin
        self.update_daemon_status()
        # Trigger timeline refresh to show baseline marker
        self.update_timeline()

    def action_cycle_timeline_hours(self) -> None:
        """Cycle timeline scope through presets: 1h → 3h → 6h → 12h → 24h (#191)."""
        from ..tui_widgets.status_timeline import StatusTimeline
        presets = self.TIMELINE_PRESETS
        current = self._prefs.timeline_hours
        # Find current index (snap to nearest preset if not exact)
        try:
            idx = presets.index(current)
        except ValueError:
            idx = 0
        new_hours = presets[(idx + 1) % len(presets)]
        self._prefs.timeline_hours = new_hours
        self._save_prefs()
        try:
            timeline = self.query_one("#timeline", StatusTimeline)
            from ..tui_logic import filter_visible_sessions
            display_sessions = filter_visible_sessions(
                active_sessions=self.sessions,
                terminated_sessions=list(self._terminated_sessions.values()),
                hide_asleep=self.hide_asleep,
                show_terminated=self.show_terminated,
                show_done=self.show_done,
                collapsed_parents=self.collapsed_parents if self._prefs.sort_mode == "by_tree" else None,
            )
            timeline.set_hours(new_hours, display_sessions)
        except Exception:
            pass
        self.notify(f"Timeline: {new_hours:.0f}h", severity="information")

    def action_toggle_monochrome(self) -> None:
        """Toggle monochrome (B&W) mode for terminals with ANSI issues (#138).

        When enabled:
        - Strips ANSI color codes from preview pane content
        - Uses plain text rendering for terminal output
        - Helps with terminals that garble ANSI color codes
        """
        from ..tui_widgets import PreviewPane

        self.monochrome = not self.monochrome

        # Save preference
        self._prefs.monochrome = self.monochrome
        self._save_prefs()

        # Toggle CSS class on the app for any CSS-based styling changes
        if self.monochrome:
            self.add_class("monochrome")
        else:
            self.remove_class("monochrome")

        # Update preview pane to use monochrome rendering
        try:
            preview = self.query_one("#preview-pane", PreviewPane)
            preview.monochrome = self.monochrome
            preview.refresh()
        except NoMatches:
            pass

        self.notify(
            "Monochrome mode ON" if self.monochrome else "Monochrome mode OFF",
            severity="information"
        )

    def get_line_filters(self):
        """Textual's line filters, led by the light-theme adapter in light
        mode (#508). Dark mode gets Textual's list untouched."""
        filters = super().get_line_filters()
        if getattr(self, "ui_theme", "dark") == "light":
            return [self._light_filter, *filters]
        return filters

    def _apply_ui_theme(self) -> None:
        """Point Textual's theme ($background, $surface, $text...) at the
        current mode. Setting App.theme refreshes every widget, which also
        picks up the change in get_line_filters."""
        from ..tui_theme import TEXTUAL_THEMES

        self.theme = TEXTUAL_THEMES[self.ui_theme]

    def action_toggle_theme(self) -> None:
        """Switch between the dark and light colour themes (#508)."""
        from ..tui_theme import next_theme

        self.ui_theme = next_theme(self.ui_theme)
        self._prefs.theme = self.ui_theme
        self._save_prefs()
        self._apply_ui_theme()
        self.notify(f"Theme: {self.ui_theme}", severity="information")

    def action_cycle_status_theme(self) -> None:
        """Step the status colours to the next preset, keeping changed lights."""
        from ..status_theme import StatusTheme, active_theme, next_preset
        theme = active_theme()
        self._apply_status_theme(StatusTheme(next_preset(theme.preset), dict(theme.overrides)))
        self.notify(f"Status colours: {active_theme().label()}", severity="information")

    def action_open_status_colours(self) -> None:
        """The Status colours dialog: a preset, then a glyph per light."""
        from ..status_theme import active_theme
        from ..tui_widgets import StatusColoursModal
        try:
            modal = self.query_one("#status-colours-modal", StatusColoursModal)
        except NoMatches:
            return
        self._dialog_will_open()
        modal.show(active_theme(), bool(self.emoji_free), self)

    def on_status_colours_modal_changed(self, message) -> None:
        self._apply_status_theme(message.theme)

    def on_status_colours_modal_closed(self, message) -> None:
        self._dialog_did_close()

    def _apply_status_theme(self, theme) -> None:
        """Save ``theme`` to config.yaml and redraw everything that shows a light."""
        from ..status_theme import save_theme
        try:
            save_theme(theme)
        except OSError as e:
            self.notify(f"Could not save status colours: {e}", severity="error")
            return
        self.update_session_widgets()
        self._update_footer()
        for widget_id in ("#timeline", "#daemon-status"):
            try:
                self.query_one(widget_id).refresh()
            except NoMatches:
                pass

    def action_toggle_emoji_free(self) -> None:
        """Toggle emoji-free mode for terminals without emoji fonts (#315).

        When enabled:
        - Replaces all emoji with ASCII text equivalents
        - Helps with terminals where emoji render as tofu or misaligned
        """
        self.emoji_free = not self.emoji_free

        self._prefs.emoji_free = self.emoji_free
        self._save_prefs()

        # Force all session widgets to repaint with new emoji setting
        self.update_session_widgets()
        self._update_footer()

        self.notify(
            "Emoji-free mode ON" if self.emoji_free else "Emoji-free mode OFF",
            severity="information"
        )

    # $ key presets: each entry is (label, {column_id: visible, ...}, status_bar_mode).
    # "quota" shows only the subscription quota estimate (Q%); its column
    # hides itself for a fleet with no subscription agent.
    _COST_PRESETS = [
        ("Showing token counts", {
            "token_count": True, "cost": False, "eval_cost": False, "joules": False,
            "budget": False, "subtree_cost": False, "quota": False,
        }, "tokens"),
        ("Showing cost/budget", {
            "token_count": False, "cost": True, "eval_cost": True, "joules": False,
            "budget": True, "subtree_cost": True, "quota": False,
        }, "cost"),
        ("Showing energy (joules)", {
            "token_count": False, "cost": False, "eval_cost": False, "joules": True,
            "budget": False, "subtree_cost": True, "quota": False,
        }, "joules"),
        ("Showing weekly quota (pp, estimate)", {
            "token_count": False, "cost": False, "eval_cost": False, "joules": False,
            "budget": False, "subtree_cost": False, "quota": True,
        }, "quota"),
        ("Showing tokens + cost + joules", {
            "token_count": True, "cost": True, "eval_cost": True, "joules": True,
            "budget": True, "subtree_cost": True, "quota": False,
        }, "cost"),
    ]

    def action_toggle_cost_display(self) -> None:
        """Cycle through cost-column presets via column overrides.

        Each preset sets visibility for token_count, cost, and joules columns
        independently. The column configurator can still override any of them.
        """
        from ..tui_widgets import SessionSummary, DaemonStatusBar

        # Determine current preset index by matching column overrides
        current_level = self.SUMMARY_LEVELS[self.summary_level_index]
        overrides = self._prefs.column_config.get(current_level, {})
        current_idx = self._match_cost_preset(overrides)
        next_idx = (current_idx + 1) % len(self._COST_PRESETS)
        label, col_vis, bar_mode = self._COST_PRESETS[next_idx]

        # Apply column overrides at all detail levels
        for level in self.SUMMARY_LEVELS:
            level_overrides = self._prefs.column_config.setdefault(level, {})
            level_overrides.update(col_vis)

        # Update status bar mode (for its own totals rendering)
        self.show_cost = bar_mode
        self._prefs.show_cost = bar_mode
        self._save_prefs()

        # Push updated overrides to all widgets
        active_overrides = self._prefs.column_config.get(current_level, {})
        for widget in self.query(SessionSummary):
            widget.show_cost = bar_mode
            widget.column_overrides = active_overrides
            widget.refresh()

        try:
            status_bar = self.query_one(DaemonStatusBar)
            status_bar.show_cost = bar_mode
            status_bar.refresh()
        except NoMatches:
            pass

        self._column_widths_dirty = True
        self._recompute_cell_column_widths()
        self.notify(label, severity="information")

    _COST_PRESET_KEYS = ("token_count", "cost", "joules", "quota")
    # Default visibility when no override exists (matches detail_levels
    # defaults). Preferences saved before the quota preset have no "quota"
    # key: it reads as off, so they match the preset they matched before.
    _COST_COLUMN_DEFAULTS = {"token_count": True, "cost": False, "joules": False, "quota": False}

    def _match_cost_preset(self, overrides: dict) -> int:
        """Find which preset best matches the current overrides. Returns index."""
        for i, (_, col_vis, _) in enumerate(self._COST_PRESETS):
            if all(
                overrides.get(k, self._COST_COLUMN_DEFAULTS.get(k)) == col_vis.get(k)
                for k in self._COST_PRESET_KEYS
            ):
                return i
        # No exact match (user has custom config) — cycle from position 0
        return len(self._COST_PRESETS) - 1

    def action_cycle_notifications(self) -> None:
        """Cycle macOS notification mode: off → sound → banner → both → off (#235)."""
        from ..notifier import MacNotifier

        modes = MacNotifier.MODES
        current_idx = modes.index(self._notifier.mode) if self._notifier.mode in modes else 0
        new_mode = modes[(current_idx + 1) % len(modes)]

        self._notifier.mode = new_mode
        self._prefs.notifications = new_mode
        self._save_prefs()

        labels = {"off": "Off", "sound": "Sound only", "banner": "Banner only", "both": "Sound + Banner"}
        self.notify(f"Notifications: {labels[new_mode]}", severity="information")

    def action_toggle_column_headers(self) -> None:
        """Toggle column headers row above summary lines."""
        self._prefs.show_column_headers = not self._prefs.show_column_headers
        self._save_prefs()
        self._update_column_headers()
        state = "shown" if self._prefs.show_column_headers else "hidden"
        self.notify(f"Column headers {state}", severity="information")
