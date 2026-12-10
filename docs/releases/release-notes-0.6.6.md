# overcode 0.6.6 (unreleased)

- **Sidebar layout.** `overcode tmux --layout sidebar` puts a slim dashboard
  on the left (status and name only, 32 columns by default) and the agent's
  terminal on the right. Saved as `tmux.layout`; `=`/`-` resize it and the
  width holds through terminal resizes (#564).
- **Bedrock and Vertex model ids** show their model name and CTX% instead of
  "Anthrop" and a dash (`us.anthropic.claude-opus-5-5-v1:0`,
  `anthropic.claude-fable-5-2`, ARNs, `@date`). An application inference
  profile shows "Profile" (#562).
- **Fixes.**
  - The tmux server could run out of memory, killing every agent, when the
    split window ended up in the agents session (a hand-built side-by-side
    layout) and PageDown was pressed in the agent pane (#565).
  - A flaky layout test in the nightly suite (#563).

**Upgrading:** nothing to convert.
