"""Tests for summary_columns module."""

import pytest
from dataclasses import fields, replace
from datetime import datetime, timedelta
from unittest.mock import MagicMock

from overcode.summary_columns import ALL, MED_PLUS, HIGH_PLUS, _tool_emojis, ColumnContext, FleetFlags, SUMMARY_COLUMNS, COLUMNS_BY_ID, render_status_symbol, render_effort, render_effort_plain, render_unvisited_alert, render_time_in_state, render_sleep_countdown, render_expand_icon, render_agent_name, render_uptime, render_running_time, render_stalled_time, render_sleep_time, render_active_pct, render_token_count, render_context_usage, render_cost, render_joules, render_budget, render_git_diff, render_median_work_time, render_bash_count, render_permission_mode, render_allowed_tools, render_enhanced_context, render_wrapper, render_wrapper_plain, render_human_count, render_robot_count, render_standing_orders, render_heartbeat, render_agent_value, render_status_plain, render_uptime_plain, render_time_plain, render_token_count_plain, render_cost_plain, render_git_diff_plain, render_work_plain, render_agents_plain, render_repo_name_plain, render_branch_plain, render_mode_plain, render_tools_plain, render_heartbeat_plain, render_orders_plain, render_value_plain, render_pr_number, render_subtree_cost, render_subtree_cost_plain, render_burn_rate, render_burn_rate_plain, burn_color_for_rate, build_cli_context, render_cli_stats
from overcode.summary_groups import SUMMARY_GROUPS_BY_ID


# ---------------------------------------------------------------------------
# Helper to build a ColumnContext with sensible defaults
# ---------------------------------------------------------------------------

def _make_stats(**overrides):
    defaults = dict(
        state_since=None,
        steers_count=0,
        estimated_cost_usd=0.0,
    )
    defaults.update(overrides)
    mock = MagicMock()
    for k, v in defaults.items():
        setattr(mock, k, v)
    return mock


def _make_session(**overrides):
    defaults = dict(
        name="test-agent",
        repo_name="test-repo",
        branch="main",
        standing_instructions=None,
        standing_orders_complete=False,
        standing_instructions_preset=None,
        is_asleep=False,
        enhanced_context_enabled=False,
        agent_value=1000,
        permissiveness_mode="normal",
        start_time="2025-01-15T10:00:00",
        human_annotation=None,
        heartbeat_enabled=False,
        heartbeat_frequency_seconds=300,
        heartbeat_paused=False,
        last_heartbeat_time=None,
        heartbeat_instruction=None,
        cost_budget_usd=0.0,
        allowed_tools=None,
        pr_number=None,
        cpu_percent=0.0,
        rss_bytes=0,
        stats=_make_stats(),
    )
    defaults.update(overrides)
    mock = MagicMock()
    for k, v in defaults.items():
        setattr(mock, k, v)
    return mock


def _make_claude_stats(**overrides):
    defaults = dict(
        total_tokens=150000,
        current_context_tokens=50000,
        interaction_count=10,
        median_work_time=120.0,
        max_context_tokens=200_000,
    )
    defaults.update(overrides)
    mock = MagicMock()
    for k, v in defaults.items():
        setattr(mock, k, v)
    return mock


def _make_ctx(**overrides) -> ColumnContext:
    session = overrides.pop("session", _make_session())
    stats = overrides.pop("stats", session.stats)
    defaults = dict(
        session=session,
        stats=stats,
        claude_stats=None,
        git_diff_stats=None,
        status_symbol="🟢",
        status_color="bold green on #0d2137",
        bg=" on #0d2137",
        emoji_free=False,
        summary_detail="full",
        show_cost="tokens",
        expand_icon="▼",
        is_list_mode=False,
        has_focus=False,
        is_unvisited_stalled=False,
        uptime="2.5h",
        green_time=3600.0,
        non_green_time=1200.0,
        sleep_time=0.0,
        median_work=120.0,
        repo_name="test-repo",
        branch="main",
        display_name="test-agent      ",
        perm_emoji="👮",
        all_names_match_repos=False,
        live_subagent_count=0,
        background_bash_count=0,
        child_count=0,
        status_changed_at=None,
        max_name_width=16,
        max_repo_width=10,
        max_branch_width=10,
        subtree_cost_usd=0.0,
    )
    # Fleet flags may be given one by one (any_has_pr=True, ...)
    flags = {k: overrides.pop(k) for k in list(overrides) if k in _FLEET_FIELDS}
    if flags:
        defaults["fleet"] = replace(overrides.pop("fleet", FleetFlags()), **flags)
    defaults.update(overrides)
    return ColumnContext(**defaults)


_FLEET_FIELDS = {f.name for f in fields(FleetFlags)}


# ===========================================================================
# Column structure tests
# ===========================================================================

class TestColumnStructure:
    """Tests for SUMMARY_COLUMNS list structure."""

    def test_no_duplicate_ids(self):
        """All column IDs must be unique."""
        ids = [col.id for col in SUMMARY_COLUMNS]
        assert len(ids) == len(set(ids)), f"Duplicate IDs found: {[x for x in ids if ids.count(x) > 1]}"

    def test_all_group_ids_valid(self):
        """Every column's group must exist in SUMMARY_GROUPS_BY_ID."""
        for col in SUMMARY_COLUMNS:
            assert col.group in SUMMARY_GROUPS_BY_ID, f"Column '{col.id}' references unknown group '{col.group}'"

    def test_detail_levels_are_subsets_of_all(self):
        """All detail_levels sets must be subsets of ALL."""
        for col in SUMMARY_COLUMNS:
            assert col.detail_levels <= ALL, f"Column '{col.id}' has invalid detail levels: {col.detail_levels - ALL}"

    def test_convenience_constants(self):
        """Verify convenience constant values."""
        assert ALL == {"low", "med", "high", "full"}
        assert MED_PLUS == {"med", "high", "full"}
        assert HIGH_PLUS == {"high", "full"}  # HIGH_PLUS is alias for HIGH_PLUS

    def test_every_column_has_render_callable(self):
        """Every column must have a callable render function."""
        for col in SUMMARY_COLUMNS:
            assert callable(col.render), f"Column '{col.id}' render is not callable"

    def test_columns_with_label_have_render_plain(self):
        """Every column with a label must also have a render_plain callable."""
        for col in SUMMARY_COLUMNS:
            if col.label:
                assert col.render_plain is not None and callable(col.render_plain), \
                    f"Column '{col.id}' has label '{col.label}' but no render_plain"

    def test_default_plain_is_the_cell_text(self):
        """Without an explicit render_plain, the CLI shows the styled cell's
        text trimmed, and nothing for an empty or "-" cell."""
        cpu, ram = COLUMNS_BY_ID["cpu_pct"].render_plain, COLUMNS_BY_ID["ram"].render_plain
        assert cpu(_make_ctx(session=_make_session(cpu_percent=37.4))) == "37%"
        assert cpu(_make_ctx(session=_make_session(cpu_percent=0.5))) is None
        assert ram(_make_ctx(session=_make_session(rss_bytes=900 * 1024 * 1024))) == "900M"
        assert ram(_make_ctx(session=_make_session(rss_bytes=3 * 1024 ** 3))) == "3.0G"
        assert ram(_make_ctx(session=_make_session(rss_bytes=0))) is None

    def test_visible_callback_is_callable_when_set(self):
        """Every column with a visible callback must have it be callable."""
        for col in SUMMARY_COLUMNS:
            if col.visible is not None:
                assert callable(col.visible), f"Column '{col.id}' visible is not callable"

    def test_placeholder_width_non_negative_when_visible_set(self):
        """Visible-gated columns may reserve space (>0) to stabilise layout, or
        collapse to zero width to auto-hide when the gate is false. Either is
        valid — the test just guards against negative/invalid widths."""
        for col in SUMMARY_COLUMNS:
            if col.visible is not None:
                assert col.placeholder_width >= 0, \
                    f"Column '{col.id}' has negative placeholder_width={col.placeholder_width}"

    def test_columns_with_visible_gate(self):
        """Known columns should have visible gates."""
        gated_ids = {c.id for c in SUMMARY_COLUMNS if c.visible is not None}
        assert "pr_number" in gated_ids
        assert "budget" in gated_ids
        assert "oversight_countdown" in gated_ids
        assert "sleep_countdown" in gated_ids


# ===========================================================================
# ColumnContext tests
# ===========================================================================

# ===========================================================================
# Column loop gating tests
# ===========================================================================

class TestColumnGating:
    """Test the gating logic that would be applied in the render loop."""

    def test_low_detail_skips_med_plus_columns(self):
        """Columns with MED_PLUS detail should be skipped in 'low' mode."""
        for col in SUMMARY_COLUMNS:
            if col.detail_levels == MED_PLUS:
                assert "low" not in col.detail_levels

    def test_low_detail_skips_full_plus_columns(self):
        """Columns with HIGH_PLUS detail should be skipped in 'low' mode."""
        for col in SUMMARY_COLUMNS:
            if col.detail_levels == HIGH_PLUS:
                assert "low" not in col.detail_levels

    def test_all_detail_includes_every_level(self):
        """Columns with ALL detail should be visible in every mode."""
        for col in SUMMARY_COLUMNS:
            if col.detail_levels == ALL:
                for level in ("low", "med", "high", "full"):
                    assert level in col.detail_levels


# ===========================================================================
# Identity column render tests
# ===========================================================================

class TestRenderStatusSymbol:
    def test_returns_symbol_with_status_color(self):
        ctx = _make_ctx(status_symbol="🟢", status_color="bold green")
        result = render_status_symbol(ctx)
        assert result == [("🟢 ", "bold green")]


class TestRenderUnvisitedAlert:
    def test_shows_bell_when_unvisited(self):
        ctx = _make_ctx(is_unvisited_stalled=True)
        result = render_unvisited_alert(ctx)
        assert result[0][0] == "🔔"

    def test_shows_spacer_when_visited(self):
        ctx = _make_ctx(is_unvisited_stalled=False)
        result = render_unvisited_alert(ctx)
        assert result[0][0] == "  "


class TestRenderTimeInState:
    def test_shows_elapsed_time_from_status_changed_at(self):
        now = datetime.now()
        ctx = _make_ctx(status_changed_at=now - timedelta(seconds=90))
        result = render_time_in_state(ctx)
        assert result is not None
        text = result[0][0]
        # Should contain a formatted duration ending with space
        assert text.strip() != "-"

    def test_shows_dash_when_no_state_start(self):
        ctx = _make_ctx(status_changed_at=None)
        result = render_time_in_state(ctx)
        assert "- " in result[0][0]

    def test_uses_daemon_state_since_when_more_recent(self):
        old_local = datetime.now() - timedelta(hours=1)
        recent_daemon = (datetime.now() - timedelta(seconds=30)).isoformat()
        stats = _make_stats(state_since=recent_daemon)
        ctx = _make_ctx(status_changed_at=old_local, stats=stats)
        result = render_time_in_state(ctx)
        text = result[0][0].strip()
        # Should show ~30s, not 1h
        assert text != "-"


class TestRenderSleepCountdown:
    """Tests for render_sleep_countdown column (#289).

    The function does double duty: it renders the legacy sleep countdown
    when no `status_detail` is provided, and renders the new two-column
    status badges when one is. These tests cover the legacy path; badge
    rendering tests live in TestRenderStatusDetailBadges below.
    """

    def test_returns_none_when_not_sleeping(self):
        """Should return None when agent is not sleeping."""
        ctx = _make_ctx(sleep_wake_estimate=None, any_is_sleeping=False)
        assert render_sleep_countdown(ctx) is None

    def test_returns_none_when_no_estimate(self):
        """Should return None (framework handles placeholder) when no estimate."""
        ctx = _make_ctx(sleep_wake_estimate=None, any_is_sleeping=True)
        assert render_sleep_countdown(ctx) is None

    def test_shows_remaining_time(self):
        """Should show countdown when sleep_wake_estimate is in the future."""
        wake_time = datetime.now() + timedelta(seconds=270)  # ~4.5 minutes
        ctx = _make_ctx(sleep_wake_estimate=wake_time, any_is_sleeping=True)
        result = render_sleep_countdown(ctx)
        assert result is not None
        text = result[0][0]
        assert "⏰" in text
        assert "4.5m" in text or "4.4m" in text  # Allow small timing variance

    def test_an_aware_estimate_counts_down_too(self):
        """The engine's time base is aware; naive minus aware used to raise."""
        wake_time = datetime.now().astimezone() + timedelta(seconds=270)
        ctx = _make_ctx(sleep_wake_estimate=wake_time, any_is_sleeping=True)
        text = render_sleep_countdown(ctx)[0][0]
        assert "4.5m" in text or "4.4m" in text

    def test_shows_zero_when_expired(self):
        """Should show '0s' when sleep_wake_estimate is in the past."""
        wake_time = datetime.now() - timedelta(seconds=10)
        ctx = _make_ctx(sleep_wake_estimate=wake_time, any_is_sleeping=True)
        result = render_sleep_countdown(ctx)
        assert result is not None
        text = result[0][0]
        assert "⏰" in text
        assert "0s" in text

    def test_style_is_yellow(self):
        """Should use yellow style."""
        wake_time = datetime.now() + timedelta(seconds=120)
        ctx = _make_ctx(sleep_wake_estimate=wake_time, any_is_sleeping=True)
        result = render_sleep_countdown(ctx)
        assert "yellow" in result[0][1]

    def test_active_and_expired_same_display_width(self):
        """Active and expired countdowns must both be 9 display cells."""
        import unicodedata

        def display_width(s):
            """Compute terminal display width accounting for wide chars."""
            return sum(2 if unicodedata.east_asian_width(c) in ('W', 'F') else 1 for c in s)

        # Active countdown
        wake = datetime.now() + timedelta(seconds=120)
        active = render_sleep_countdown(_make_ctx(sleep_wake_estimate=wake, any_is_sleeping=True))
        # Expired countdown
        expired = render_sleep_countdown(_make_ctx(
            sleep_wake_estimate=datetime.now() - timedelta(seconds=10), any_is_sleeping=True))

        assert display_width(active[0][0]) == 9
        assert display_width(expired[0][0]) == 9


class TestRenderStatusDetailBadges:
    """render_sleep_countdown should render badges when ctx.status_detail
    is populated (#TBD — two-column status model).
    """

    @staticmethod
    def _display_width(s):
        import unicodedata
        return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in s)

    def _detail(self, color, badges):
        from overcode.status_constants import StatusDetail
        return StatusDetail(color=color, badges=badges)

    def _badge(self, kind, **kw):
        from overcode.status_constants import StatusBadge
        return StatusBadge(kind=kind, **kw)

    def test_status_detail_overrides_legacy_sleep_countdown(self):
        """A populated status_detail takes precedence over sleep_wake_estimate."""
        from overcode.status_constants import STATUS_COLOR_YELLOW
        detail = self._detail(STATUS_COLOR_YELLOW, [self._badge("cron")])
        ctx = _make_ctx(
            sleep_wake_estimate=datetime.now() + timedelta(seconds=60),
            any_is_sleeping=True,
            status_detail=detail,
        )
        result = render_sleep_countdown(ctx)
        assert result is not None
        text = result[0][0]
        assert "🔁" in text  # cron emoji, not the legacy ⏰ countdown
        assert "⏰" not in text

    def test_red_awaiting_input_renders_inbox(self):
        from overcode.status_constants import STATUS_COLOR_RED
        ctx = _make_ctx(status_detail=self._detail(
            STATUS_COLOR_RED, [self._badge("awaiting_input")],
        ))
        result = render_sleep_countdown(ctx)
        assert result is not None
        assert "📥" in result[0][0]
        assert "red" in result[0][1]

    def test_green_with_tool_label_truncates_to_budget(self):
        from overcode.status_constants import STATUS_COLOR_GREEN
        ctx = _make_ctx(status_detail=self._detail(
            STATUS_COLOR_GREEN,
            [self._badge("tool", label="Read")],
        ))
        result = render_sleep_countdown(ctx)
        assert result is not None
        text = result[0][0]
        # Single-badge label should be visible.
        assert "Read" in text
        assert "green" in result[0][1]

    def test_stacked_badges_with_counts(self):
        from overcode.status_constants import STATUS_COLOR_YELLOW
        ctx = _make_ctx(status_detail=self._detail(
            STATUS_COLOR_YELLOW,
            [self._badge("monitor", count=2), self._badge("cron", count=1)],
        ))
        result = render_sleep_countdown(ctx)
        text = result[0][0]
        assert "📡" in text
        assert "×2" in text
        assert "🔁" in text

    def test_eta_takes_precedence_over_label(self):
        from overcode.status_constants import STATUS_COLOR_YELLOW
        ctx = _make_ctx(status_detail=self._detail(
            STATUS_COLOR_YELLOW,
            [self._badge("schedule_wakeup", label="some label", eta_seconds=240)],
        ))
        result = render_sleep_countdown(ctx)
        text = result[0][0]
        assert "⏰" in text
        # 240s -> "4.0m" via format_duration
        assert "4.0m" in text or "4m" in text
        assert "some label" not in text

    def test_empty_badges_falls_back_to_legacy(self):
        from overcode.status_constants import STATUS_COLOR_RED
        # Empty badge list shouldn't pretend to have a detail — fall through
        ctx = _make_ctx(
            status_detail=self._detail(STATUS_COLOR_RED, []),
            sleep_wake_estimate=datetime.now() + timedelta(seconds=60),
            any_is_sleeping=True,
        )
        result = render_sleep_countdown(ctx)
        # Should render legacy countdown
        assert result is not None
        assert "⏰" in result[0][0]

    def test_emoji_free_uses_ascii_fallback(self):
        from overcode.status_constants import STATUS_COLOR_YELLOW
        ctx = _make_ctx(
            emoji_free=True,
            status_detail=self._detail(STATUS_COLOR_YELLOW, [self._badge("cron")]),
        )
        result = render_sleep_countdown(ctx)
        text = result[0][0]
        assert "🔁" not in text
        assert "Cr" in text  # ASCII fallback for cron

    def test_width_does_not_exceed_budget(self):
        """Output stays within the 9-cell column budget regardless of badge count."""
        from overcode.status_constants import STATUS_COLOR_YELLOW
        ctx = _make_ctx(status_detail=self._detail(
            STATUS_COLOR_YELLOW,
            [self._badge(k) for k in
             ("schedule_wakeup", "cron", "monitor", "bg_task", "heartbeat")],
        ))
        result = render_sleep_countdown(ctx)
        # 9 cells total (matches legacy sleep countdown width).
        assert self._display_width(result[0][0]) == 9


class TestRenderExpandIcon:
    def test_shows_arrow_with_focus(self):
        ctx = _make_ctx(has_focus=True)
        result = render_expand_icon(ctx)
        assert result[0][0] == "→ "

    def test_shows_space_without_focus(self):
        ctx = _make_ctx(has_focus=False)
        result = render_expand_icon(ctx)
        assert result[0][0] == "  "


class TestRenderAgentName:
    def test_returns_display_name(self):
        ctx = _make_ctx(display_name="my-agent         ")
        result = render_agent_name(ctx)
        assert result[0][0] == "my-agent         "


# ===========================================================================
# Time column render tests
# ===========================================================================

class TestRenderUptime:
    def test_returns_uptime_string(self):
        ctx = _make_ctx(uptime="2.5h")
        result = render_uptime(ctx)
        assert "2.5h" in result[0][0]


class TestRenderRunningTime:
    def test_formats_green_time(self):
        ctx = _make_ctx(green_time=3600)
        result = render_running_time(ctx)
        assert "1.0h" in result[0][0]


class TestRenderStalledTime:
    def test_formats_non_green_time(self):
        ctx = _make_ctx(non_green_time=300)
        result = render_stalled_time(ctx)
        assert "5.0m" in result[0][0]


class TestRenderSleepTime:
    def test_zero_sleep_shows_dash(self):
        ctx = _make_ctx(sleep_time=0)
        result = render_sleep_time(ctx)
        text = result[0][0]
        assert "-" in text

    def test_nonzero_sleep_shows_duration(self):
        ctx = _make_ctx(sleep_time=600)
        result = render_sleep_time(ctx)
        text = result[0][0]
        assert "10.0m" in text


class TestRenderActivePct:
    def test_shows_percentage(self):
        ctx = _make_ctx(green_time=3600, non_green_time=1200)
        result = render_active_pct(ctx)
        text = result[0][0]
        assert "75%" in text

    def test_zero_active_time_shows_zero(self):
        ctx = _make_ctx(green_time=0, non_green_time=0)
        result = render_active_pct(ctx)
        assert "0%" in result[0][0]


# ===========================================================================
# Tokens column render tests
# ===========================================================================

class TestRenderTokenCount:
    def test_no_stats_shows_placeholder(self):
        ctx = _make_ctx(claude_stats=None)
        result = render_token_count(ctx)
        assert len(result) == 1
        assert "-" in result[0][0]

    def test_with_stats_shows_token_count(self):
        stats = _make_claude_stats(total_tokens=150000, current_context_tokens=50000)
        ctx = _make_ctx(claude_stats=stats)
        result = render_token_count(ctx)
        assert len(result) == 1
        assert "Σ" in result[0][0]

    def test_renders_regardless_of_show_cost(self):
        """Token count renders regardless of show_cost — visibility is via column config."""
        stats = _make_claude_stats()
        ctx = _make_ctx(claude_stats=stats, show_cost="cost")
        assert render_token_count(ctx) is not None


class TestRenderBurnRate:
    """Burn rate column over the timeline window (#174)."""

    def _make_burn(self, hours=3.0, tokens=900, cost=0.30):
        from overcode.burn import WindowBurnStats
        # Split tokens between input/output so they total to `tokens`
        return WindowBurnStats(
            window_hours=hours,
            input_tokens=tokens // 3,
            output_tokens=tokens - tokens // 3,
            cost_usd=cost,
        )

    def test_no_burn_data_shows_placeholder(self):
        ctx = _make_ctx(window_burn=None, show_cost="tokens")
        result = render_burn_rate(ctx)
        assert "-" in result[0][0]

    def test_tokens_mode_shows_rate_per_hour(self):
        ctx = _make_ctx(window_burn=self._make_burn(hours=3.0, tokens=900),
                        show_cost="tokens")
        result = render_burn_rate(ctx)
        # 900 / 3h = 300/h → "🔥..."
        assert "🔥" in result[0][0]
        assert "/h" in result[0][0]

    def test_cost_mode_shows_dollars_per_hour(self):
        ctx = _make_ctx(window_burn=self._make_burn(hours=2.0, cost=1.50),
                        show_cost="cost")
        result = render_burn_rate(ctx)
        assert "🔥" in result[0][0]
        assert "/h" in result[0][0]

    def test_zero_window_hides_rate(self):
        from overcode.burn import WindowBurnStats
        ctx = _make_ctx(window_burn=WindowBurnStats(window_hours=0),
                        show_cost="tokens")
        result = render_burn_rate(ctx)
        assert "-" in result[0][0]

    def test_plain_returns_none_when_no_burn(self):
        ctx = _make_ctx(window_burn=None, show_cost="tokens")
        assert render_burn_rate_plain(ctx) is None

    def test_plain_returns_rate_string(self):
        ctx = _make_ctx(window_burn=self._make_burn(hours=3.0, tokens=900),
                        show_cost="tokens")
        plain = render_burn_rate_plain(ctx)
        assert plain is not None
        assert "/h" in plain
        assert "🔥" not in plain  # no emoji in plain

    def test_color_ramp_uses_default_thresholds(self):
        # Defaults (per UserConfig): <$1 green, <$10 yellow, <$100 orange1, else red
        assert burn_color_for_rate(0.50) == "green"
        assert burn_color_for_rate(5.0) == "yellow"
        assert burn_color_for_rate(50.0) == "orange1"
        assert burn_color_for_rate(500.0) == "red"

    def test_color_ramp_aliases_unknown_rich_names(self, monkeypatch):
        # Rich doesn't accept "orange" — make sure we map it so a user
        # typo doesn't crash the TUI.
        from overcode import settings
        from overcode.settings import UserConfig
        fake = UserConfig()
        fake.burn_thresholds = [("orange", 100.0)]
        monkeypatch.setattr(settings, "get_user_config", lambda: fake)
        assert burn_color_for_rate(50.0) == "orange1"

    def test_color_ramp_honors_yaml_overrides(self, monkeypatch):
        from overcode import settings
        from overcode.settings import UserConfig
        fake = UserConfig()
        fake.burn_thresholds = [("green", 5.0), ("red", 50.0)]
        monkeypatch.setattr(settings, "get_user_config", lambda: fake)
        assert burn_color_for_rate(3.0) == "green"
        assert burn_color_for_rate(10.0) == "red"
        assert burn_color_for_rate(100.0) == "red"


class TestRenderContextUsage:
    def test_no_stats_shows_placeholder(self):
        ctx = _make_ctx(claude_stats=None)
        result = render_context_usage(ctx)
        assert "📚  -%" in result[0][0]

    def test_with_context_shows_pct(self):
        stats = _make_claude_stats(current_context_tokens=50000)
        ctx = _make_ctx(claude_stats=stats)
        result = render_context_usage(ctx)
        assert "📚" in result[0][0]
        assert "%" in result[0][0]

    def test_zero_context_shows_dash(self):
        stats = _make_claude_stats(current_context_tokens=0)
        ctx = _make_ctx(claude_stats=stats)
        result = render_context_usage(ctx)
        assert "📚  -%" in result[0][0]

    def test_visible_when_show_cost(self):
        """Context usage is always visible regardless of show_cost."""
        stats = _make_claude_stats(current_context_tokens=50000)
        ctx = _make_ctx(claude_stats=stats, show_cost="cost")
        result = render_context_usage(ctx)
        assert result is not None
        assert "📚" in result[0][0]

    def test_unrecognized_model_shows_dash_not_a_wrong_pct(self):
        """#469: an unrecognized model's window is None — must render a
        dash, never a percentage computed against some other model's
        window. (Real tokens are known: current_context_tokens=11822,
        mirroring the issue's own reported figures — only the window is
        unknown.)"""
        stats = _make_claude_stats(current_context_tokens=11822, max_context_tokens=None)
        ctx = _make_ctx(claude_stats=stats)
        result = render_context_usage(ctx)
        assert "📚  -%" in result[0][0]


class TestRenderEffort:
    """Reasoning effort column (#497)."""

    def test_dash_when_unknown(self):
        result = render_effort(_make_ctx(effort=""))
        assert result[0][0] == "     -"

    @pytest.mark.parametrize("effort,shown", [
        ("low", "low"), ("medium", "med"), ("high", "high"), ("xhigh", "xhigh"),
        ("max", "max"), ("minimal", "min"), ("none", "none"), ("ultracode", "ultra"),
        ("somethingnew", "somet"),
    ])
    def test_fixed_width_short_names(self, effort, shown):
        text = render_effort(_make_ctx(effort=effort))[0][0]
        assert len(text) == 6  # ALIGNMENT: matches placeholder_width
        assert text.strip() == shown

    def test_heavier_effort_is_brighter(self):
        assert "yellow" in render_effort(_make_ctx(effort="xhigh"))[0][1]
        assert "bold cyan" in render_effort(_make_ctx(effort="high"))[0][1]
        assert "dim" in render_effort(_make_ctx(effort="low"))[0][1]

    def test_plain_is_verbatim(self):
        assert render_effort_plain(_make_ctx(effort="xhigh")) == "xhigh"
        assert render_effort_plain(_make_ctx(effort="")) is None

    def test_hidden_until_some_agent_has_effort(self):
        col = next(c for c in SUMMARY_COLUMNS if c.id == "effort")
        assert not col.visible(_make_ctx(any_has_effort=False))
        assert col.visible(_make_ctx(any_has_effort=True))

    def test_sorts_by_level_not_alphabetically(self):
        from overcode.summary_columns import COLUMNS_BY_ID
        key, descending = COLUMNS_BY_ID["effort"].sort_key, COLUMNS_BY_ID["effort"].sort_desc
        assert descending
        ranks = [key(_make_ctx(effort=e)) for e in ("low", "medium", "high", "xhigh", "max")]
        assert ranks == sorted(ranks)
        assert key(_make_ctx(effort="")) is None


class TestRenderCost:
    def test_renders_regardless_of_show_cost(self):
        """Cost renders regardless of show_cost — visibility is via column config."""
        stats = _make_claude_stats()
        session = _make_session()
        session.stats.estimated_cost_usd = 12.5
        ctx = _make_ctx(claude_stats=stats, show_cost="tokens", session=session)
        assert render_cost(ctx) is not None

    def test_shows_cost(self):
        stats = _make_claude_stats()
        session = _make_session()
        session.stats.estimated_cost_usd = 12.5
        ctx = _make_ctx(claude_stats=stats, show_cost="cost", session=session)
        result = render_cost(ctx)
        assert "$" in result[0][0]

    def test_no_stats_shows_placeholder(self):
        ctx = _make_ctx(claude_stats=None, show_cost="cost")
        result = render_cost(ctx)
        assert result is not None
        assert "-" in result[0][0]

    def test_over_budget_uses_red(self):
        """Cost exceeding budget uses bold red style."""
        stats = _make_claude_stats()
        session = _make_session(cost_budget_usd=5.0)
        session.stats.estimated_cost_usd = 6.0
        ctx = _make_ctx(claude_stats=stats, show_cost="cost", session=session,
                        any_has_budget=True)
        result = render_cost(ctx)
        assert "red" in result[0][1]

    def test_near_budget_uses_yellow(self):
        """Cost at 80%+ of budget uses bold yellow style."""
        stats = _make_claude_stats()
        session = _make_session(cost_budget_usd=5.0)
        session.stats.estimated_cost_usd = 4.5  # 90%
        ctx = _make_ctx(claude_stats=stats, show_cost="cost", session=session,
                        any_has_budget=True)
        result = render_cost(ctx)
        assert "yellow" in result[0][1]


class TestRenderBudget:
    def test_shows_budget_value(self):
        session = _make_session(cost_budget_usd=5.0)
        ctx = _make_ctx(show_cost="cost", any_has_budget=True, session=session)
        result = render_budget(ctx)
        assert "/" in result[0][0]
        assert "$" in result[0][0]

    def test_returns_none_when_session_has_no_budget(self):
        """Framework placeholder handles alignment when render returns None."""
        session = _make_session(cost_budget_usd=0.0)
        ctx = _make_ctx(show_cost="cost", any_has_budget=True, session=session)
        result = render_budget(ctx)
        assert result is None

    def test_visibility_gate_on_column(self):
        """The budget column's visible callback gates on any_has_budget."""
        budget_col = next(c for c in SUMMARY_COLUMNS if c.id == "budget")
        assert budget_col.visible is not None
        # Not visible when no budgets
        ctx_no_budget = _make_ctx(any_has_budget=False)
        assert budget_col.visible(ctx_no_budget) is False
        # Visible when any agent has a budget
        ctx_visible = _make_ctx(any_has_budget=True)
        assert budget_col.visible(ctx_visible) is True


# ===========================================================================
# Git diff column render tests
# ===========================================================================

class TestRenderGitDiff:
    def test_no_diff_full_detail_shows_placeholder(self):
        ctx = _make_ctx(git_diff_stats=None, summary_detail="full")
        result = render_git_diff(ctx)
        assert "Δ -" in result[0][0]

    def test_no_diff_low_detail_shows_compact_placeholder(self):
        ctx = _make_ctx(git_diff_stats=None, summary_detail="low")
        result = render_git_diff(ctx)
        assert "Δ -" in result[0][0]

    def test_with_diff_full_shows_files_ins_dels(self):
        ctx = _make_ctx(git_diff_stats=(5, 100, 20), summary_detail="full")
        result = render_git_diff(ctx)
        assert len(result) == 3  # files, insertions, deletions
        assert "Δ" in result[0][0]
        assert "+" in result[1][0]
        assert "-" in result[2][0]

    def test_with_diff_low_shows_files_only(self):
        ctx = _make_ctx(git_diff_stats=(3, 50, 10), summary_detail="low")
        result = render_git_diff(ctx)
        assert len(result) == 1
        assert "Δ" in result[0][0]

    def test_full_detail_uses_5_char_width(self):
        """Line counts in full mode use 5 chars for format_line_count."""
        ctx = _make_ctx(git_diff_stats=(5, 1500, 200), summary_detail="full")
        result = render_git_diff(ctx)
        # +1.5K should be in a 5-char field
        assert "+" in result[1][0]


# ===========================================================================
# Performance column render tests
# ===========================================================================

class TestRenderMedianWorkTime:
    def test_nonzero_shows_duration(self):
        ctx = _make_ctx(claude_stats=_make_claude_stats(), median_work=120)
        result = render_median_work_time(ctx)
        assert "2.0m" in result[0][0]

    def test_zero_shows_0s(self):
        ctx = _make_ctx(claude_stats=_make_claude_stats(), median_work=0)
        result = render_median_work_time(ctx)
        assert "0s" in result[0][0]

    def test_no_stats_shows_dash(self):
        ctx = _make_ctx(claude_stats=None, median_work=0)
        result = render_median_work_time(ctx)
        assert "-" in result[0][0]
        assert "0s" not in result[0][0]


# ===========================================================================
# Activity column render tests
# ===========================================================================

class TestRenderBashCount:
    def test_zero_uses_dim_style(self):
        ctx = _make_ctx(background_bash_count=0)
        result = render_bash_count(ctx)
        assert "dim" in result[0][1]

    def test_nonzero_uses_bold_style(self):
        ctx = _make_ctx(background_bash_count=2)
        result = render_bash_count(ctx)
        assert "bold" in result[0][1]


# ===========================================================================
# Supervision column render tests
# ===========================================================================

class TestRenderPermissionMode:
    def test_returns_perm_emoji(self):
        ctx = _make_ctx(perm_emoji="🔥")
        result = render_permission_mode(ctx)
        assert "🔥" in result[0][0]


class TestToolEmojisHelper:
    def test_empty_string_returns_empty(self):
        assert _tool_emojis("") == ""
        assert _tool_emojis(None) == ""

    def test_known_tools(self):
        assert _tool_emojis("Read") == "📖"
        assert _tool_emojis("Read,Glob") == "📖🔍"

    def test_unknown_tool_uses_fallback(self):
        assert _tool_emojis("Read,CustomTool") == "📖🔹"

    def test_truncation_adds_ellipsis(self):
        tools = ",".join(["Read"] * 12)
        result = _tool_emojis(tools)
        assert result.endswith("…")
        # Should have exactly MAX_TOOL_EMOJI emojis + ellipsis
        assert result == "📖" * 10 + "…"

    def test_whitespace_stripped(self):
        assert _tool_emojis("Read , Glob") == "📖🔍"

    def test_custom_max(self):
        result = _tool_emojis("Read,Glob,Grep", max_n=2)
        assert result == "📖🔍…"


class TestRenderAllowedTools:
    def test_none_returns_none(self):
        session = _make_session(allowed_tools=None)
        ctx = _make_ctx(session=session)
        assert render_allowed_tools(ctx) is None

    def test_empty_returns_none(self):
        session = _make_session(allowed_tools="")
        ctx = _make_ctx(session=session)
        assert render_allowed_tools(ctx) is None

    def test_known_tools(self):
        session = _make_session(allowed_tools="Read,Glob,Grep")
        ctx = _make_ctx(session=session)
        result = render_allowed_tools(ctx)
        assert result is not None
        assert "📖🔍🔎" in result[0][0]

    def test_unknown_fallback(self):
        session = _make_session(allowed_tools="Read,CustomTool")
        ctx = _make_ctx(session=session)
        result = render_allowed_tools(ctx)
        assert "📖🔹" in result[0][0]

    def test_truncation(self):
        tools = ",".join(["Read"] * 12)
        session = _make_session(allowed_tools=tools)
        ctx = _make_ctx(session=session)
        result = render_allowed_tools(ctx)
        assert result[0][0].strip().endswith("…")


class TestRenderToolsPlain:
    def test_none_returns_none(self):
        session = _make_session(allowed_tools=None)
        ctx = _make_ctx(session=session)
        assert render_tools_plain(ctx) is None

    def test_shows_emojis_and_text(self):
        session = _make_session(allowed_tools="Read,Glob")
        ctx = _make_ctx(session=session)
        result = render_tools_plain(ctx)
        assert "📖🔍" in result
        assert "(Read,Glob)" in result


class TestRenderEnhancedContext:
    def test_enabled_shows_icon(self):
        session = _make_session(enhanced_context_enabled=True)
        ctx = _make_ctx(session=session)
        result = render_enhanced_context(ctx)
        assert "🎣" in result[0][0]

    def test_disabled_shows_dot(self):
        session = _make_session(enhanced_context_enabled=False)
        ctx = _make_ctx(session=session)
        result = render_enhanced_context(ctx)
        assert "·" in result[0][0]


class TestRenderWrapper:
    def test_no_wrapper_hides_column(self):
        session = _make_session(wrapper=None)
        ctx = _make_ctx(session=session)
        assert render_wrapper(ctx) is None
        assert render_wrapper_plain(ctx) is None

    def test_known_wrapper_uses_registry_emoji(self):
        session = _make_session(wrapper="/Users/x/.overcode/wrappers/devcontainer.sh")
        ctx = _make_ctx(session=session)
        result = render_wrapper(ctx)
        assert "🐳" in result[0][0]

    def test_unknown_wrapper_uses_default_emoji(self):
        session = _make_session(wrapper="/opt/custom-wrapper.sh")
        ctx = _make_ctx(session=session)
        result = render_wrapper(ctx)
        assert "🎁" in result[0][0]

    def test_plain_shows_wrapper_name(self):
        session = _make_session(wrapper="/path/to/devcontainer.sh")
        ctx = _make_ctx(session=session)
        assert render_wrapper_plain(ctx) == "devcontainer"

    def test_plain_accepts_bare_name(self):
        session = _make_session(wrapper="mywrap")
        ctx = _make_ctx(session=session)
        assert render_wrapper_plain(ctx) == "mywrap"

    def test_sandbox_only_shows_package(self):
        session = _make_session(wrapper=None, sandbox_enabled=True)
        ctx = _make_ctx(session=session)
        result = render_wrapper(ctx)
        assert result is not None
        assert "📦" in result[0][0]
        assert render_wrapper_plain(ctx) == "sandbox"

    def test_sandbox_off_hides_column(self):
        session = _make_session(wrapper=None, sandbox_enabled=False)
        ctx = _make_ctx(session=session)
        assert render_wrapper(ctx) is None
        assert render_wrapper_plain(ctx) is None

    def test_sandbox_unknown_hides_column(self):
        session = _make_session(wrapper=None, sandbox_enabled=None)
        ctx = _make_ctx(session=session)
        assert render_wrapper(ctx) is None

    def test_wrapper_plus_sandbox_shows_both(self):
        session = _make_session(
            wrapper="/path/to/devcontainer.sh", sandbox_enabled=True,
        )
        ctx = _make_ctx(session=session)
        result = render_wrapper(ctx)
        assert "🐳" in result[0][0]
        assert "📦" in result[0][0]
        assert render_wrapper_plain(ctx) == "devcontainer+sandbox"


class TestRenderHumanCount:
    def test_no_stats_shows_placeholder(self):
        ctx = _make_ctx(claude_stats=None)
        result = render_human_count(ctx)
        assert "👤  -" in result[0][0]

    def test_with_stats_shows_count(self):
        stats = _make_claude_stats(interaction_count=10)
        ctx = _make_ctx(claude_stats=stats, stats=_make_stats(steers_count=3))
        result = render_human_count(ctx)
        assert "7" in result[0][0]


class TestRenderRobotCount:
    def test_shows_steers_count(self):
        ctx = _make_ctx(stats=_make_stats(steers_count=5))
        result = render_robot_count(ctx)
        assert "5" in result[0][0]


class TestRenderStandingOrders:
    def test_no_instructions_shows_dash(self):
        session = _make_session(standing_instructions=None)
        ctx = _make_ctx(session=session)
        result = render_standing_orders(ctx)
        assert "➖" in result[0][0]

    def test_complete_instructions_show_checkmark(self):
        session = _make_session(standing_instructions="do stuff", standing_orders_complete=True)
        ctx = _make_ctx(session=session)
        result = render_standing_orders(ctx)
        assert "✓" in result[0][0]

    def test_preset_instructions_show_preset_name(self):
        session = _make_session(standing_instructions="do stuff", standing_instructions_preset="mypreset")
        ctx = _make_ctx(session=session)
        result = render_standing_orders(ctx)
        assert "mypreset" in result[0][0]

    def test_custom_instructions_show_clipboard(self):
        session = _make_session(standing_instructions="custom orders")
        ctx = _make_ctx(session=session)
        result = render_standing_orders(ctx)
        assert "📋" in result[0][0]


class TestRenderHeartbeat:
    def test_disabled_shows_placeholder(self):
        session = _make_session(heartbeat_enabled=False)
        ctx = _make_ctx(session=session)
        result = render_heartbeat(ctx)
        assert "💓    -" in result[0][0]

    def test_paused_shows_frequency_dimmed_with_pause_symbol(self):
        session = _make_session(heartbeat_enabled=True, heartbeat_paused=True)
        ctx = _make_ctx(session=session)
        result = render_heartbeat(ctx)
        # Frequency still visible (dimmed) in first segment
        assert "💓" in result[0][0]
        assert "5.0m" in result[0][0]
        # Pause symbol in second segment
        assert "⏸" in result[1][0]

    def test_active_shows_frequency_and_next_time(self):
        now = datetime.now()
        last_hb = (now - timedelta(minutes=2)).isoformat()
        session = _make_session(
            heartbeat_enabled=True,
            heartbeat_paused=False,
            heartbeat_frequency_seconds=300,
            last_heartbeat_time=last_hb,
        )
        ctx = _make_ctx(session=session)
        result = render_heartbeat(ctx)
        assert len(result) == 2
        assert "💓" in result[0][0]
        assert "@" in result[1][0]

    def test_active_no_last_hb_uses_start_time(self):
        session = _make_session(
            heartbeat_enabled=True,
            heartbeat_paused=False,
            heartbeat_frequency_seconds=300,
            last_heartbeat_time=None,
            start_time="2025-01-15T10:00:00",
        )
        ctx = _make_ctx(session=session)
        result = render_heartbeat(ctx)
        assert len(result) == 2
        assert "@" in result[1][0]


# ===========================================================================
# Priority column render tests
# ===========================================================================

class TestRenderAgentValue:
    def test_full_detail_shows_numeric(self):
        session = _make_session(agent_value=1500)
        ctx = _make_ctx(session=session, summary_detail="full")
        result = render_agent_value(ctx)
        assert "1500" in result[0][0]

    def test_low_detail_high_priority(self):
        session = _make_session(agent_value=2000)
        ctx = _make_ctx(session=session, summary_detail="low")
        result = render_agent_value(ctx)
        assert "⏫" in result[0][0]

    def test_low_detail_low_priority(self):
        session = _make_session(agent_value=500)
        ctx = _make_ctx(session=session, summary_detail="low")
        result = render_agent_value(ctx)
        assert "⏬" in result[0][0]

    def test_low_detail_normal_priority(self):
        session = _make_session(agent_value=1000)
        ctx = _make_ctx(session=session, summary_detail="low")
        result = render_agent_value(ctx)
        assert "➖" in result[0][0]


# ===========================================================================
# Plain render function tests
# ===========================================================================

class TestRenderStatusPlain:
    def test_returns_symbol_and_status_name(self):
        ctx = _make_ctx(status_symbol="🟢", status="running")
        result = render_status_plain(ctx)
        assert "🟢" in result
        assert "running" in result

    def test_names_which_rest_a_white_light_is(self):
        """done and waiting_oversight share ⚪: the name comes from the status."""
        assert "waiting_oversight" in render_status_plain(
            _make_ctx(status_symbol="⚪", status="waiting_oversight"))
        assert " done" in render_status_plain(_make_ctx(status_symbol="⚪", status="done"))

    def test_includes_time_in_state(self):
        state_since = (datetime.now() - timedelta(seconds=90)).isoformat()
        stats = _make_stats(state_since=state_since)
        ctx = _make_ctx(stats=stats)
        result = render_status_plain(ctx)
        assert "(" in result  # has time in parens


class TestRenderUptimePlain:
    def test_returns_uptime(self):
        ctx = _make_ctx(uptime="2.5h")
        assert render_uptime_plain(ctx) == "↑2.5h"


class TestRenderTimePlain:
    def test_includes_active_stalled_pct(self):
        ctx = _make_ctx(green_time=3600, non_green_time=1200, sleep_time=0)
        result = render_time_plain(ctx)
        assert "▶" in result
        assert "⏸" in result
        assert "75%" in result

    def test_includes_sleep_when_nonzero(self):
        ctx = _make_ctx(green_time=3600, non_green_time=1200, sleep_time=600)
        result = render_time_plain(ctx)
        assert "💤" in result


class TestRenderTokenCountPlain:
    def test_no_stats_returns_none(self):
        ctx = _make_ctx(claude_stats=None)
        assert render_token_count_plain(ctx) is None

    def test_with_stats_shows_tokens(self):
        stats = _make_claude_stats(total_tokens=150000, current_context_tokens=50000)
        ctx = _make_ctx(claude_stats=stats)
        result = render_token_count_plain(ctx)
        assert "Σ" in result


class TestRenderCostPlain:
    def test_no_stats_returns_none(self):
        ctx = _make_ctx(claude_stats=None)
        assert render_cost_plain(ctx) is None

    def test_shows_cost(self):
        stats = _make_claude_stats()
        session = _make_session()
        session.stats.estimated_cost_usd = 1.5
        ctx = _make_ctx(claude_stats=stats, session=session)
        result = render_cost_plain(ctx)
        assert "$" in result

    def test_with_budget_shows_slash(self):
        stats = _make_claude_stats()
        session = _make_session(cost_budget_usd=5.0)
        session.stats.estimated_cost_usd = 1.5
        ctx = _make_ctx(claude_stats=stats, session=session)
        result = render_cost_plain(ctx)
        assert "/" in result


class TestRenderGitDiffPlain:
    def test_no_diff_returns_none(self):
        ctx = _make_ctx(git_diff_stats=None)
        assert render_git_diff_plain(ctx) is None

    def test_with_diff_shows_files_and_lines(self):
        ctx = _make_ctx(git_diff_stats=(5, 100, 20))
        result = render_git_diff_plain(ctx)
        assert "Δ5" in result
        assert "+100" in result
        assert "-20" in result


class TestRenderWorkPlain:
    def test_no_stats_returns_none(self):
        ctx = _make_ctx(claude_stats=None)
        assert render_work_plain(ctx) is None

    def test_with_stats_shows_median_and_counts(self):
        stats = _make_claude_stats(interaction_count=10, median_work_time=120)
        ctx = _make_ctx(claude_stats=stats, stats=_make_stats(steers_count=3), median_work=120)
        result = render_work_plain(ctx)
        assert "⌚" in result
        assert "👤 7 human" in result
        assert "🤖 3 robot" in result


class TestRenderAgentsPlain:
    def test_shows_background_bashes(self):
        ctx = _make_ctx(live_subagent_count=2, background_bash_count=3)
        result = render_agents_plain(ctx)
        assert "🐚 3" in result
        assert "🤿" not in result  # subagents are the SubAgents column's, same label

    def test_the_agents_line_carries_the_subagents_too(self):
        ctx = _make_ctx(swarm_rollup={"total": 5, "running": 2, "ok": 3},
                        background_bash_count=1)
        lines = dict(render_cli_stats(ctx))
        assert lines["Agents"] == "👥 ▶2 ✅3 (5 delegated)  🐚 1 background bashes"
        lines = dict(render_cli_stats(_make_ctx(live_subagent_count=2)))
        assert lines["Agents"].startswith("👥 ▶2 subagents running")


class TestRenderRepoNamePlain:
    def test_returns_repo_name(self):
        ctx = _make_ctx(repo_name="my-repo")
        assert render_repo_name_plain(ctx) == "my-repo"

    def test_hidden_when_all_names_match(self):
        ctx = _make_ctx(repo_name="my-repo", all_names_match_repos=True)
        assert render_repo_name_plain(ctx) is None


class TestRenderBranchPlain:
    def test_returns_branch(self):
        ctx = _make_ctx(branch="feature/foo")
        assert render_branch_plain(ctx) == "feature/foo"


class TestRenderModePlain:
    def test_normal_mode(self):
        session = _make_session(permissiveness_mode="normal", enhanced_context_enabled=False)
        ctx = _make_ctx(session=session)
        result = render_mode_plain(ctx)
        assert "👮 normal" in result
        assert "disabled" in result

    def test_bypass_with_enhanced_context(self):
        session = _make_session(permissiveness_mode="bypass", enhanced_context_enabled=True)
        ctx = _make_ctx(session=session)
        result = render_mode_plain(ctx)
        assert "🔥 bypass" in result
        assert "🎣 enabled" in result


class TestRenderHeartbeatPlain:
    def test_disabled(self):
        session = _make_session(heartbeat_enabled=False)
        ctx = _make_ctx(session=session)
        assert render_heartbeat_plain(ctx) == "disabled"

    def test_paused(self):
        session = _make_session(heartbeat_enabled=True, heartbeat_paused=True)
        ctx = _make_ctx(session=session)
        result = render_heartbeat_plain(ctx)
        assert "paused" in result

    def test_active_with_next_time(self):
        now = datetime.now()
        last_hb = (now - timedelta(minutes=2)).isoformat()
        session = _make_session(
            heartbeat_enabled=True,
            heartbeat_paused=False,
            heartbeat_frequency_seconds=300,
            last_heartbeat_time=last_hb,
        )
        ctx = _make_ctx(session=session)
        result = render_heartbeat_plain(ctx)
        assert "💓" in result
        assert "@" in result


class TestRenderOrdersPlain:
    def test_no_instructions_returns_none(self):
        session = _make_session(standing_instructions=None)
        ctx = _make_ctx(session=session)
        assert render_orders_plain(ctx) is None

    def test_with_instructions_shows_text(self):
        session = _make_session(standing_instructions="do the thing")
        ctx = _make_ctx(session=session)
        result = render_orders_plain(ctx)
        assert "📋" in result
        assert "do the thing" in result

    def test_complete_shows_checkmark(self):
        session = _make_session(standing_instructions="done", standing_orders_complete=True)
        ctx = _make_ctx(session=session)
        result = render_orders_plain(ctx)
        assert "✓" in result


class TestRenderValuePlain:
    def test_returns_value_string(self):
        session = _make_session(agent_value=1500)
        ctx = _make_ctx(session=session)
        assert render_value_plain(ctx) == "1500"


# ===========================================================================
# build_cli_context tests
# ===========================================================================

class TestBuildCliContext:
    def test_returns_column_context(self):
        session = _make_session()
        stats = session.stats
        ctx = build_cli_context(session, stats, None, None, "running", 0, 0)
        assert isinstance(ctx, ColumnContext)

    def test_passes_budget_flag(self):
        session = _make_session()
        ctx = build_cli_context(session, session.stats, None, None, "running", 0, 0,
                                fleet=FleetFlags(any_has_budget=True))
        assert ctx.fleet.any_has_budget is True

    def test_sets_live_counts(self):
        session = _make_session()
        ctx = build_cli_context(session, session.stats, None, None, "running", 5, 3)
        assert ctx.background_bash_count == 5
        assert ctx.live_subagent_count == 3

    def test_parses_state_since(self):
        session = _make_session()
        state_since = "2025-01-15T12:00:00"
        session.stats.state_since = state_since
        ctx = build_cli_context(session, session.stats, None, None, "running", 0, 0)
        assert ctx.status_changed_at is not None


# ===========================================================================
# render_cli_stats tests
# ===========================================================================

class TestRenderCliStats:
    def test_returns_list_of_tuples(self):
        ctx = _make_ctx()
        result = render_cli_stats(ctx)
        assert isinstance(result, list)
        for label, value in result:
            assert isinstance(label, str)
            assert isinstance(value, str)

    def test_includes_status_label(self):
        ctx = _make_ctx()
        result = render_cli_stats(ctx)
        labels = [label for label, _ in result]
        assert "Status" in labels

    def test_skips_columns_returning_none(self):
        """Columns whose render_plain returns None are excluded."""
        ctx = _make_ctx(claude_stats=None, git_diff_stats=None)
        result = render_cli_stats(ctx)
        labels = [label for label, _ in result]
        # Tokens/Cost return None when no claude_stats
        assert "Tokens" not in labels
        assert "Cost" not in labels
        # Git returns None when no diff stats
        assert "Git" not in labels

    def test_includes_tokens_when_stats_present(self):
        stats = _make_claude_stats()
        session = _make_session()
        session.stats.estimated_cost_usd = 1.0
        ctx = _make_ctx(claude_stats=stats, session=session)
        result = render_cli_stats(ctx)
        labels = [label for label, _ in result]
        assert "Tokens" in labels
        assert "Cost" in labels

    def test_all_expected_labels_present(self):
        """With full data, all expected labels appear."""
        stats = _make_claude_stats()
        session = _make_session(standing_instructions="test orders")
        session.stats.estimated_cost_usd = 1.0
        ctx = _make_ctx(
            claude_stats=stats,
            session=session,
            git_diff_stats=(5, 100, 20),
        )
        result = render_cli_stats(ctx)
        labels = [label for label, _ in result]
        for expected in ["Status", "Repo", "Branch", "Uptime", "Time", "Tokens", "Cost", "Git",
                         "Work", "Agents", "Mode", "Orders", "Heartbeat", "Value"]:
            assert expected in labels, f"Missing label: {expected}"


class TestRenderPrNumber:
    """Tests for PR number column rendering."""

    def test_pr_number_set(self):
        """Should render PR# when pr_number is set on context."""
        ctx = _make_ctx(pr_number=123)
        result = render_pr_number(ctx)
        assert result is not None
        text = result[0][0]
        assert "PR#123" in text

    def test_pr_number_none(self):
        """Should return None when pr_number is not set."""
        ctx = _make_ctx(pr_number=None)
        result = render_pr_number(ctx)
        assert result is None

    def test_pr_number_plain_set(self):
        """Should render plain text PR# when set."""
        ctx = _make_ctx(pr_number=42)
        result = COLUMNS_BY_ID["pr_number"].render_plain(ctx)
        assert result == "PR#42"

    def test_pr_number_plain_none(self):
        """Should return None when pr_number not set."""
        ctx = _make_ctx(pr_number=None)
        result = COLUMNS_BY_ID["pr_number"].render_plain(ctx)
        assert result is None


# ===========================================================================
# Subtree cost column render tests
# ===========================================================================

class TestRenderSubtreeCost:
    def test_shows_subtree_cost(self):
        ctx = _make_ctx(subtree_cost_usd=5.50, any_has_subtree_cost=True, show_cost="cost")
        result = render_subtree_cost(ctx)
        assert result is not None
        assert "Σ" in result[0][0]
        assert "$" in result[0][0]

    def test_returns_none_when_zero(self):
        ctx = _make_ctx(subtree_cost_usd=0.0, any_has_subtree_cost=True, show_cost="cost")
        result = render_subtree_cost(ctx)
        assert result is None

    def test_visibility_gate_on_column(self):
        """The subtree_cost column's visible callback gates on any_has_subtree_cost."""
        col = next(c for c in SUMMARY_COLUMNS if c.id == "subtree_cost")
        assert col.visible is not None
        # Not visible when no subtree costs
        ctx = _make_ctx(any_has_subtree_cost=False)
        assert col.visible(ctx) is False
        # Visible when any parent has subtree cost
        ctx = _make_ctx(any_has_subtree_cost=True)
        assert col.visible(ctx) is True


class TestRenderSubtreeCostPlain:
    def test_shows_subtree_cost(self):
        ctx = _make_ctx(subtree_cost_usd=3.25)
        result = render_subtree_cost_plain(ctx)
        assert result is not None
        assert "Σ" in result
        assert "$" in result

    def test_returns_none_when_zero(self):
        ctx = _make_ctx(subtree_cost_usd=0.0)
        result = render_subtree_cost_plain(ctx)
        assert result is None


# ===========================================================================
# Stats-less backend rows (agent-agnostic backends, Phase 2)
# ===========================================================================

class TestStatslessBackendRow:
    """A backend with no readable transcripts renders dashes, never zeros."""

    STATS_RENDERS = (
        render_token_count,
        render_context_usage,
        render_cost,
        render_joules,
        render_human_count,
        render_median_work_time,
    )

    def test_stats_columns_render_placeholders(self):
        session = _make_session()
        session.stats.estimated_cost_usd = 0.0
        for show_cost in ("tokens", "cost", "joules"):
            ctx = _make_ctx(
                session=session, claude_stats=None, median_work=0.0,
                show_cost=show_cost,
            )
            for render in self.STATS_RENDERS:
                segments = render(ctx) or []
                text = "".join(seg[0] for seg in segments)
                assert "-" in text, f"{render.__name__} has no placeholder: {text!r}"
                assert not any(c.isdigit() for c in text), (
                    f"{render.__name__} rendered a misleading number: {text!r}"
                )
                assert "$" not in text


class TestUniformColumns:
    """Columns every row shows the same value in hide themselves."""

    def test_same_host_on_every_row_is_uniform(self):
        from overcode.summary_columns import uniform_columns
        rows = [_make_ctx(has_sisters=True, local_hostname="shirka.local") for _ in range(3)]
        assert uniform_columns(rows)["host"] == "shirka.local"

    def test_differing_values_are_not_uniform(self):
        from overcode.summary_columns import uniform_columns
        rows = [_make_ctx(repo_name="overcode"), _make_ctx(repo_name="shirka")]
        assert "repo_name" not in uniform_columns(rows)
        assert "branch" in uniform_columns(rows)  # both on main

    def test_a_lone_agent_keeps_its_columns(self):
        from overcode.summary_columns import uniform_columns
        assert uniform_columns([_make_ctx()]) == {}

    def test_only_opted_in_columns_are_considered(self):
        from overcode.summary_columns import SUMMARY_COLUMNS, uniform_columns
        rows = [_make_ctx(), _make_ctx()]
        assert set(uniform_columns(rows)) <= {c.id for c in SUMMARY_COLUMNS if c.hide_when_uniform}

    def test_uniform_column_is_hidden(self):
        from overcode.summary_columns import COLUMNS_BY_ID, resolve_column_visible
        host = COLUMNS_BY_ID["host"]
        assert resolve_column_visible(host, "full", {}) is True
        assert resolve_column_visible(host, "full", {}, {"host": "shirka.local"}) is False

    def test_explicitly_enabled_column_stays(self):
        from overcode.summary_columns import COLUMNS_BY_ID, resolve_column_visible
        host = COLUMNS_BY_ID["host"]
        assert resolve_column_visible(host, "full", {"host": True}, {"host": "shirka.local"}) is True


# ===========================================================================
# Fleet flags: one rule for the TUI and `overcode list`
# ===========================================================================

class TestComputeFleetFlags:

    def _row(self, status="running", **kw):
        from types import SimpleNamespace
        from overcode.summary_columns import FleetRow
        row_fields = {k: kw.pop(k) for k in ("pr_number", "subtree_cost_usd", "window_burn",
                                              "has_status_detail", "has_swarm",
                                              "has_live_subagents",
                                              "has_quota", "has_workflow", "has_weft")
                      if k in kw}
        session = SimpleNamespace(**{
            "cost_budget_usd": 0.0, "oversight_policy": "wait", "oversight_timeout_seconds": 0.0,
            "model": None, "effort": None, "provider": "web", "backend": "claude-code",
            "cpu_percent": 0.0, "rss_bytes": 0, **kw})
        return FleetRow(session=session, status=status, **row_fields)

    def test_a_quiet_fleet_gates_everything_off(self):
        from overcode.summary_columns import compute_fleet_flags
        assert compute_fleet_flags([self._row(), self._row()]) == FleetFlags()
        assert compute_fleet_flags([]) == FleetFlags()

    def test_each_flag_from_one_row(self):
        from types import SimpleNamespace
        from overcode.summary_columns import compute_fleet_flags
        burn = SimpleNamespace(tokens_per_hour=10.0, cost_per_hour=0.0)
        cases = {
            "any_has_budget": self._row(cost_budget_usd=5.0),
            "any_has_oversight_timeout": self._row(oversight_policy="timeout",
                                                   oversight_timeout_seconds=300),
            "any_has_pr": self._row(pr_number=42),
            "any_has_model": self._row(model="claude-opus-4"),
            "any_has_effort": self._row(effort="high"),
            "any_has_provider": self._row(provider="bedrock"),
            "mixed_backends": self._row(backend="opencode"),
            "any_has_cpu": self._row(cpu_percent=12.0),
            "any_has_ram": self._row(rss_bytes=1024),
            "any_is_sleeping": self._row(status="busy_sleeping"),
            "any_has_status_detail": self._row(has_status_detail=True),
            "any_has_subtree_cost": self._row(subtree_cost_usd=1.5),
            "any_has_burn": self._row(window_burn=burn),
            "any_has_swarm": self._row(has_swarm=True),
            "any_has_live_subagents": self._row(has_live_subagents=True),
            "any_has_quota": self._row(has_quota=True),
            "any_has_workflow": self._row(has_workflow=True),
            "any_has_weft": self._row(has_weft=True),
            "any_has_tags": self._row(tags=["infra"]),
            "any_has_eval_cost": self._row(stats=SimpleNamespace(external_cost_usd=0.5)),
        }
        # swarm_types_shown comes from the TUI's expanded lines, never from
        # rows; the external-spend categories are tuples (test below)
        assert set(cases) == _FLEET_FIELDS - {"swarm_types_shown", "ext_categories", "ext_folded"}
        for name, row in cases.items():
            flags = compute_fleet_flags([self._row(), row])
            assert flags == FleetFlags(**{name: True}), name

    def test_external_spend_categories_by_fleet_total_capped(self):
        from types import SimpleNamespace
        from overcode.summary_columns import compute_fleet_flags

        def row(**by):
            return self._row(stats=SimpleNamespace(external_cost_usd=sum(by.values()),
                                                   external_by_category=by))
        flags = compute_fleet_flags([row(llm=1.0, compute=5.0), row(llm=4.5, a=0.1, b=0.2, c=0.3,
                                                                       d=0.4, e=0.05)])
        assert flags.ext_categories == ("llm", "compute", "d", "c", "b", "a")
        assert flags.ext_folded == ("e",)
        assert compute_fleet_flags([self._row()]).ext_categories == ()

    def test_a_timeout_needs_the_timeout_policy(self):
        from overcode.summary_columns import compute_fleet_flags
        row = self._row(oversight_policy="wait", oversight_timeout_seconds=300)
        assert not compute_fleet_flags([row]).any_has_oversight_timeout

    def test_one_backend_is_not_mixed(self):
        from overcode.summary_columns import compute_fleet_flags
        rows = [self._row(backend="opencode"), self._row(backend="opencode")]
        assert not compute_fleet_flags(rows).mixed_backends

    def test_zero_burn_is_no_burn(self):
        from types import SimpleNamespace
        from overcode.summary_columns import compute_fleet_flags
        burn = SimpleNamespace(tokens_per_hour=0.0, cost_per_hour=0.0)
        assert not compute_fleet_flags([self._row(window_burn=burn)]).any_has_burn


class TestResultMode:
    """A child's result is the summary's ``l`` result mode, not a column (0.6.1)."""

    @staticmethod
    def _text(task_result, task_reason="", emoji_free=False, width=200):
        from overcode.tui_helpers import get_summary_content_text
        return get_summary_content_text(
            mode="result", annotation=None, standing_instructions=None,
            standing_orders_complete=False, preset_name=None, ai_summary_short=None,
            ai_summary_context=None, heartbeat_enabled=False, heartbeat_paused=False,
            heartbeat_frequency_seconds=0, heartbeat_instruction=None,
            summarizer_enabled=True, remaining_width=width, task_result=task_result,
            task_reason=task_reason, emoji_free=emoji_free)

    def test_no_column(self):
        from overcode.summary_columns import COLUMNS_BY_ID
        assert "task_result" not in COLUMNS_BY_ID

    def test_glyph_and_full_reason(self):
        assert self._text("failure", "3 integration tests\n still fail") == (
            "❌ 3 integration tests still fail", "bold_red")
        assert self._text("unreported") == ("📭 unreported", "bold_yellow")
        assert self._text("timeout", "Oversight timeout expired") == (
            "⌛ Oversight timeout expired", "bold_red")

    def test_no_reason_says_what_the_kind_means(self):
        assert self._text("success") == ("✅ reported success", "bold_green")

    def test_ascii_mode(self):
        assert self._text("success", "done", emoji_free=True)[0] == "ok done"

    def test_cut_to_the_room(self):
        assert self._text("failure", "x" * 80, width=20)[0] == "❌ " + "x" * 18

    def test_placeholder_without_a_result(self):
        assert self._text(None) == ("🏁 (no result)", "dim")

    def test_list_text_is_the_same(self):
        from overcode.tui_helpers import result_text
        assert result_text("failure", "x" * 40) == ("❌ " + "x" * 40, "red")
        assert result_text(None, "") is None


class TestChildRollup:
    def _text(self, **kw):
        from overcode.columns.render_performance import render_child_count
        return render_child_count(_make_ctx(**kw))[0][0]

    def test_non_zero_segments_only(self):
        rollup = {"working": 2, "unreported": 1, "success": 1, "failure": 1}
        assert self._text(child_count=5, child_rollup=rollup) == " 👶 5 ▶2 📭1 ✅1 ❌1"
        assert self._text(child_count=3, child_rollup={"working": 0, "unreported": 0,
                                                       "success": 3, "failure": 0}) == " 👶 3 ✅3"

    def test_without_a_rollup_just_the_count(self):
        assert self._text(child_count=2) == " 👶 2"
        assert self._text(child_count=0) == " 👶 0"

    def test_ascii_mode(self):
        text = self._text(child_count=2, child_rollup={"working": 1, "success": 1},
                          emoji_free=True)
        assert text == " Ch 2 >1 ok1"


class TestOversightCountdownAcrossTheAutumnChange:
    """25 Oct 2026, London: 02:00 BST becomes 01:00 GMT."""

    @pytest.fixture
    def london(self, monkeypatch):
        import time

        if not hasattr(time, "tzset"):
            pytest.skip("needs time.tzset")
        monkeypatch.setenv("TZ", "Europe/London")
        time.tzset()
        yield
        monkeypatch.undo()
        time.tzset()

    def test_a_deadline_after_the_change_counts_down_the_real_time_left(self, london, monkeypatch):
        from datetime import timezone

        from overcode.columns import render_supervision
        from overcode.columns.render_supervision import render_oversight_countdown

        staged = datetime(2026, 10, 25, 0, 50, tzinfo=timezone.utc).timestamp()  # 01:50 BST
        deadline_at = staged + 1800  # 01:20 GMT, stamped naive '01:20'
        session = _make_session(status="waiting_oversight",
                                oversight_deadline="2026-10-25T01:20:00",
                                oversight_deadline_at=deadline_at)
        now = staged + 300  # 01:55 BST: 25 min left
        frozen = type("Frozen", (datetime,), {
            "now": classmethod(lambda cls, tz=None: datetime.fromtimestamp(now))})
        monkeypatch.setattr(render_supervision, "datetime", frozen)
        ctx = _make_ctx(session=session, status="waiting_oversight",
                        oversight_deadline="2026-10-25T01:20:00")
        [(text, style)] = render_oversight_countdown(ctx)
        assert text.endswith("25m00s")
        assert "yellow" in style


class TestInSessionPermissionMode:
    """The MOD column overlays the status bar's in-session mode (#444)."""

    @pytest.mark.parametrize("launch, in_session, mode", [
        ("normal", "", "normal"),
        ("normal", "accept_edits", "accept_edits"),
        ("normal", "auto", "auto"),
        ("normal", "plan", "plan"),
        ("bypass", "accept_edits", "accept_edits"),  # the status bar is the live mode
        ("permissive", "auto", "auto"),
        ("bypass", "", "bypass"),
        ("bypass", "plan", "plan"),
    ])
    def test_effective_mode(self, launch, in_session, mode):
        from overcode.status_constants import effective_permission_mode
        assert effective_permission_mode(launch, in_session) == mode
        session = _make_session(permissiveness_mode=launch)
        assert _make_ctx(session=session, in_session_mode=in_session).effective_permission_mode == mode

    @pytest.mark.parametrize("in_session, emoji, ascii_code", [
        ("accept_edits", "⚡", ">>"),
        ("auto", "🧠", "A~"),
        ("plan", "🧭", "P?"),
    ])
    def test_cell_and_plain_render(self, in_session, emoji, ascii_code):
        session = _make_session(permissiveness_mode="normal")
        for emoji_free, glyph in ((False, emoji), (True, ascii_code)):
            ctx = build_cli_context(session, session.stats, None, None, "running", 0, 0,
                                    in_session_mode=in_session, emoji_free=emoji_free)
            assert render_permission_mode(ctx)[0][0] == f" {glyph}"
            assert render_mode_plain(ctx).startswith(f"{glyph} {in_session}")

    def test_emoji_free_has_no_emoji(self):
        session = _make_session(permissiveness_mode="normal", enhanced_context_enabled=True)
        ctx = build_cli_context(session, session.stats, None, None, "running", 0, 0,
                                in_session_mode="auto", emoji_free=True)
        text = render_permission_mode(ctx)[0][0] + render_mode_plain(ctx)
        assert all(ord(ch) < 0x2000 for ch in text), text

    def test_new_emoji_are_emoji_presentation(self):
        import unicodedata
        from overcode.status_constants import PERMISSIVENESS_EMOJIS
        for mode in ("auto", "plan"):
            glyph = PERMISSIVENESS_EMOJIS[mode]
            assert len(glyph) == 1 and unicodedata.east_asian_width(glyph) == "W"

    def test_sorts_by_the_mode_shown(self):
        session = _make_session(permissiveness_mode="normal")
        ctx = _make_ctx(session=session, in_session_mode="plan")
        assert COLUMNS_BY_ID["permission_mode"].sort_key(ctx) == "plan"

    def test_hover_names_the_mode_and_the_launch(self):
        from overcode.columns.hover import hover_permission_mode
        assert COLUMNS_BY_ID["permission_mode"].hover is hover_permission_mode
        session = _make_session(permissiveness_mode="normal")
        tip = hover_permission_mode(_make_ctx(session=session, in_session_mode="auto")).plain
        assert "🧠" in tip and "auto mode" in tip and "launched normal" in tip
        tip = hover_permission_mode(_make_ctx(session=session)).plain
        assert "👮" in tip and "launched" not in tip
        tip = hover_permission_mode(_make_ctx(session=session, in_session_mode="plan",
                                              emoji_free=True)).plain
        assert "P?" in tip and "🧭" not in tip


class TestKindGap:
    """KIND sits right before NAME: its cell ends in a gap ("agentalpha" ran together)."""

    @pytest.mark.parametrize("kind", ["agent", "child", "bg"])
    def test_agent_row(self, kind):
        from unittest.mock import PropertyMock, patch
        from overcode.columns.render_identity import render_kind
        ctx = _make_ctx()
        with patch.object(type(ctx), "agent_kind", new_callable=PropertyMock, return_value=kind):
            (text, _), = render_kind(ctx)
        assert text.endswith(" ") and text.rstrip() == kind and len(text) == 6

    def test_virtual_row(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from overcode.columns import render_virtual
        line = SimpleNamespace(kind="member", row={"kind": "subagent"})
        with patch.object(render_virtual, "_line", return_value=line):
            (text, _), = render_virtual.render_virtual_kind(_make_ctx())
        assert text.endswith(" ") and len(text) == 6


# ===========================================================================
# TAG: an agent's tags (#356)
# ===========================================================================

class TestTagsColumn:
    def _cell(self, tags, detail="full"):
        from overcode.columns.render_identity import render_tags
        (text, style), = render_tags(_make_ctx(session=_make_session(tags=tags),
                                               summary_detail=detail))
        return text, style

    def test_tags_as_hashtags_in_their_order(self):
        assert self._cell(["infra", "paper"])[0] == " #infra #paper"

    def test_no_tags_is_a_dim_placeholder(self):
        text, style = self._cell([])
        assert text == " -" and style.startswith("dim")

    def test_what_does_not_fit_is_counted(self):
        # low fits 12 characters: "#infra" and " +2", not "#paper" too
        assert self._cell(["infra", "paper", "urgent"], "low")[0] == " #infra +2"
        text = self._cell(["infra", "paper", "urgent"], "full")[0]
        assert text == " #infra #paper #urgent"

    def test_a_first_tag_too_long_is_cut(self):
        text = self._cell(["an-extremely-long-tag-name", "x"], "low")[0]
        assert text.endswith("… +1") and len(text) - 1 <= 12

    def test_plain_hover_and_sort(self):
        from overcode.columns.hover import hover_tags
        from overcode.summary_columns import SUMMARY_COLUMNS
        col = next(c for c in SUMMARY_COLUMNS if c.id == "tags")
        ctx = _make_ctx(session=_make_session(tags=["Paper", "infra"]))
        assert col.render_plain(ctx) == "#Paper #infra"
        assert hover_tags(ctx).plain == "Tags\n#Paper\n#infra"
        assert col.sort_key(ctx) == "paper"  # as the tag sort groups them
        none = _make_ctx(session=_make_session(tags=[]))
        assert col.render_plain(none) is None and col.sort_key(none) is None
        assert hover_tags(none) is None

    def test_shown_only_while_some_agent_has_a_tag_and_gives_way(self):
        from overcode.summary_columns import SUMMARY_COLUMNS
        col = next(c for c in SUMMARY_COLUMNS if c.id == "tags")
        assert col.gives_way and col.hide_when_uniform
        assert not col.visible(_make_ctx(fleet=FleetFlags()))
        assert col.visible(_make_ctx(fleet=FleetFlags(any_has_tags=True)))

    def test_one_shared_tag_set_is_uniform(self):
        from overcode.summary_columns import uniform_columns
        same = [_make_ctx(session=_make_session(tags=["ui"])) for _ in range(2)]
        assert uniform_columns(same).get("tags") == "#ui"
        mixed = same + [_make_ctx(session=_make_session(tags=[]))]
        assert "tags" not in uniform_columns(mixed)
