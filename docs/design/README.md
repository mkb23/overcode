# Overcode Design Documents

Design documents for contributors. These are **not user documentation**:
for how to use overcode, see the [docs index](../README.md). When a design
doc and the code or user docs disagree, the code and user docs win; most
docs here carry an "as built" or status note saying how far they were
followed.

## Current designs (the code implements these)

| Doc | Status | What it covers |
|-----|--------|----------------|
| [engine-0.6.md](engine-0.6.md) | Accepted for 0.6.0, built | The engine: the daemon computes every agent's view once and the TUI renders it. Read this before touching the TUI or daemon |
| [agent-agnostic-backends-opencode.md](agent-agnostic-backends-opencode.md) | Implemented (0.5.0) | The `AgentBackend` seam and the opencode backend. Appendix A records opencode's verified behaviour |
| [agent-backends-codex-grok.md](agent-backends-codex-grok.md) | Implemented (0.5.1) | The Codex and Grok backends on that seam, with verified CLI behaviour |
| [agent-backend-hermes.md](agent-backend-hermes.md) | Implemented (#475) | The Hermes backend and the seam changes it needed |
| [auto-naming.md](auto-naming.md) | Mostly built (#542) | Giving agents good names without restarting them; owner decisions at the end |
| [billing-code-ids.md](billing-code-ids.md) | Built | Billing codes as ids with renamable names |
| [experiment-billing.md](experiment-billing.md) | Built | The spend gateway contract, sub-tokens and the budget tree (user guide: [../experiment-billing.md](../experiment-billing.md)) |
| [background-shell-classification.md](background-shell-classification.md) | Implemented (#515) | Telling services, batch work and watchers apart among an agent's background shells |
| [e2e-devcontainer-testing.md](e2e-devcontainer-testing.md) | Built | The containerized end-to-end test tiers (`scripts/e2e.sh`, `make e2e`) |
| [483-484/](483-484/00_overview.md) | Built | The usage log, the learning journey (#483) and the overagent window (#484), in five parts |

## Proposals (partly built or open)

| Doc | Status | What it covers |
|-----|--------|----------------|
| [agent-observability-0.6.1.md](agent-observability-0.6.1.md) | Proposal, partly built | Subagents, workflows, teammates and background sessions as rows; spend dedup. Raw captures in [spike-agent-types/](spike-agent-types/) |
| [cost-model-0.6.1.md](cost-model-0.6.1.md) | Proposal, partly built | What each dollar figure means on Bedrock, the API and subscriptions, and reconciling against the real bill |
| [model-alias-resolution.md](model-alias-resolution.md) | Proposal, not implemented | Mapping unrecognised model ids (gateway aliases, internal names) onto the bundled catalog |

## Archive (historical records)

[archive/](archive/) holds design records and audits that are no longer the
plan. Each starts with a "Historical" line saying what superseded it.

| Doc | What it was |
|-----|-------------|
| [code-quality-audit-2026-03.md](archive/code-quality-audit-2026-03.md) | Code-quality audit, March to August 2026 (was `AUDIT.md`) |
| [quality-review-2026-10.md](archive/quality-review-2026-10.md) | Code-quality review of release/0.6.0, with metrics |
| [ux-performance-analysis-2026-03-09.md](archive/ux-performance-analysis-2026-03-09.md) | Early performance analysis |
| [scaling-audit-2026-09-22/](archive/scaling-audit-2026-09-22/scaling-audit-2026-09-22.md) | Scaling audit of 0.5.4 (markdown, HTML edition and raw sites JSON) |
| [opencode-stats-reader-performance.md](archive/opencode-stats-reader-performance.md) | opencode stats reader profiling and fix (#476, 0.5.4) |
| [opencode-parity.md](archive/opencode-parity.md) | opencode parity audit for 0.6.0 |
| [budget-columns-review.md](archive/budget-columns-review.md) | Review of the budget columns (2026-11) |
| [acp-agent-integration-analysis.md](archive/acp-agent-integration-analysis.md) | Agent Client Protocol investigation (not built) |
| [tui-refactoring-plan.md](archive/tui-refactoring-plan.md) | Executed plan to split the TUI into widgets |
| [bakeoffs/](archive/bakeoffs/README.md) | Competitive comparisons with other agent orchestrators |

## Adding a design doc

- Start with a status line (proposal, accepted, built) and a date.
- Say why, what was decided and what was rejected; keep evidence (file:line,
  captured output) next to claims.
- When it is built, add an "as built" section for where reality differed.
- When it stops being the plan, move it to `archive/` with a "Historical"
  line naming what superseded it, and update this index.
- Use placeholders in captures and examples (`/home/user`, `user@host`,
  `example.com`); `tests/unit/test_privacy_check.py` fails on real home
  paths and secret-shaped strings.
