"""
Shared CLI state: Typer apps, console, options, and utilities.
"""

from typing import Annotated

import typer
from rich.console import Console

# Main app
app = typer.Typer(
    name="overcode",
    help="Manage and supervise coding agents (Claude Code, opencode, opencode2, codex, grok, hermes)",
    no_args_is_help=False,
    invoke_without_command=True,
    rich_markup_mode="rich",
)


# Monitor daemon subcommand group
monitor_daemon_app = typer.Typer(
    name="monitor-daemon",
    help="Manage the Monitor Daemon (metrics/state tracking)",
    no_args_is_help=False,
    invoke_without_command=True,
)
app.add_typer(monitor_daemon_app, name="monitor-daemon")

# Supervisor daemon subcommand group
supervisor_daemon_app = typer.Typer(
    name="supervisor-daemon",
    help="Manage the Supervisor Daemon (Claude orchestration)",
    no_args_is_help=False,
    invoke_without_command=True,
)
app.add_typer(supervisor_daemon_app, name="supervisor-daemon")

# Hooks subcommand group
hooks_app = typer.Typer(
    name="hooks",
    help="Manage Claude Code hook integration.",
    no_args_is_help=True,
)
app.add_typer(hooks_app, name="hooks")

# Skills subcommand group
skills_app = typer.Typer(
    name="skills",
    help="Skill library and profiles (#499), and overcode's own skill files.",
    no_args_is_help=True,
)
app.add_typer(skills_app, name="skills")

# Wrappers subcommand group
wrappers_app = typer.Typer(
    name="wrappers",
    help="Manage agent launch wrapper scripts.",
    no_args_is_help=True,
)
app.add_typer(wrappers_app, name="wrappers")

# Perms subcommand group
perms_app = typer.Typer(
    name="perms",
    help="Manage Claude Code tool permissions for overcode commands.",
    no_args_is_help=True,
)
app.add_typer(perms_app, name="perms")

# Budget subcommand group (#244)
budget_app = typer.Typer(
    name="budget",
    help="Manage agent cost budgets.",
    no_args_is_help=True,
)
app.add_typer(budget_app, name="budget")

# Billing codes and the spend ledger: the report, rename, merge, codes
billing_app = typer.Typer(
    name="billing",
    help="Spend per billing code, and the codes themselves.",
    no_args_is_help=False,
    invoke_without_command=True,
)
app.add_typer(billing_app, name="billing")

# Spend outside agents' conversations: evals and sims (experiment billing)
spend_app = typer.Typer(
    name="spend",
    help="Record spend an agent's evals and sims made outside its conversation.",
    no_args_is_help=True,
)
app.add_typer(spend_app, name="spend")

# The local spend gateway (experiment billing)
gateway_app = typer.Typer(
    name="gateway",
    help="Run the local spend gateway: an OpenAI-compatible proxy that meters evals by token.",
    no_args_is_help=True,
)
app.add_typer(gateway_app, name="gateway")

# Sister subcommand group
sister_app = typer.Typer(
    name="sister",
    help="Manage sister instances for cross-machine monitoring.",
    no_args_is_help=False,
    invoke_without_command=True,
)
app.add_typer(sister_app, name="sister")

# Jobs subcommand group
jobs_app = typer.Typer(
    name="jobs",
    help="Manage overcode jobs.",
    no_args_is_help=True,
)
app.add_typer(jobs_app, name="jobs")

# Config subcommand group
config_app = typer.Typer(
    name="config",
    help="Manage configuration",
    no_args_is_help=False,
    invoke_without_command=True,
)
app.add_typer(config_app, name="config")

models_app = typer.Typer(
    help="Model metadata: the catalog behind the CTX% and $ columns",
    no_args_is_help=True,
)
app.add_typer(models_app, name="models")

activity_app = typer.Typer(
    help="Your own usage of overcode: keys, actions, dialogs, CLI calls (#483)",
    no_args_is_help=True,
)
app.add_typer(activity_app, name="activity")

view_app = typer.Typer(
    help="Change what the running TUI shows: columns, sort, detail, filter, focus (#484)",
    no_args_is_help=True,
)
app.add_typer(view_app, name="view")

# Console for rich output
console = Console()
# Notices that must not mix into output a script may parse
err_console = Console(stderr=True)


def find_agent(manager, name: str):
    """Look up the agent ``name`` addresses, following renames (#478).

    ``manager`` is a SessionManager. When ``name`` is an agent's old name,
    the agent is returned and a one-line notice goes to stderr, so a person
    or script still using the old name learns the new one.
    """
    from ..session_manager import rename_notice

    session = manager.resolve_session_name(name)
    notice = rename_notice(name, session)
    if notice:
        err_console.print(f"[yellow]{notice}[/yellow]")
    return session

# Global session option (hidden advanced usage)
SessionOption = Annotated[
    str,
    typer.Option(
        "--session",
        hidden=True,
        help="Tmux session name for agents",
    ),
]


def _parse_duration(s: str) -> float:
    """Parse a duration string like '5m', '1h', '30s', '90' into seconds."""
    s = s.strip().lower()
    if s.endswith('s'):
        return float(s[:-1])
    elif s.endswith('m'):
        return float(s[:-1]) * 60
    elif s.endswith('h'):
        return float(s[:-1]) * 3600
    else:
        return float(s)


@app.callback(invoke_without_command=True)
def main_callback(ctx: typer.Context):
    """Open the monitor (the `overcode tmux` split) when no command is given."""
    if ctx.invoked_subcommand is not None:
        _record_cli_use()
    if ctx.invoked_subcommand is None:
        from .split import open_split

        open_split("agents")


def _record_cli_use() -> None:
    """Log this command to the usage log (#483). Never lets a failure through."""
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "hook-handler":
        return  # every tool call of every agent: not even an import
    try:
        from ..activity_log import record_cli_invocation
        groups = {g.name for g in app.registered_groups if g.name}
        commands = groups | {c.name or c.callback.__name__.replace("_", "-")
                             for c in app.registered_commands if c.callback}
        hidden = {c.name for c in app.registered_commands if c.hidden and c.name}
        record_cli_invocation(sys.argv[1:], groups, commands, hidden)
    except Exception:
        pass
