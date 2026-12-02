"""
`overcode doctor` — diagnose agents with broken hook configuration (#435).

Identifies agents whose agent-CLI process was started without overcode's
telemetry injection (most commonly because the user manually relaunched inside
the tmux window, bypassing `overcode restart`). Optionally auto-relaunches
broken agents to reinject hooks.
"""

from typing import Annotated

import typer
from rich import print as rprint
from rich.table import Table

from ._shared import app, SessionOption


@app.command()
def doctor(
    session: SessionOption = "agents",
    fix: Annotated[
        bool,
        typer.Option("--fix", help="Restart agents whose process is missing overcode telemetry"),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Show the full agent argv for each agent"),
    ] = False,
):
    """Diagnose which agents have broken hook configuration.

    An agent only emits hook-based state changes (PostToolUse, Stop, etc.)
    if its process carries overcode's telemetry injection (Claude Code:
    `--settings`; opencode: the bundled plugin; codex: pane polling only in
    Phase 1, so codex agents always read as healthy here for now). This command
    inspects each live agent's process and flags ones that are
    missing the injection — typically because they were relaunched
    manually in the tmux pane.

    Use --fix to `overcode restart` broken agents, which re-injects --settings.
    """
    from ..launcher import AgentLauncher
    from ..doctor import (
        inspect_agent,
        snapshot_process_table,
        SEVERITY_ERROR,
        SEVERITY_WARNING,
        VERDICT_OK,
        VERDICT_MISSING_SETTINGS,
        VERDICT_NO_CLAUDE,
        VERDICT_WINDOW_GONE,
        VERDICT_REMOTE,
        VERDICT_TELEMETRY_DISABLED,
    )
    from ..stats_reader import stats_reader_for_session
    from ..monitor_daemon import is_monitor_daemon_running

    launcher = AgentLauncher(session)
    # list_sessions is read-only: doctor inspects, never mutates
    sessions = [s for s in launcher.list_sessions()
                if s.status != "terminated"]

    # Global, and independent of agents: the TUI's keys vs the terminal it
    # runs in — VSCode swallows some default keys (#510).
    try:
        from ..config import get_tmux_toggle_key
        from ..keymap import terminal_findings
        from rich.markup import escape
        for finding in terminal_findings(tmux_toggle_key=get_tmux_toggle_key()):
            rprint(f"[yellow]⚠[/yellow] {escape(finding)}")
    except Exception:
        pass

    if not sessions:
        rprint("[dim]No running agents in session '[bold]{}[/bold]'[/dim]".format(session))
        _print_storage(session, launcher.sessions)
        return

    # Single ps snapshot shared across all agents.
    children, argv_by_pid = snapshot_process_table()
    daemon_running = is_monitor_daemon_running(session)

    results = []
    for sess in sessions:
        pane_pid = None
        live_stats = None
        if not getattr(sess, "is_remote", False):
            pane_pid = launcher.tmux.get_pane_pid(sess.tmux_window)
            try:
                live_stats = stats_reader_for_session(sess).get_stats(sess)
            except Exception:
                live_stats = None
        results.append(inspect_agent(
            sess, pane_pid, children, argv_by_pid,
            live_stats=live_stats,
            daemon_running=daemon_running,
        ))

    # Print table
    table = Table(title=f"Agent hook health — session '{session}'")
    table.add_column("Agent", style="bold")
    table.add_column("Verdict")
    table.add_column("Launcher")
    table.add_column("PID")
    table.add_column("Issues")
    table.add_column("Details")

    verdict_style = {
        VERDICT_OK: "[green]✓ ok[/green]",
        VERDICT_MISSING_SETTINGS: "[red]✗ no --settings[/red]",
        VERDICT_NO_CLAUDE: "[yellow]? no process[/yellow]",
        VERDICT_WINDOW_GONE: "[dim]window gone[/dim]",
        VERDICT_REMOTE: "[dim]remote[/dim]",
        VERDICT_TELEMETRY_DISABLED: "[dim]○ telemetry off[/dim]",
    }

    def _issues_cell(findings):
        if not findings:
            return "[dim]—[/dim]"
        errors = sum(1 for f in findings if f.severity == SEVERITY_ERROR)
        warnings = sum(1 for f in findings if f.severity == SEVERITY_WARNING)
        parts = []
        if errors:
            parts.append(f"[red]{errors}✗[/red]")
        if warnings:
            parts.append(f"[yellow]{warnings}⚠[/yellow]")
        return " ".join(parts)

    for r in results:
        table.add_row(
            r.name,
            verdict_style.get(r.verdict, r.verdict),
            r.launcher_version or "[dim]—[/dim]",
            str(r.claude_pid) if r.claude_pid else "[dim]—[/dim]",
            _issues_cell(r.data_findings),
            r.details,
        )

    rprint(table)

    # Detail findings below the table
    flagged = [r for r in results if r.data_findings]
    if flagged:
        rprint()
        rprint("[bold]Data-quality findings:[/bold]")
        for r in flagged:
            rprint(f"  [bold]{r.name}[/bold]")
            for f in r.data_findings:
                badge = "[red]✗[/red]" if f.severity == SEVERITY_ERROR else "[yellow]⚠[/yellow]"
                rprint(f"    {badge} [dim]{f.code}[/dim]: {f.message}")

    if verbose:
        rprint()
        for r in results:
            if r.claude_argv:
                rprint(f"[bold]{r.name}[/bold] argv:")
                rprint(f"  [dim]{r.claude_argv}[/dim]")

    broken = [r for r in results if r.verdict == VERDICT_MISSING_SETTINGS]
    ok_count = sum(1 for r in results if r.verdict == VERDICT_OK)
    findings_count = sum(len(r.data_findings) for r in results)

    rprint()
    if broken:
        rprint(f"[red]✗[/red] {len(broken)} broken, [green]{ok_count}[/green] ok, "
               f"{len(results) - len(broken) - ok_count} other")
        if not fix:
            names = " ".join(r.name for r in broken)
            rprint(f"[dim]Fix with: overcode restart {names}[/dim]")
            rprint("[dim]Or: overcode doctor --fix[/dim]")
    else:
        rprint(f"[green]✓[/green] all {ok_count} agents have hooks injected")

    if findings_count:
        rprint(f"[yellow]⚠[/yellow] {findings_count} data-quality "
               f"finding{'s' if findings_count != 1 else ''} across "
               f"{len(flagged)} agent{'s' if len(flagged) != 1 else ''}")

    # Global (not per-agent), per backend present in the fleet: a version
    # outside the tested range (every non-Claude backend's status detection
    # reads on-screen chrome that drifts across releases), plus whatever
    # else that backend knows to check — opencode's autoupdate setting,
    # grok's subscription auth, hermes's plugin enablement / provider setup,
    # opencode2's rolling-preview build,
    # and each stats store's schema drift. Each adapter answers through its
    # ``doctor_findings()`` (see AgentBackendBase in backends/base.py);
    # only backends that actually have an agent in the fleet are consulted.
    from ..backends import UnknownBackendError, get_backend, session_backend_name
    present = {session_backend_name(s) for s in sessions}
    for backend_name in sorted(present):
        try:
            backend = get_backend(backend_name)
        except UnknownBackendError:
            continue
        try:
            for finding in backend.doctor_findings():
                rprint(f"[yellow]⚠[/yellow] {finding}")
        except Exception:
            pass

    # Global (not per-agent): bundled skills drifted from what's installed.
    # Affects every agent, so it's surfaced once rather than duplicated per row.
    try:
        from ..bundled_skills import any_skills_stale
        if any_skills_stale():
            rprint("[yellow]⚠[/yellow] installed skills differ from bundled "
                   "versions — run [bold]overcode skills install[/bold]")
    except Exception:
        pass

    # Global (not per-agent): agent_status_history.csv / event_loop_timing.csv
    # disk usage (#465, #468) — both are shared per-session files, not per-agent.
    try:
        from ..status_history import disk_usage_findings
        for finding in disk_usage_findings(session):
            rprint(f"[yellow]⚠[/yellow] {finding}")
    except Exception:
        pass

    # Global: model_pricing rows the bedrock discount may apply to twice
    try:
        from ..config import _cached_config
        from ..doctor import pricing_config_findings
        for finding in pricing_config_findings(_cached_config()):
            rprint(f"[yellow]⚠[/yellow] {finding}")
    except Exception:
        pass

    # Global: the Claude price table in use is older than pricing.table_max_age_days
    try:
        from rich.markup import escape
        from ..config import _cached_config
        from ..price_table import max_age_days_from
        from ..price_table import staleness_findings as price_table_staleness
        for finding in price_table_staleness(max_age_days_from(_cached_config())):
            rprint(f"[yellow]⚠[/yellow] {escape(finding)}")
    except Exception:
        pass

    # Global: the subscription quota model drifts from what the account shows
    try:
        import time as _time
        from rich.markup import escape
        from ..config import get_quota_config
        from ..doctor import quota_findings
        from ..quota_engine import UsageStore, default_account, quota_status
        cfg = get_quota_config()
        if cfg["enabled"]:
            now = _time.time()
            status = quota_status(UsageStore(), default_account(), cfg, now=now)
            for finding in quota_findings(status, now):
                rprint(f"[yellow]⚠[/yellow] {escape(finding)}")
    except Exception:
        pass

    # Global: the models.dev catalog behind CTX%/pricing is stale (#473).
    try:
        from ..model_metadata import staleness_findings
        for finding in staleness_findings():
            rprint(f"[yellow]⚠[/yellow] {finding}")
    except Exception:
        pass

    _print_storage(session, launcher.sessions)

    if fix and broken:
        rprint()
        rprint("[bold]Restarting broken agents...[/bold]")
        from ..session_manager import SessionManager
        sm = SessionManager()
        for r in broken:
            sess = (sm.get_session(r.session_id) if r.session_id
                    else sm.resolve_session_name(r.name))
            if sess is None:
                rprint(f"  [yellow]skip {r.name} — session vanished[/yellow]")
                continue
            # fresh=False → resume the existing agent session so history is preserved;
            # the new shell line rebuilt by the launcher will include --settings.
            if launcher.restart(sess, fresh=False):
                rprint(f"  [green]✓[/green] restarted {r.name}")
            else:
                rprint(f"  [red]✗[/red] failed to restart {r.name}")


def _print_storage(session: str, session_manager) -> None:
    """The session's storage: agent directories, bundles, archive, ledger (never fails)."""
    try:
        from ..config import get_session_archive_config
        from ..doctor import storage_findings, storage_notes, storage_report

        report = storage_report(session, session_manager)
        grace = get_session_archive_config()["terminated_grace_seconds"]
    except Exception:
        return

    def mb(n):
        return f"{n / (1024 * 1024):.1f} MB" if n >= 1024 * 1024 else f"{n / 1024:.0f} KB"

    rprint()
    rprint(f"[bold]Storage[/bold] [dim](layout {report['layout']})[/dim]")
    rprint(f"  agents/   {report['agent_dirs']} directories for {report['live']} live agents, "
           f"{mb(report['agent_bytes'])}"
           + (f", {report['orphans']} orphaned" if report["orphans"] else ""))
    rprint(f"  bundles/  {report['bundles']} days, {mb(report['bundle_bytes'])}")
    rprint(f"  archive/  {report['archive_files']} files, {mb(report['archive_bytes'])}")
    rprint(f"  ledger/   {report['ledger_files']} files, {mb(report['ledger_bytes'])}")
    for note in storage_notes(report):
        rprint(f"[dim]  {note}[/dim]")
    for finding in storage_findings(report, terminated_grace_seconds=grace):
        rprint(f"[yellow]⚠[/yellow] {finding}")
    try:
        from ..doctor import gateway_findings

        for finding in gateway_findings():
            rprint(f"[yellow]⚠[/yellow] {finding}")
    except Exception as e:
        rprint(f"[yellow]⚠[/yellow] spend gateway check failed: {e}")
    try:
        from ..doctor import billing_findings

        for finding in billing_findings(session_manager):
            rprint(f"[yellow]⚠[/yellow] {finding}")
    except Exception:
        pass
