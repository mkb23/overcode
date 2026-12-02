# Experiment billing: the local spend gateway

Agents spend money outside their own conversations: evals that call an LLM
API thousands of times, rented GPUs, storage. overcode counts that as
**external spend**. It is billed to the agent and its billing code, charged
against its budget (and every budget above it in the tree), and shown in
the **EXT** column.

There are two ways spend gets in:

- **The spend gateway** (`overcode gateway serve`): a local OpenAI-compatible
  proxy in front of your real `OPENAI_API_KEY`. Every agent gets its own
  gateway token as its API key, so every eval it runs is metered per agent,
  per subagent and per call. An agent out of budget gets HTTP 429.
- **`overcode spend record`**: anything else, such as a rented box billed by
  the hour, a storage bill or an invoice. It is idempotent, so a cron job can
  call it once per period without double counting.

Design and contract: [design/experiment-billing.md](design/experiment-billing.md).

## Switch it on (one machine)

1. Pick an admin key. The gateway and overcode's daemon share it. Put it in
   your shell profile so both see it:

   ```bash
   export OVERCODE_GATEWAY_KEY=$(openssl rand -hex 24)   # once; then keep it fixed
   ```

2. Add this to `~/.overcode/config.yaml`:

   ```yaml
   billing:
     gateway:
       url: http://127.0.0.1:8787              # the gateway's admin API
       admin_key_env: OVERCODE_GATEWAY_KEY
       env:                                     # set in every agent and job
         OPENAI_BASE_URL: http://127.0.0.1:8787/v1
         OPENAI_API_KEY: "{token}"
       sync_seconds: 30
       # skip_backends: [codex, opencode, opencode2, hermes, grok]   # the default
   ```

3. Start the gateway in a tmux window of its own, or as a job (it runs in
   the foreground):

   ```bash
   overcode gateway serve --port 8787          # reads OPENAI_API_KEY and OVERCODE_GATEWAY_KEY
   # or
   overcode bash "overcode gateway serve --port 8787" -n spend-gateway
   ```

   It binds 127.0.0.1. Its usage log and the last allowance push live in
   `~/.overcode/gateway/` and survive restarts.

4. Restart the daemon so it picks up the key. The daemon runs under the
   tmux server, so give the server the key too:
   `tmux set-environment -g OVERCODE_GATEWAY_KEY "$OVERCODE_GATEWAY_KEY"`,
   then `overcode monitor-daemon stop` (the TUI starts it again). Agents
   launched from now on carry the gateway variables. Agents that are
   already running keep their old environment.

5. Check it:

   ```bash
   curl -s http://127.0.0.1:8787/health          # {"ok": true, "agents": N, "events": M}
   overcode spend sync                          # pushes limits, pulls usage now
   overcode spend env <agent>                   # the exports for that agent
   ```

   Then press `$` in the TUI until the cost columns show: an agent with
   external spend shows `+$x` under **EXT**.

To switch it off, remove `billing.gateway` and stop the gateway. Agents that
were launched with the env fail their eval calls (connection refused) until
you relaunch them.

## What agents do (the bundled skill teaches this)

- An agent's token is in its env: `$OVERCODE_GATEWAY_TOKEN`, and also as
  `OPENAI_API_KEY` with `OPENAI_BASE_URL` pointing at the gateway on Claude
  Code. A `python eval.py` that uses any OpenAI SDK is metered with no change.
- **Subagents.** For each subagent it gives eval work to, the agent runs
  `overcode spend token --sub <label>` and puts the token in the subagent's
  prompt. That spend shows on the subagent's own row (EXT) and is charged to
  the agent's budget. A subagent that forgets the token is billed to the
  agent as *direct* spend. The EXT hover splits subagents from direct
  spend, and names the probable subagent when one was running alone at the
  time.
- **Processes that don't inherit the env** (cron, nohup, ssh, containers,
  CI) need the token handed over: `eval "$(overcode spend env <agent>)"`.
  Without a token the gateway refuses the call (401), so a forgotten
  handover fails loudly instead of going unbilled.
- **429 `overcode_budget_exceeded`** means the agent, or a budget above it,
  is spent.

### Backends that read OPENAI_* themselves

codex, opencode, opencode2, hermes and grok read `OPENAI_API_KEY` /
`OPENAI_BASE_URL` for their own conversations. With the gateway env, their
own traffic would be metered on the agent's token *and* billed from their
transcripts. So by default (`skip_backends`) they get only
`OVERCODE_GATEWAY_TOKEN`; their evals use `overcode spend env` or the token
by hand. Claude Code (it reads `ANTHROPIC_*`) and the shell backend get the
full env.

### Shell rc files

An interactive shell runs your `.zshrc`. If that exports `OPENAI_API_KEY`
(yours does), it puts your real key back in place of the token in that
shell: a shell-backend row, or a tmux pane you open. Claude Code's own
shell does not do this, because its snapshot carries only `PATH`. The
gateway then refuses the real key with 401, so nothing is spent unbilled,
but the eval fails. Use `$OVERCODE_GATEWAY_TOKEN` there, or only export
`OPENAI_API_KEY` in your rc when it is not already set:

```bash
: "${OPENAI_API_KEY:=sk-...}"; export OPENAI_API_KEY
```

## Rentals and other spend: `overcode spend record`

```bash
# once an hour while the box is rented (cron), then stop when you release it
overcode spend record --resource gpu-a100-1 --rate 2.40/h \
    --period "$(date -u +%Y-%m-%dT%H:00Z)/1h" --category compute

overcode spend record --usd 3.20 --category storage --note "s3, November"
overcode spend record --model gpt-4o-mini --in 120000 --out 8000      # tokens priced by overcode
```

- **Amount:** `--usd`, `--rate X/h|min|day --period <start>/<duration|end>`,
  or tokens with `--model`.
- **Category:** `llm`, `compute`, `storage`, `other`, or a word of your own.
  The default is `llm` for tokens and `other` for a bare cost. Add
  `--resource` and `--note` to say what it was.
- **Idempotent:** on `--id`, or on (`--resource`, `--period`). Recording the
  same key again does nothing and says `already recorded`. Keys are kept as
  long as the ledger.
- **Who pays:** the agent whose token is given (`--token`, else
  `$OVERCODE_GATEWAY_TOKEN`; a sub-token bills its subagent), or `--agent`
  / `--code`. An archived agent's spend lands on the code it ended on.
- **Budget:** the record always lands. When the agent's tree is then at or
  over its budget the command **exits 3**: a cron job should then release
  what it rented.

## Seeing it

- **TUI:** `$` cycles to the cost presets. EXT shows `+$x` beside `$`, and on
  subagent rows. Hover splits it by category, by subagents vs direct, and
  shows what is left of the budget. In the `C` dialog, **Expand external
  spend** replaces EXT with a column per category (the six largest, then
  `+N`), set per detail level.
- **CLI:** `overcode list --ext` or `--ext-split`, `overcode billing` (own vs
  external, split by category, per code), `overcode billing show <code>`,
  `overcode budget show <agent>`.

## Try it end to end

`scripts/demo_experiment_billing.py` runs the whole flow in a temp state
dir, on a private tmux socket and a private gateway port, against the real
OpenAI API with your `OPENAI_API_KEY`. It costs a few thousandths of a
cent. It prints PASS/FAIL per step and leaves your `~/.overcode` alone:

```bash
python scripts/demo_experiment_billing.py          # --keep keeps the temp dir
```
