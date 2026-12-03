# overcode 0.6.5

- **External spend, metered per agent.** `overcode gateway setup` starts a
  local OpenAI-compatible spend gateway that the daemon keeps running. Every
  agent gets its own token, so the evals and sims it runs are metered per
  agent and per subagent. Spend over the agent's budget, or any budget above
  it in the tree, is refused (HTTP 429). The gateway can forward to your own
  key or to a corporate AI gateway (`--upstream-url … --auth none`, a CA
  bundle and proxies supported). Secrets live in `~/.overcode/secrets/` or a
  mounted file: no shell-profile setup, and it works in devcontainers.
  OpenAI format for now; Anthropic and Bedrock formats come next. See
  `docs/experiment-billing.md`.
- **`overcode spend record` and `spend run`.** Record any other spend, e.g.
  a rented GPU billed per period from a cron job. It's idempotent per
  resource and period, and exits non-zero once the tree is over budget.
  `spend run -- <cmd>` runs a command metered as an agent.
- **An EXT column** shows each agent's and subagent's external spend, with a
  hover split by category. "Expand external spend" in `C` gives a column
  per category. `overcode billing` splits own vs external spend by category.
- **Fixes.**
  - Shell agents, and `!` new shell, launch again: broken in 0.6.4.
  - A terminal row no longer takes over (and bills) Claude background
    sessions running in its repo.
  - A done child that gets more work goes back to running, and `overcode
    report` waits while the agent's children or jobs still run (#556).
- **Docs reorganised.** Historical design docs are under
  `docs/design/archive/`, release notes are under `docs/releases/`, and
  `docs/README.md` indexes the rest.

**Upgrading:** nothing to convert. The spend gateway is off until you run
`overcode gateway setup`. If you followed the 0.6.4-era manual gateway
steps, the `billing.gateway` block still works; `gateway setup` replaces it
with the one-line `gateway: local`.
