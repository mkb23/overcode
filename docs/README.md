# Overcode Documentation

Overcode is a TUI supervisor for running many coding agents (Claude Code,
opencode, Codex, Grok, Hermes) in tmux. These docs ship with the package:
`overcode docs path` prints where they are on your machine.

## Using overcode

| Guide | What it is for |
|-------|----------------|
| [Getting Started](getting-started.md) | Installation, prerequisites, and launching your first agent |
| [TUI Guide](tui-guide.md) | Keyboard shortcuts, columns, display modes and navigation |
| [CLI Reference](cli-reference.md) | Every command and option |
| [Configuration](configuration.md) | Config file, environment variables, presets, billing codes, pricing |
| [Advanced Features](advanced-features.md) | Sleep mode, heartbeats, budgets, the API server, the AI summarizer, sister machines and more |
| [Child Agents](children.md) | Parent/child trees, reports, oversight presets, budgets, and when to use a child instead of a subagent |
| [Agent Backends](backends.md) | Running opencode, Codex, Grok and Hermes agents; support matrix and flag mapping |
| [Wrappers](wrappers.md) | Running agents inside a devcontainer or another wrapper script |
| [Skill Profiles](skill-profiles.md) | Named sets of skills switched on per agent, instead of always on |
| [Experiment Billing](experiment-billing.md) | The local spend gateway: evals metered per agent and subagent, rentals with `spend record`, the EXT column |

## Release notes

One file per release in [releases/](releases/), for example
[0.6.1](releases/release-notes-0.6.1.md) (the first published 0.6 release,
with its upgrade notes) and [0.6.4](releases/release-notes-0.6.4.md).

## Contributing

| Doc | What it is for |
|-----|----------------|
| [Agent guidelines](../.claude/agents.md) | Rules for AI agents (and people) working on the code: test isolation, the TUI's one layout, single sources |
| [Architecture](architecture.md) | Subsystems, data flow and file sizes (diagrams: `architecture-*.mmd`/`.png`; `build_pdf.py` builds `architecture.pdf`/`.html`) |
| [Claude Session Files](claude-session-files.md) | How overcode reads Claude Code's local session data for tokens, cost and interactions |
| [Testing and releasing](releasing.md) | Test tiers, the recorded e2e reports, and the release gate |
| [Design docs](design/README.md) | Current designs the code implements, open proposals, and the archive of historical design records |

## Quick links

- **New to overcode?** Start with [Getting Started](getting-started.md).
- **Looking for a keyboard shortcut?** See the [TUI Guide](tui-guide.md).
- **Need a command?** Check the [CLI Reference](cli-reference.md).
- **Want to customise?** Read [Configuration](configuration.md).
