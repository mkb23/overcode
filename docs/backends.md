# Agent Backends

Overcode was built around Claude Code, but the pieces that know *which* CLI
is running now live behind one seam — an `AgentBackend` adapter that owns
that CLI's argv grammar, key gestures, pane chrome, and telemetry. Five
backends ship today:

| Backend name | CLI | Binary override |
|---|---|---|
| `claude-code` (default) | [Claude Code](https://claude.ai/claude-code) | `CLAUDE_COMMAND` |
| `opencode` | [opencode](https://opencode.ai) | `OPENCODE_COMMAND` |
| `opencode2` | opencode 2.0 preview (`v0.0.0-dev-…`) | `OPENCODE2_COMMAND` |
| `codex` | [Codex CLI](https://github.com/openai/codex) | `CODEX_COMMAND` |
| `grok` | [Grok Build](https://x.ai) | `GROK_COMMAND` |
| `hermes` | [Hermes Agent](https://github.com/NousResearch/hermes-agent) | `HERMES_COMMAND` |

Everything below opencode's row is honest about maturity. opencode support
now covers the dashboard, hook-grade live status, previews, AI summaries,
send-instruction, restart, kill, resume, fork, and token/cost/context
columns. What it does not cover is the Claude-only subsystems — skills, the
sandbox badge, the subscription-usage widget, and agent teams — which stay
capability-gated and render as dashes or hidden controls.

**codex: launch, hook-grade live status (including `waiting_approval`),
resume, fork, devcontainer support, and token/context columns.** Every
launch injects `overcode hook-handler` via per-launch `-c
'hooks.<Event>=[...]'` config overrides plus
`--dangerously-bypass-hook-trust` — no files written, nothing to install.
Cost is honest **about both its ceiling and, now, a real list-price
estimate**: codex is subscription/API billed with no local per-turn charge
recorded (matching Claude's own transcript, which also carries none), but
`pricing.py`'s `MODEL_PRICING` table now has a `gpt-5.6-sol` entry (codex's
account-default model — see the pricing section below for sourcing and
caveats), so the cost column prices real codex token counts at that model's
actual published rate rather than falling back to your configured *default*
model's rate the way it did before that entry existed. It is still an
estimate, not a billed figure — codex has no local per-turn charge to
compare against, unlike grok.

**grok: launch, hook-grade live status (including `waiting_approval`),
resume, fork, session-id prescription, a permission allowlist,
devcontainer support (install only — see the containers section for the
auth caveat), and token/cost/context columns.** A global,
inert-outside-overcode hooks file (`~/.grok/hooks/overcode.json`) delivers
hook-grade status, and `GrokStatsReader` reads a genuinely billing-accurate
token/cost/context split from `updates.jsonl` — unlike codex's cost column,
grok's is not an estimate; `pricing.py` now also carries `grok-4.6`/
`grok-4.5` entries as the *fallback* path for when that local figure is
unavailable (see the pricing section below). grok also requires a SuperGrok
  or X Premium+ subscription, which `overcode doctor` checks for (below)
  rather than assuming.

**opencode2: launch, hook-grade live status (including `waiting_approval`),
resume, and token/cost/context columns.** opencode2 is the rolling 2.0
*preview* CLI (`v0.0.0-dev-<build>`, no stable tags), verified live against
`v0.0.0-dev-19272` and `v0.0.0-dev-19742`. The bare v2 TUI has no `--model`/`--agent`/`--fork`
flags (model, effort and agent go in through `OPENCODE_CONFIG_CONTENT`), no environment override beats a project permission deny (bypass is
`--auto`-only), and every launch passes `--standalone` so each agent gets a
private server — see the opencode2 section below for the full verified-quirk
list.

**hermes: launch, hook-grade live status (including `waiting_approval`),
resume, restart, kill, devcontainer support (install only), and
token/context columns; cost is a list-price estimate.** Telemetry rides on
a small Python plugin overcode installs into `$HERMES_HOME/plugins/overcode/`
and enables once through Hermes's own `hermes plugins enable` — the opencode
shape, not the grok one: the plugin translates Hermes's hook vocabulary into
Claude's inside the Hermes process, so `overcode hook-handler` needed no
third dialect. `HermesStatsReader` reads cumulative tokens and the live
context size from Hermes's SQLite store. No fork (Hermes only branches via
its in-session `/branch` command), no session-id prescription, no
`--allowed-tools`. Hermes's own cost figure is honoured when it has one;
for providers Hermes has no price list for (`openai-api` at verification)
the cost column prices real token counts through overcode's own model
tables, the same posture as codex.

## Feature support at a glance

The user-facing view: which overcode features work on which backend, with
the TUI key where one exists. Unsupported actions are grayed out or answer
with a clean "backend X does not support …" — never a crash.

| Feature | TUI key | claude-code | opencode | opencode2 | codex | grok | hermes | Notes |
|---|---|---|---|---|---|---|---|---|
| Launch / new-agent modal | `n` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | Backend toggle in the modal; `-B opencode` / `-B opencode2` / `-B codex` / `-B grok` / `-B hermes` from the CLI |
| Kill | `x` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | |
| Restart (same conversation) | `R` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | opencode and opencode2 resume via `--session <id>`; codex via `codex resume <id>`; grok and hermes via `--resume <id>` |
| Revive a terminated agent | — | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | |
| Fork (branch conversation) | `F` | ✅ | ✅ | ❌ | ✅ | ✅ | ❌ | opencode: `--session <id> --fork` creates a `(fork #1)` session; codex: `codex fork <id>` (subcommand, verified live); grok: `--resume <id> --fork-session --session-id <new-uuid>` — grok prescribes the fork's id too, verified live; opencode2: no `--fork` on the bare v2 TUI; hermes: no launch flag exists, only the in-session `/branch` command — grayed out |
| Send instruction | `i` / `:` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | |
| Approve / reject gestures | `Enter` / `Escape` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | Key gestures are backend-resolved; grok uses digit keys (`2`/`3`), no Enter; opencode2's Enter confirms the preselected *Allow once*; hermes uses digit + Enter (`1`/`4`) |
| Live hook-grade status | — | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | codex: `-c 'hooks.<Event>=[...]'` + `--dangerously-bypass-hook-trust` injection, incl. `waiting_approval`; grok: global `~/.grok/hooks/overcode.json`, camelCase dialect, incl. `waiting_approval`; opencode2: bundled subdirectory TUI plugin (below); hermes: global `$HERMES_HOME/plugins/overcode/` Python plugin, incl. `waiting_approval` |
| Rename notice and enhanced context reach the model | — | ✅ | ✅ | ✅ | ✅ | ❌ | ✅ | What Claude's UserPromptSubmit hook prints. opencode: a hidden synthetic part in `chat.message`; opencode2: appended to the prompt text, so the TUI shows it; codex: the hook's stdout, as a developer message; hermes: `pre_llm_call` context; grok discards an allowing UserPromptSubmit hook's output (see the grok telemetry section) |
| Detection-mode toggle | `/` Status detection | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | Per-session dispatch picks hooks mode automatically when state files are fresh |
| Token / cost / context columns | — | ✅ | ✅ | ✅ | ⚠️ tokens/context ✅, cost ⚠️ estimate | ✅ | ⚠️ tokens/context ✅, cost ⚠️ estimate unless Hermes priced it | opencode2: SQLite `session_v2`/`session_message` reader. codex: rollout-JSONL reader; cost has no local figure, but `pricing.py` now carries a `gpt-5.6-sol` entry (codex's account-default model), so it shows that model's real published rate applied to codex's real token counts — a list-price estimate, not a billed figure. grok: `GrokStatsReader` reads a full local token/cost split from `updates.jsonl` (summed per-turn `turn_completed.usage`, `costUsdTicks` converted from nano-dollars) — genuinely billing-accurate, not an estimate. hermes: `HermesStatsReader` reads cumulative tokens + the live prompt size from `state.db`; Hermes's own `estimated_cost_usd` is used when its `cost_status` isn't `unknown`, else overcode prices the real tokens itself |
| AI summaries | `/` AI summarizer | ✅ | ✅ | ✅ | ✅ | ✅ | |
| Live terminal (split's bottom pane) | — | ✅ | ✅ | ✅ | ✅ | ✅ | |
| Sleep mode / heartbeat | `z` / `H` | ✅ | ✅ | ✅ | ✅ | ✅ | |
| Remote agents via sisters | `N` | ✅ | ✅ | ✅ | ✅ | ✅ | Capabilities travel with the agent, so remote gating matches local |
| Devcontainer wrapper | — | ✅ | ✅ | ❓ untested | ✅ | ⚠️ installs, auth unverified | ⚠️ installs, unverified | codex installs via npm like Claude; grok and hermes have no npm package (curl installers) and neither container story has had a live docker run (see below); opencode2 in a container is untested |
| Permission modes | — | ✅ full | ⚠️ bypass full, permissive approximate | ⚠️ bypass `--auto`-only | ✅ full | ✅ full | ⚠️ bypass full, permissive = normal | opencode: bypass genuinely overrides deny rules via `OPENCODE_PERMISSION`, permissive (`--auto` alone) still lets deny rules win (see below); opencode2: `--auto` is the whole bypass — no env override beats a project deny on the preview build, so deny rules always win (see below); codex: distinct flags for bypass/permissive/normal (see below); grok: same, plus flag-vs-config precedence confirmed live (see below); hermes: `--yolo` for bypass, no per-launch flag below that — its `approvals.mode` config (`smart` by default) is the knob (see below) |
| `--allowed-tools` allowlist | — | ✅ | ❌ | ❌ | ❌ | ✅ | ❌ | No opencode, opencode2, codex or hermes flag exists, silently ignored; grok: repeated `--allow <rule>` per tool, confirmed to actually suppress the dialog live |
| Skills | — | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ | grok and hermes both have skills systems, unintegrated |
| Sandbox badge | — | ✅ | ❌ | ❌ | ❌ | ❌ | Claude-only loopback probe |
| Subscription-usage widget | — | ✅ | ❌ | ❌ | ❌ | ❌ | Anthropic-only usage API |
| Agent teams | — | ✅ | ❌ | ❌ | ❌ | ❌ | Claude Code experimental feature |

---

## Launching an opencode agent

```bash
overcode launch -n my-agent --backend opencode -d ~/code/myproject
overcode launch -n my-agent -B opencode --model openai/gpt-4o-mini
```

`-B` is the short form (`-b` was already `--budget`).

In the TUI, press `n` for the new-agent modal — there is a **Backend**
toggle alongside Provider. From the CLI, `overcode show <name>` prints the
backend, and a **BKD** column appears in the dashboard **only** when the
fleet actually spans more than one backend, so a Claude-only user sees no
change.

To make opencode the default for new agents:

```yaml
# ~/.overcode/config.yaml
new_agent_defaults:
  backend: opencode
```

Children inherit their parent's backend unless you pass `--backend` or
`--no-inherit`.

### Models

opencode expects the fully-qualified `provider/model` form and overcode
passes `--model` through verbatim:

```bash
overcode launch -n oc -B opencode --model openai/gpt-4o-mini
overcode launch -n oc -B opencode --model anthropic/claude-sonnet-4-5
```

A bare model name (`sonnet`) will not resolve — that is Claude Code's
grammar, not opencode's.

---

## Launching an opencode2 agent

```bash
overcode launch -n my-agent --backend opencode2 -d ~/code/myproject
```

Same `-B` short form, same new-agent-modal toggle, same `overcode show`
backend line as the other backends. Resume works exactly like v1's
(`--session <id>`). Everything below was verified live against
`opencode2 v0.0.0-dev-19272` (Sep 15–17 2026) and re-checked against
`v0.0.0-dev-19742` (Sep 17 2026: same flags, same pane chrome, same
plugin API, same permission dialog) — a rolling dev preview with no
stable tags, so expect drift between builds and read the doctor findings
(below) rather than trusting a "tested range".

### Installing the preview

The preview installs *alongside* v1 — the binary is `opencode2`, v1's
`opencode` is untouched. Two verified routes:

```bash
# Official installer: ~/.opencode/bin/opencode2 (add it to PATH yourself)
curl -fsSL https://opencode.ai/v2/install | bash
# npm: the `dev` dist-tag is the newest preview build, `beta` the calmer one
npm install -g @opencode-ai/cli@dev
```

Two things to know about what each route leaves behind:

- The curl installer's `opencode2` is a two-line `sh` wrapper that execs
  `~/.opencode/bin/opencode`, so the *live process* under an overcode pane
  is named `opencode`, and `opencode2 --version` prints
  `opencode v0.0.0-dev-…`. The npm launcher runs as `opencode2` and prints
  `opencode2 v0.0.0-dev-…`. The backend matches both process names and
  strips either prefix from the version, so `overcode doctor` is right
  either way. (The npm route needs its postinstall to have run — the same
  "postinstall script was not run" stub v1 can leave behind.)
- Both versions share `~/.local/share/opencode/opencode.db`. The first
  opencode2 run migrates it in place (adds `session_v2`, `session_message`
  and friends); v1 kept working against the migrated file in testing, but
  it is one database, so back it up if you care about v1's history.

### opencode2 limitations (verified against v0.0.0-dev-19272 and dev-19742)

- **Every launch passes `--standalone`** — a private server per agent.
  This is required, not a default: the v2 SSE event bus is
  directory-scoped, so two overcode agents launched in the *same*
  directory each receive *both* sessions' events (cross-talk verified
  live), and the telemetry reducer adopts the first session id it sees —
  agent B would mirror agent A's turns. A private server restores the
  process scoping the v1 plugin has by construction.
- **Model, effort and agent go in through `OPENCODE_CONFIG_CONTENT`** (#529).
  The bare v2 TUI rejects `--model` and `--agent` (`--fork` too — see
  below), and `OPENCODE_MODEL` is inert. overcode instead passes
  `{"model": "provider/model#effort", "default_agent": "<persona>"}` as
  `OPENCODE_CONFIG_CONTENT`, a config source v2 reads after the global and
  project files, so it wins over both (verified on dev-19272, Oct 2026, with
  an isolated HOME: the TUI footer showed the overlay's agent, model and
  variant). A new session starts on them. A *resumed* session keeps the
  model and variant it was created on (only the agent follows), so
  `overcode restart --model/--effort` on an opencode2 agent warns, records
  nothing, and leaves the switch to `restart --fresh` or `/model` in the TUI.
  `--effort` needs `--model`, as on v1.
- **No fork.** `--fork` exists only on v2's `mini`/`run` subcommands, not
  the bare TUI, so the `F` key is capability-gated off for opencode2
  agents.
- **Bypass is `--auto`-only.** No environment override beats a project
  deny on this build — both the v1-grammar and the v2-grammar
  `OPENCODE_PERMISSION` blobs failed live against a project shell-deny —
  so project deny rules always win and v2's bypass is closer to Claude's
  `dontAsk` than to `--dangerously-skip-permissions`. `--allowed-tools`
  is silently ignored like v1's. What `--auto` *does* do, verified live:
  a project `ask` rule is auto-approved (the hook log shows the
  `PermissionRequest` immediately followed by the auto-reply's
  `PreToolUse`, ~10 ms apart, so the dashboard never settles on
  `waiting_approval`) and the footer reads `Build auto`. Note v2's config
  grammar: the key is `permissions` (plural) holding `{action, resource,
  effect}` rules — a v1-style `permission` key is silently skipped
  ("configuration normalization diagnostic" in opencode's log) and the
  dialog never appears.
- **Telemetry rides a plugin *subdirectory*:
  `.opencode/plugins/overcode-telemetry-v2/`** (`index.js`, `tui.js`,
  `overcode-telemetry-core.mjs`). v2 plugins must be subdirectories with a
  server `index.js` entrypoint, and the TUI entrypoint `tui.js` is
  `{id, setup(api)}` — not v1's named-export factory, and not `api.event`:
  the bus is `api.client.event.subscribe({directory})` SSE. It writes the
  same `agents/<session id>/hook_state.json` / `hook_events.jsonl` files as
  v1's plugin, so `HookStatusDetector` is unchanged. Opt out with
  `backend_telemetry.opencode2: off` (see the telemetry section below).
  Like v1, opencode2 auto-loads every file in the project's
  `.opencode/plugins/` at launch (the CLI's own trust model); overcode's
  telemetry plugin is marker-tagged and never touches user-owned files.
- **Stats come from the v2-only SQLite tables** `session_v2` /
  `session_message` in the same `~/.local/share/opencode/opencode.db`
  file as v1 (v2 never writes the v1 `session` table). `session_v2`'s
  `model`/`agent` columns were NULL on the Sep 15 capture but populated
  (`{"id":"gpt-4o-mini","providerID":"openai"}` / `build`) on Sep 17 runs
  of the same build — the reader takes the row's values when present and
  falls back to the newest assistant message's `data` JSON otherwise.
  After `/new` the plugin records the new `ses_…` id alongside the old
  one: tokens and cost sum across every session the agent has owned,
  while model, agent and the live context size come from the active one
  (verified live).
- **Exit and clear need a trailing bare Enter.** Graceful exit is Escape,
  Escape, `/exit`, Enter — *plus* a trailing bare Enter, because v2's
  command autocomplete consumes the first Enter to accept the highlighted
  row (`/new` for clear-conversation has the same quirk). Approve is a
  bare Enter on the dialog's preselected *Allow once*; reject is a single
  Escape, which dismisses the permission dialog and declines the tool
  call. The v2 dialog says "Always allow" where v1 said "Allow always",
  and the busy markers (`esc interrupt` / `esc again to interrupt`) match
  v1 — the polling pattern set is grounded in the 8-state corpus at
  `tests/fixtures_opencode2_panes/`.
- **Preview-version doctor behaviour.** opencode2 has no stable tags, so
  `overcode doctor` never claims a tested range: it flags the installed
  build as a dev preview (pane chrome, the plugin API and the SQLite
  schema all move without notice) and names any `session_v2`/
  `session_message` schema drift — gated on the fleet actually containing
  an opencode2 agent (see the doctor checks section below).

---

## Launching a codex agent

```bash
overcode launch -n my-agent --backend codex -d ~/code/myproject
overcode launch -n my-agent -B codex --model gpt-5.6-sol
```

Same `-B` short form, same new-agent-modal toggle, same `overcode show`
backend line as opencode. Launch, resume, fork, kill, restart, hooks-grade
status (including `waiting_approval`), devcontainer support, and
token/context columns all work; cost is a list-price estimate, not a billed
figure — see the honesty note at the top of this document.

### Models

codex expects a bare model id and overcode passes `-m` through verbatim:

```bash
overcode launch -n cx -B codex --model gpt-5.6-sol
```

No provider prefix — that is opencode's grammar, not codex's.

---

## Launching a grok agent

```bash
overcode launch -n my-agent --backend grok -d ~/code/myproject
overcode launch -n my-agent -B grok --model grok-4.6
```

Same `-B` short form, same new-agent-modal toggle, same `overcode show`
backend line as opencode/codex. Launch, resume, fork, kill, restart, the
permission allowlist, hook-grade live status (including `waiting_approval`),
devcontainer support (install only — see the containers section for the
auth caveat), and the token/cost/context columns all work — see the honesty
note at the top of this document.

grok requires a SuperGrok or X Premium+ subscription and a `grok login` run
once outside overcode. If `~/.grok/auth.json` is missing or empty,
`overcode doctor` names `grok login` explicitly rather than letting the
launch fail with no explanation.

### Models

grok expects a bare model id and overcode passes `-m` through verbatim:

```bash
overcode launch -n gk -B grok --model grok-4.6
```

No provider prefix — same grammar as codex's, unlike opencode's
`provider/model` form. Phase 0 found `-m`/`--model` fails asymmetrically: an
unknown id is silently ignored by the interactive TUI (it just falls back to
the account default with no visible error) but rejected loudly by headless
`-p` mode. overcode does not currently pre-validate against `grok models`.

## Launching a hermes agent

```bash
overcode launch -n my-agent --backend hermes -d ~/code/myproject
overcode launch -n my-agent -B hermes --model gpt-5-mini
overcode launch -n my-agent -B hermes --bypass-permissions   # hermes --yolo
```

Same `-B` short form, same new-agent-modal toggle, same `overcode show`
backend line as the others. Launch, resume, restart, kill, hook-grade live
status (including `waiting_approval`), the approve/reject gestures, and the
token/context columns all work — every one of them verified against a real
Hermes Agent v0.21.3 driven through `overcode launch`/`send`/`restart`/
`kill` on 2026-09-17. Fork is grayed out (no launch grammar for it).

Hermes must be installed (`curl -fsSL
https://hermes-agent.nousresearch.com/install.sh | bash`) **and configured
with a model provider once, outside overcode** (`hermes model`, or
non-interactively `hermes config set model.provider openai-api` plus
`model.default gpt-5-mini` plus the provider's key in `$HERMES_HOME/.env`).
A fresh install with no provider opens Hermes's interactive setup wizard on
launch, which overcode cannot drive — `overcode doctor` names this up front
rather than letting the launch stall.

Every launch passes `--cli`: Hermes's `display.interface` config can
default a bare `hermes` to its Node-based TUI, whose chrome this backend
has not been verified against. Explicit beats config, the same posture
grok takes with `--permission-mode`. `$HERMES_HOME` (default `~/.hermes`,
including the per-profile homes `--profile` selects) is honoured for the
plugin, the config and the stats store alike.

### Models

Hermes takes its own model id form, and overcode passes `-m` through
verbatim: a bare id for a directly-keyed provider (`gpt-5-mini` with
`openai-api`) or `provider/model` for routed ones
(`anthropic/claude-opus-4.6` via OpenRouter). Which providers are usable
depends on what `hermes model` has been set up with; overcode does not
pre-validate.

### Permission modes

`--bypass-permissions` maps to `--yolo`, which skips every dangerous-command
approval prompt (verified live: `rm -rf` ran with no dialog). There is no
per-launch mode below that — `--skip-permissions`/permissive adds no flag
and behaves as normal. Hermes's own `approvals.mode` config is the knob:
`smart` (its default) has an auxiliary model pre-screen each dangerous
command and only escalates to the human dialog when it declines; `manual`
always asks; `off` equals `--yolo`. The approval dialog is a numbered box —
`1. Allow once / 2. Allow for this session / 3. Add to permanent allowlist /
4. Deny` — and `overcode send <name> approve` sends `1` + Enter,
`reject` sends `4` + Enter. Never send `2`/`3` as a default approve: one
silences the prompt for the session, the other writes the command pattern
into Hermes's permanent allowlist.

### Session id prescription and the permission allowlist

grok is the first non-Claude backend to use both of these overcode
capabilities:

- **`SESSION_ID_PRESCRIPTION`**: overcode mints a uuid and passes
  `-s/--session-id <uuid>` on every fresh launch (and on every fork — see
  below), so `overcode show <name>` displays the session id immediately
  instead of waiting for discovery. The session lands at
  `~/.grok/sessions/<percent-encoded-abs-cwd>/<uuid>/` (`/` → `%2F`,
  including the leading slash) — confirmed live, round-trip verified.
- **`PERMISSION_INJECTION`**: `--allowed-tools Bash,Read` becomes
  `--allow Bash --allow Read` — one repeated flag per tool, using the same
  `Tool(glob)` rule grammar Claude's `--allowedTools` speaks. A bare tool
  name means "allow every invocation of that tool," confirmed to actually
  suppress the approval dialog live for a matching command.
- **Fork prescribes a new id too**: `overcode launch-fork` mints a *second*
  fresh uuid for the forked agent (`--resume <source-id> --fork-session
  --session-id <new-uuid>`) — grok is the only backend where fork produces
  a distinct, overcode-chosen id rather than one the CLI generates on its
  own or one discovery has to find later.

---

## Support matrix

Capabilities are the `BackendCapability` flags each adapter declares;
overcode gates UI actions and telemetry off them.

| Capability | claude-code | opencode | opencode2 | codex | grok | Notes |
|---|---|---|---|---|---|---|
| `RESUME` | ✅ | ✅ | ✅ | ✅ | ✅ | opencode and opencode2: `--session <id>`; codex: `codex resume <id>` (subcommand); grok: `--resume <id>` |
| `FORK` | ✅ | ✅ | ❌ | ✅ | ✅ | opencode: `--session <id> --fork` — **verified**, creates a `(fork #1)` session; codex: `codex fork <id>` — **verified live**; grok: `--resume <id> --fork-session --session-id <new-uuid>` — **verified live**, and unlike the others grok prescribes the fork's own id too; opencode2: no `--fork` on the bare v2 TUI (the flag exists only on `mini`/`run`), so the capability is unset |
| `SESSION_ID_PRESCRIPTION` | ✅ | ❌ | ❌ | ❌ | ✅ | opencode and opencode2 mint their own `ses_…` ids; codex has no `--session-id`-shaped flag for fresh launches; grok's `-s/--session-id` requires a *new* conversation and round-tripped live to `~/.grok/sessions/<enc-cwd>/<uuid>/` |
| `HOOK_EVENTS` | ✅ | ✅ | ✅ | ✅ | ✅ | opencode: bundled telemetry plugin (below); opencode2: bundled *subdirectory* TUI plugin `.opencode/plugins/overcode-telemetry-v2/` (see the opencode2 section above) — same `hook_state`/`hook_events` files as v1, so `HookStatusDetector` is unchanged; codex: `-c 'hooks.<Event>=[...]'` + `--dangerously-bypass-hook-trust` injected on every launch (below); grok: global `~/.grok/hooks/overcode.json`, a Claude-compatible, camelCase-dialect hooks system (below) |
| `TRANSCRIPT_STATS` | ✅ | ✅ | ✅ | ✅ | ✅ | opencode: SQLite `session` table (below); opencode2: SQLite `session_v2`/`session_message` tables in the same `opencode.db` (see the opencode2 section above) — `session_v2.model`/`agent` may be NULL, with a newest-assistant-message fallback; codex: rollout-JSONL reader (below) — tokens/context populate accurately, cost is a list-price estimate from `pricing.py`'s `gpt-5.6-sol` entry (no local figure to bill against). grok's `GrokStatsReader` (below) reads a *full* local input/output/cost split from `updates.jsonl` — genuinely billing-accurate, unlike codex's estimate |
| `PERMISSION_INJECTION` | ✅ | ❌ | ❌ | ❌ | ✅ | opencode v1.18.19 has no per-launch tool allowlist flag; opencode2 likewise, and no env override beats a project deny on the preview build; codex's nearest concept is sandbox modes + `-c` config, not a tool allowlist; grok's `--allow <rule>` (repeatable) confirmed live to actually suppress the dialog, not just parse cleanly |
| `SKILLS` | ✅ | ❌ | ❌ | ❌ | ❌ | opencode *does* have a `/skills` command, codex and grok too — none has overcode integration |
| `SANDBOX_PROBE` | ✅ | ❌ | ❌ | ❌ | ❌ | Claude-only loopback heuristic; codex has its own (unrelated) sandbox |
| `SUBSCRIPTION_USAGE` | ✅ | ❌ | ❌ | ❌ | ❌ | Anthropic-only usage API |
| `AGENT_TEAMS` | ✅ | ❌ | ❌ | ❌ | ❌ | Claude Code experimental feature |

## Flag mapping

| overcode concept | claude-code | opencode (v1.18.19) | opencode2 (v0.0.0-dev-19272) | codex (v0.150.1) | grok (v1.0.5) |
|---|---|---|---|---|---|
| Binary | `claude` | `opencode` | `opencode2` | `codex` | `grok` |
| Bypass permissions | `--dangerously-skip-permissions` | `--auto` + `OPENCODE_PERMISSION=<allow-everything>` (genuinely overrides deny rules — see below) | `--auto` alone (the whole bypass — no env override beats a project deny on this build, see below) | `--dangerously-bypass-approvals-and-sandbox` | `--permission-mode bypassPermissions` |
| Permissive | `--permission-mode dontAsk` | `--auto` alone (approximate — deny rules still win, see below) | `--auto` too (same single knob — deny rules always win, see below) | `-a never --sandbox workspace-write` | `--permission-mode auto` (**not** `dontAsk` — see below) |
| Normal | (default) | opencode's own `permission` config | (default) | (default: `on-request` approval) | `--permission-mode default`, passed **explicitly on every launch** (see below) |
| Allowed tools | `--allowedTools a,b` | ✗ no flag exists | ✗ no flag exists | ✗ no flag exists | `--allow <rule>` repeated once per tool |
| Model | `--model sonnet` | `--model provider/model` | `{"model": "provider/model"}` in `OPENCODE_CONFIG_CONTENT` (a new session only: a resumed one keeps its model; see below) | `-m <model>` (bare id, e.g. `gpt-5.6-sol`) | `-m <model>` (bare id, e.g. `grok-4.6`) |
| Effort (`--effort`, #537) | `--effort <low\|medium\|high\|xhigh\|max>` | the agent's model variant via `OPENCODE_CONFIG_CONTENT` (`agent.<agent>.{model,variant}`; needs `--model`, the TUI has no `--variant`) | `provider/model#<variant>` in the `OPENCODE_CONFIG_CONTENT` model (needs `--model`; a new session only) | `-c model_reasoning_effort="<none\|minimal\|low\|medium\|high\|xhigh\|max>"` | `--reasoning-effort <level>` (canonical levels or a model's own menu id) |
| Persona | `--agent name` | `--agent name` | `{"default_agent": name}` in `OPENCODE_CONFIG_CONTENT` (the starting agent) | ✗ (`-p/--profile` is a config-layer override, not a persona flag) | `--agent name` |
| Prescribe session id | `--session-id <uuid>` | ✗ | ✗ (mints its own `ses_…` ids) | ✗ | `--session-id <uuid>` (new conversations only) |
| Resume | `--resume <id>` | `--session <id>` | `--session <id>` (every launch also passes `--standalone`, see below) | `codex resume <id>` (subcommand, options after) | `--resume <id>` |
| Fork | `--resume <id> --fork-session` | `--session <id> --fork` | ✗ (no `--fork` on the bare v2 TUI — the flag exists only on `mini`/`run`) | `codex fork <id>` (subcommand, options after) | `--resume <id> --fork-session --session-id <new-uuid>` |
| Telemetry injection | `--settings '<json>'` hooks | `.opencode/plugins/overcode-telemetry.js` | `.opencode/plugins/overcode-telemetry-v2/` (bundled *subdirectory* TUI plugin writing the standard `hook_state`/`hook_events` files — see below) | `-c 'hooks.<Event>=[...]'` × 8 + `--dangerously-bypass-hook-trust` | global `~/.grok/hooks/overcode.json` (marker + inertness-guarded) |
| Stats source | `~/.claude/projects/**.jsonl` | SQLite `~/.local/share/opencode/opencode.db` | SQLite `session_v2`/`session_message` in the same `opencode.db` | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` | `~/.grok/sessions/<enc-cwd>/<uuid>/updates.jsonl` + `summary.json` + `prompt_history.jsonl` |
| Graceful exit | `C-c`, then `/exit` | `Escape` ×2, then `/exit` | `Escape` ×2, then `/exit` **plus a trailing bare `Enter`** (the command autocomplete consumes the first Enter — see below) | `Escape`, then `/quit` | `Escape`, then `/quit` |
| Bare `C-c` | safe | kills the process | not verified on the preview build | **kills the process instantly, no confirmation** | **safe** — interrupts only, same as Escape (opposite of codex/opencode) |
| Clear conversation | `/clear` | `/new` | `/new` **plus a trailing bare `Enter`** (same autocomplete quirk as `/exit`) | `/new` | `/new` |
| Approve | `Enter` | `Enter` (confirms the preselected *Allow once*) | `Enter` (confirms the preselected *Allow once*) | `Enter` (confirms the preselected *Yes, proceed*) | `2` (no Enter — digit alone executes; option `1` is *always-approve*, not a one-time approve) |
| Reject | `Escape` | `Escape` | `Escape` (dismisses the dialog and declines the tool call) | `Escape` (no literal reject key) | `3` (no Enter) |
| Trust-folder dialog | "I trust this folder" | none | none observed | "Do you trust the contents of this directory?" — `Enter` accepts | none — confirmed absent even in a never-before-visited directory |

### Permission modes: permissive and bypass no longer collapse

overcode has three modes; opencode has one command-line flag (`--auto`) plus,
as of the Ancillary item shipped alongside 0.5.1, one env var
(`OPENCODE_PERMISSION`) that a genuinely stronger mode can use.

- **normal** → no flag. opencode asks according to its own `permission`
  config in `opencode.json` / `~/.config/opencode/opencode.jsonc`.
- **permissive** → `--auto`, and nothing else. `--auto` auto-approves
  anything not explicitly *denied*, so opencode's own `"deny"` rules still
  win — this is honestly closer to Claude's `dontAsk` than to
  `--dangerously-skip-permissions`, and stays that way for permissive.
- **bypass** → `--auto` **plus** `OPENCODE_PERMISSION` set to an
  allow-everything JSON blob (`OpencodeBackend.env_prefix()`, every key from
  opencode's own published config schema forced to `"allow"`). Unlike
  `--auto` alone, `OPENCODE_PERMISSION` is merged into opencode's resolved
  config *after* project config — live-verified via `opencode debug config`
  (Ancillary section of `docs/design/agent-backends-codex-grok.md`) that it
  genuinely **overrides** a project's `"deny"` rules, not just the ones
  `--auto` leaves alone. No file is written and nothing needs cleanup: the
  var is process-scoped, set only for the launched opencode process, gone
  the moment it exits.

If you need finer control than these three modes offer, put it in the
project's `opencode.json`:

```json
{ "permission": { "bash": "ask", "edit": "allow" } }
```

— note that in **bypass** mode, `OPENCODE_PERMISSION` overrides this file's
`deny`/`ask` rules too; use **permissive** if you want the project's own
rules to still apply.

`--allowed-tools` is silently ignored for opencode: the `--permissions`
flag the design research expected does not exist, and emitting it would
fail the launch outright.

### codex's permission modes are exact, not approximate

Unlike opencode, codex has a distinct flag for each of overcode's three
modes:

- **normal** → no flag. codex asks per its default `on-request` approval
  policy (only commands that reach outside the sandboxed workspace prompt).
- **permissive** → `-a never --sandbox workspace-write`. No approval dialog,
  but the sandbox itself still silently blocks out-of-workspace writes
  (reported back to the model, not to you).
- **bypass** → `--dangerously-bypass-approvals-and-sandbox`. Zero prompts,
  full filesystem access — codex's own banner shows `sandbox:
  danger-full-access` under this flag.

`--allowed-tools` is silently ignored for codex too: there is no
`--allowedTools`-shaped flag, and the nearest concepts (sandbox modes, `-c
key=value` config overrides) are not a tool allowlist.

### grok's permission modes are exact, and explicit on every launch

Like codex, grok has a distinct flag for each of overcode's three modes —
but grok adds a wrinkle codex and opencode don't have: **the user's own
config can silently override what overcode asks for**, so overcode never
omits the flag, even for "normal" mode.

- **normal** → `--permission-mode default`. Approval dialog for every tool
  call, same look as `permission_required.txt`.
- **permissive** → `--permission-mode auto`. **Not** `dontAsk` — Phase 0
  found `dontAsk` shows the *identical* approval dialog as `default`; only
  `auto` actually skips it (confirmed live: same test command, `auto`
  produced no dialog at all, `dontAsk` produced the full dialog).
- **bypass** → `--permission-mode bypassPermissions`.

**Why every launch passes `--permission-mode` explicitly, never relying on
the default:** grok's own `~/.grok/config.toml` can set
`[ui] permission_mode = "always-approve"` — a real setting on the machine
this was verified against. Phase 0 confirmed live that the launch flag
overrides it (`--permission-mode default` produced a real dialog despite the
config's always-approve; omitting the flag reproduced silent auto-approve).
If overcode ever omitted the flag for "normal" mode, a user with that config
line would get silent auto-approval regardless of what overcode's UI showed
them the mode as — so `build_command()` always emits `--permission-mode`,
never treats "normal" as "say nothing."

`--allowed-tools` **is** honored for grok, unlike opencode/codex: each
comma-separated tool name becomes its own `--allow <name>` flag, confirmed
live to both parse cleanly and actually suppress the dialog for a matching
command (`--allow 'Bash(echo *)'` was the exact rule-syntax probe; a bare
tool name is the parent case of that grammar — allow every invocation).

---

## Telemetry: the bundled opencode plugin

Claude Code lets overcode inject hooks on the command line (`--settings`).
opencode has no such flag, but it does have a plugin system, so overcode
ships one:

```
src/overcode/opencode_plugin/overcode-telemetry.js
```

At launch (and on every restart/revive/fork) the opencode backend copies
that file to:

```
<start_directory>/.opencode/plugins/overcode-telemetry.js
```

The hook-file writer (snapshot, event log, obligation carry-over, the
session-id cap), the tool-name map and the foreground classifier are shared
with the opencode2 plugin: the v1 plugin imports them from
`overcode-telemetry-v2/overcode-telemetry-core.mjs` beside it, so the
launch also installs the opencode2 plugin directory. opencode 1.18 loads
only `{plugin,plugins}/*.{ts,js}`, so neither the subdirectory nor the
`.mjs` is taken for a plugin of its own. The import is dynamic: with the
core missing the plugin registers nothing and status falls back to pane
polling.

The plugin subscribes to opencode's event bus and writes the *same*
`agents/<session id>/hook_state.json` / `hook_events.jsonl` files Claude Code's
hooks produce, so `HookStatusDetector` — obligation badges, foreground
classification, the status-detail column — works unchanged.

| opencode signal | overcode hook event | Status |
|---|---|---|
| `chat.message` (user) / `message.updated` role=user, unseen id | `UserPromptSubmit` | running |
| `session.status {busy\|retry}` while not already running | `UserPromptSubmit` | running (safety net) |
| `tool.execute.before` | `PreToolUse` | running |
| `permission.asked` — root **or sub-agent** session | `PermissionRequest` | **waiting_approval** |
| `permission.replied` (allow) | `PreToolUse` | running |
| `permission.replied` (reject) | `PostToolUse` | running |
| `tool.execute.after` | `PostToolUse` | running |
| `session.status {idle}` / `session.idle` | `Stop` | waiting_user (once per settle) |
| `session.error`, not `MessageAbortedError` | `StopFailure` | **error** — the idle that follows publishes nothing |
| `session.deleted` | `SessionEnd` | terminated |
| anything else from a sub-agent session | — | ignored |

opencode's lowercase tool names (`bash`, `read`, `webfetch`) are mapped onto
Claude's taxonomy (`Bash`, `Read`, `WebFetch`) so the detector's Bash-command
activity strings and sleep detection keep working.

Four of those rows come from a live re-verification against **v1.18.29**
(Sep 2026, issue #474, "opencode agents often show *running* when they are
not"); the verbatim captures are in `tests/fixtures_opencode_events/` and
the rules are written out as an executable oracle in
`tests/opencode_oracle.py`:

- **Sub-agents run on the same plugin.** A `task` tool call spawns a child
  session (`session.created` with `info.parentID`) that then fires its
  *own* `chat.message`, tool hooks and `session.idle`. The plugin used to
  adopt that child as a root, so its idle published a `Stop` in the middle
  of the parent's `Task` call and its id leaked into `agent_session_ids`
  (double-counted by the stats reader). Children are now remembered and
  never adopted. The one thing of theirs that *is* the parent's business is
  a permission dialog — it is drawn and answered in the parent's TUI — so
  a child's `permission.asked`/`replied` still surface.
- **`session.idle` is deprecated upstream.** `session.status {type: idle}`
  precedes it by a millisecond and is now the primary turn-end signal;
  either alone settles the turn, both together settle it once.
- **Errors used to be invisible.** A provider failure is `session.error`
  followed by idle *in the same millisecond*, so `Stop` overwrote
  `StopFailure` before any poll could see it. The idle after an error now
  publishes nothing; the red *error* state (with the bounded reason in the
  activity column, e.g. `API error: APIError: Incorrect API key provided…`)
  stays until the next prompt. A double-Escape interrupt arrives as
  `session.error {name: MessageAbortedError}` and is *not* an error.
- **`/exit` emits nothing at all.** No `session.deleted`, no bus event —
  the process just ends and the last `Stop` would say *waiting_user*
  forever. `HookStatusDetector` now reports *terminated* for any backend
  whose pane is back at a bare shell prompt with no live-TUI chrome near it.

### Prompt context: the rename notice and enhanced context

Claude's UserPromptSubmit hook prints the enhanced-context line (when the
agent has it on) and the one-shot rename notice that `overcode rename`
leaves in `agents/<id>/rename_notice.txt`, and Claude adds that output to
the model's context. Both opencode plugins get the same text from
`overcode hook-handler --prompt-context`, which prints exactly that,
consumes the notice and writes no hook state. The launcher exports
`OVERCODE_HOOK_COMMAND` (the absolute `overcode`, or `python -m
overcode.cli`) so the plugin can find it.

- **opencode (v1)**: `chat.message` waits for the command, then adds the
  text to the user message as a `synthetic` text part. opencode stores it
  with the message and sends it to the model; the TUI does not show it.
  Verified live on 1.18.29.
- **opencode2**: the server entrypoint (`index.js`) registers
  `session.hook("prompt")` and appends the text to the prompt, after a
  blank line. The model gets it, and the TUI shows it as part of the
  user's message. Verified live on dev-19272.
- Only the agent's own prompts get it. A `task`/`subagent` child's prompt
  does not, so a child never takes the rename notice.
- The first 3 user prompts also go to `agents/<id>/prompts.jsonl`, one
  `{"t": <ISO time>, "prompt": <first 1024 characters>}` per line, as the
  hook handler writes them for the other backends.
- If the command fails or takes more than 5 s, the prompt goes through
  without the context.

### Things worth knowing about the footprint

- **The plugin files are visible to git.** They land in your project as an
  untracked `.opencode/plugins/overcode-telemetry.js` and
  `.opencode/plugins/overcode-telemetry-v2/`. Overcode does **not**
  edit your `.gitignore` or `.git/info/exclude` — that is your repository's
  business. Add them to either one if you want them hidden. Committing them
  is also fine.
- **It is inert outside overcode.** The plugin registers *no hooks at all*
  unless `OVERCODE_SESSION_NAME` and `OVERCODE_TMUX_SESSION` are both in the
  environment. Your own `opencode` runs in that directory are unaffected.
- **Your own file is never clobbered.** Overcode only rewrites the file if it
  still carries the `OVERCODE-PLUGIN-MARKER` line. Replace the contents and
  overcode leaves it alone permanently.
- **It is not removed when the agent dies.** Re-ensuring on the next launch is
  cheaper and safer than a teardown race. Delete it whenever you like;
  overcode recreates it.
- **Project-local, never global.** Registering the plugin in
  `~/.config/opencode/` would load overcode's telemetry into every opencode
  session you ever run. A project copy is scoped to the directory overcode
  launched in.
- **A plugin module may export only its factory.** opencode calls *every*
  export as a plugin factory; an exported helper crashes the whole opencode
  process at load time. If you fork the plugin, keep the single-export shape.

`overcode doctor` reports `missing-settings` for an opencode agent whose
project directory has no plugin — that agent is running on pane polling.

---

## Telemetry: codex hook injection

Codex CLI ships a stable, enabled-by-default hooks system with 12 events,
resolved by openai/codex source + a live-verified Phase 0 probe
(`docs/design/agent-backends-codex-grok.md` Appendix A). Unlike opencode,
codex needs no plugin file and no project-directory write at all: every
launch passes one `-c` config override per event plus a trust-bypass flag:

```
-c 'hooks.UserPromptSubmit=[{hooks=[{type="command",command="<overcode-bin> hook-handler --backend codex"}]}]'
-c 'hooks.PreToolUse=[...]'
-c 'hooks.PostToolUse=[...]'
-c 'hooks.PermissionRequest=[...]'
-c 'hooks.Stop=[...]'
-c 'hooks.Interrupt=[...]'
-c 'hooks.SessionStart=[...]'
-c 'hooks.SessionEnd=[...]'
--dangerously-bypass-hook-trust
```

`<overcode-bin>` is resolved the same way Claude Code's `--settings`
injection resolves it (`shutil.which("overcode")`, falling back to `python -m
overcode.cli`), so the hook subprocess finds overcode regardless of how it
was installed. `command` is a **bare shell string**, not an array — codex's
`HookHandlerConfig::Command` type differs from Claude's `command: [str,
...]` here, and the array form fails to parse.

**Why `--dangerously-bypass-hook-trust` is safe here.** Without it, an
identical `-c 'hooks...'` override fires zero hooks, silently — codex's hook
trust model normally requires a one-time interactive review (`t` to trust in
the TUI), which durably writes a `[hooks.state...]` entry into your *global*
`~/.codex/config.toml`. The bypass flag skips that review for the process
overcode itself launches, with **zero file writes anywhere** — cleaner than
the interactive-trust alternative, not just faster. The command it registers
is `overcode hook-handler` (or the venv-qualified equivalent) — a command
overcode wrote and vets itself, on a process overcode itself started; the
flag never touches a codex session you launch by hand outside overcode.

`overcode doctor` reports `missing-settings` for a codex agent whose argv
lacks `--dangerously-bypass-hook-trust` — see the doctor section below.

**Prompt context reaches the model.** As with Claude, the UserPromptSubmit
hook's stdout (the enhanced-context line, the one-shot rename notice) is
added to the conversation. codex sends it as a separate developer-role
message, not as part of the prompt. Verified live on 0.156.1, and in
`codex-rs/hooks/src/events/user_prompt_submit.rs`. On exit 0, codex adds
plain stdout as is. Stdout that parses as UserPromptSubmit JSON is read for
`hookSpecificOutput.additionalContext`. Stdout that looks like JSON but does
not parse fails the hook. Above about 2,500 tokens (the per-hook
`additionalContextLimit`), codex saves the output to a file and sends a
preview.

**Hook cost.** Every backend fires `overcode hook-handler` on every tool
call, so its startup time is paid fleet-wide, many times a second. The
`overcode` console script (`overcode.entrypoint:main`) dispatches
`hook-handler [--backend <name>]` straight to `hook_handler.handle_hook_event()`
(and the opencode plugins' `hook-handler --prompt-context` to
`handle_prompt_context()`) before
the typer CLI, rich, or libtmux are imported — roughly 20 ms per event
instead of 80 ms. Any other invocation falls through to the full CLI.

### Event mapping and the Interrupt/SessionStart additions

Codex's hook stdin is snake_case and Claude-shaped already
(`hook_event_name`, `session_id`, `tool_name`, `permission_mode`, ...), so
`overcode hook-handler` needs no dialect translation for it: codex's
`hook_dialect` is the default, Claude-shaped `hook_dialects.HookDialect`.

**`--backend <name>`.** Every backend's registered hook command names its
backend (`hook-handler --backend codex`), and `hook_handler` asks
`hook_dialects.for_backend()` for that backend's dialect. A command
registered by an older overcode carries no name; the dialect is then guessed
from the payload (camelCase `hookEventName` means grok). `hook_dialects` is
stdlib-only and keyed by name so the hook path never imports the backend
registry; a unit test pins it to each backend's `hook_dialect`.

| codex event | overcode hook event | Status |
|---|---|---|
| `UserPromptSubmit` | `UserPromptSubmit` | running |
| `PreToolUse` / `PostToolUse` | `PreToolUse` / `PostToolUse` | running |
| `PermissionRequest` | `PermissionRequest` | **waiting_approval** |
| `Stop` | `Stop` | waiting_user |
| `Interrupt` | `Interrupt` | waiting_user |
| `SessionStart` | `SessionStart` (+ records `session_id`) | waiting_user |
| `SessionEnd` | `SessionEnd` | terminated |

Two events here have no Claude Code analogue and are registered only for
codex (`CodexBackend.hook_events`, never added to `OVERCODE_HOOKS`,
which is what Claude's `--settings` injection reads — Claude never sends
either one):

- **`Interrupt`** fires when the user hits Escape mid-turn. Claude Code
  prints no Stop/SessionEnd hook on interrupt at all, so overcode has to
  scrape the pane for an "interrupted" marker to downgrade a stuck
  `running`; codex's hook stdin says so directly, so the event→status map
  alone does the downgrade — no pane read needed.
- **`SessionStart`** is where overcode learns codex's *first* session id.
  Codex has no `--session-id`-shaped flag, so — unlike Claude, which
  prescribes the id up front — this is the only event that can introduce it.
  It is not the only channel for recording one, though: `handle_hook_event`
  reads `session_id` off *every* hook event that carries one, for every
  backend, and folds it into `hook_state.json`'s `agent_session_ids`
  / `agent_session_id`. That is what makes restart-resume and fork target the
  right conversation, and it is also `CodexStatsReader`'s primary lookup key
  (below). Reading it from every event matters because a prescribed id does
  not stay current: `/clear` (and auto-compaction) mint a new one mid-session,
  and a changed id is mirrored into `sessions.json` so
  `restart --resume` lands in the conversation the agent is actually in
  rather than the one it was launched with.

---

## Stats: the SQLite session store

`OpencodeStatsReader` (`src/overcode/backends/opencode_stats.py`) reads
opencode's store read-only (`file:…?mode=ro`, short busy timeout — it never
writes, and never blocks the daemon tick). The path comes from `OPENCODE_DB`,
then `OPENCODE_DATA_DIR`, then `$XDG_DATA_HOME/opencode/opencode.db`, then
`~/.local/share/opencode/opencode.db`.

| overcode column | opencode source |
|---|---|
| input tokens | `session.tokens_input` |
| output tokens | `session.tokens_output` + `session.tokens_reasoning` |
| cache write / read | `session.tokens_cache_write` / `tokens_cache_read` |
| cost | `session.cost` (what the provider actually charged); recomputed from `pricing.py` when it is 0, which is the subscription-auth case |
| model | `session.model` JSON, rendered back as `provider/model` |
| context | newest assistant `message.data.tokens.total`, divided by the `limit.context` of opencode's **own** cached models.dev catalog (`~/.cache/opencode/models.json`) — the exact denominator opencode's console uses. See "CTX%: what the context column divides by" below |
| interactions | count of `message.data.role == "user"` |

Rows are located by the opencode session ids the plugin recorded into the
hook state (`agent_session_id` / `agent_session_ids`) — the exact analogue of
Claude's prescribed `--session-id`. Without the plugin it falls back to
matching `session.directory` against the agent's working directory within its
launch-time window, ignoring child (`task`) sessions.

Any failure — no database, a lock, a renamed column — returns "unknown", so
the columns render dashes rather than misleading zeros. Schema drift also
raises an `overcode doctor` warning naming the missing columns.

---

## CTX%: what the context column divides by

The `CTX` column is `current context tokens ÷ context window`. The numerator
is whatever the backend's own telemetry reports as the size of the most
recent turn's prompt; the denominator is the window the *backend* will fill
before it compacts. Getting the denominator from the backend's own source
wherever one exists is the rule — a percentage against some other window is
worse than no percentage, because the column's whole job is to warn before
*that agent's* window fills (#469).

| Backend | Numerator | Denominator (window) |
|---|---|---|
| claude-code | latest assistant turn's `input_tokens + cache_creation_input_tokens + cache_read_input_tokens` from the transcript | curated table in `history_reader.MODEL_CONTEXT_WINDOWS` (per-model, cited), then the models.dev catalog (freshest local copy, else the bundled snapshot) |
| codex | latest `token_count` event's `last_token_usage.total_tokens` | the same event's `model_context_window` — codex's live self-report (258,400 for the gpt-5.6 line: its 272K standard context less a 5% reserve). Falls back to the curated table, then the snapshot |
| opencode | newest assistant `message.data.tokens.total` (= input + output + reasoning + cache read + cache write; verified equal on live rows) | `limit.context` for the launched `provider/model` in opencode's own cached models.dev catalog, `~/.cache/opencode/models.json` (`$XDG_CACHE_HOME` honoured). Falls back to the bundled snapshot, then the curated table |
| grok | latest `params._meta.totalTokens` in `updates.jsonl` | curated table (`grok-4.6`/`grok-4.5` = 500K per docs.x.ai), then the snapshot — grok's session files carry no window figure |

Unknown everywhere → a dash, never a borrowed default (the original #469
bug: an unrecognised model silently divided by 200K).

**Why opencode reads opencode's catalog, not our table.** The #469 report
was 11,822 tokens on `openai/gpt-5.6-sol` reading **1%** in opencode's
console but **6%** in overcode. After the "assume nothing" fix it read 5% —
still not 1%. Both denominators are real numbers for that model:

- codex's CLI reports **258,400** as `model_context_window` — the 272K
  standard-context tier (the boundary at which OpenAI's long-context
  pricing kicks in) less codex's 5% compaction reserve. That is the window
  codex fills before it compacts, so it is right for codex agents and it is
  what the curated table carries.
- models.dev lists **1,050,000** for the same model — the API's advertised
  long-context ceiling. opencode's TUI divides by exactly this
  (`Math.round(total / model.limit.context * 100)`, read off its bundled
  client code, v1.18.29), and its auto-compaction fires against the same
  figure, so an opencode agent on that model really will run to ~1M before
  compacting. `11,822 / 1,050,000 ≈ 1%`.

So a single per-model number cannot serve both backends; the per-backend
rule above is the consistent one, and it is the same principle codex
already used (prefer the CLI's own figure over the static table). Reading
opencode's cache is what makes the TUI agree with the console. Caveats:
an `opencode.json` per-model `limit` override is applied inside opencode's
process and is invisible to overcode; and opencode's cache is refreshed by
opencode itself, so a host that has never run opencode falls through to the
bundled snapshot (same models.dev data, possibly a different vintage).

The catalog tiers and the curated tables are described in
docs/configuration.md, "Model metadata (context windows and pricing)".

## Stats: the rollout JSONL (codex)

`CodexStatsReader` (`src/overcode/backends/codex_stats.py`) reads codex's
own transcript format — one append-only JSONL file per conversation at
`~/.codex/sessions/YYYY/MM/DD/rollout-<ISO-ts>-<uuid>.jsonl` (`CODEX_HOME`
honoured, defaulting to `~/.codex`) — read-only, never writing. The file is
parsed incrementally: each call `stat`s it and reads only the bytes appended
since the last call, so a quiet agent costs one `stat` (#524; see
`docs/design/archive/opencode-stats-reader-performance.md`).

| overcode column | codex source |
|---|---|
| input tokens | latest `event_msg` (`payload.type=="token_count"`) `info.total_token_usage.input_tokens` minus `cached_input_tokens` and `cache_write_input_tokens` (OpenAI's input count includes them; `total_tokens == input_tokens + output_tokens`) |
| output tokens | same event's `output_tokens` (already includes `reasoning_output_tokens`) |
| cache write / read | same event's `cache_write_input_tokens` / `cached_input_tokens` |
| context | same event's `last_token_usage.total_tokens` — the latest request's input (which already carries the whole conversation) plus its output. The cumulative `total_token_usage` re-counts the resent context every turn, so it overstates occupancy (a two-turn session read ~2x codex's own `/status` figure); it feeds only the Σ token columns |
| model | latest `turn_context.payload.model` (one line per turn) |
| interactions | `response_item` messages where `role=="user"` **and** `internal_chat_message_metadata_passthrough.content_item_kinds` contains `"user.text"` — excludes injected `<environment_context>`/skills/permissions scaffolding, which carries its own kind tags instead |
| cost | **not a dash — a list-price estimate, not a billed figure.** codex is subscription/API billed with no local per-turn charge (matches Claude's transcript, which also carries none), so there is nothing to compare an estimate against. `pricing.py`'s `MODEL_PRICING` table carries a `gpt-5.6-sol` entry (codex's account-default model — Appendix A), sourced from OpenAI's own pricing docs and standard-tier/short-context only (batch/flex/fast-mode and long-context tiers aren't modelled, since overcode has no signal for which tier a turn ran under). A codex turn on a different model than `gpt-5.6-sol` still falls back to your configured *default* per-token price (`settings.get_model_pricing`), the same behaviour every backend gets for an unrecognized model — live-verified during Phase 2 smoke testing. Either way the column always shows a real dollar figure, never a dash; treat it as informative, not as billing-accurate |

Rows are located by the codex session id recorded into
`hook_state.json` (`agent_session_id` / `agent_session_ids` — the
exact field names and mechanism opencode's plugin also writes, since both
ride the same `hook_handler.write_hook_state()` code path). `SessionStart` is
where codex's first id arrives, but the id is re-read from every hook event
that carries one, and the snapshot names whichever conversation the session
record currently points at — so a reset mid-session moves it too. Without a
recorded id — hooks never fired, or the state file predates this phase — it
falls back to matching `session_meta.cwd` against the agent's working
directory within a few calendar days of its launch time, the same
directory+time fallback shape `OpencodeStatsReader` uses, bounded so it never
scans the user's entire session history.

Any failure — missing directory, a corrupt line, an unreadable file —
returns "unknown", so the columns render dashes rather than misleading
zeros. A `token_count` event missing expected keys raises an `overcode
doctor` warning naming them, checked against the most recently modified
rollout file rather than every session ever recorded.

---

## Telemetry: grok's global hooks file

grok ships a hooks system that is *explicitly* Claude Code compatible
(grok's own bundled docs describe it that way) — same event names
(`UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, `StopFailure`,
`SessionEnd`), same exit-code-2 semantics, plus a grok-only `StopCancelled`
event and `Notification` events with `idle_prompt`/`permission_prompt`
matchers. Unlike Claude Code (`--settings` on the command line) or codex
(`-c` config overrides), grok has no per-launch injection flag, so overcode
ships a small JSON file instead:

```
~/.grok/hooks/overcode.json
```

written by `GrokBackend.prepare_launch()` (`ensure_hooks_installed()` in
`src/overcode/backends/grok.py`) on every launch/restart/revive/fork. It
registers:

```
UserPromptSubmit, PreToolUse, PostToolUse,
Stop, StopFailure, StopCancelled,
SessionStart, SessionEnd,
Notification (matcher: permission_prompt),
Notification (matcher: idle_prompt)
```

— the five registrations grok's own hooks doc says a "complete busy and idle
indicator" needs (`UserPromptSubmit` + `Stop` + `StopFailure` +
`StopCancelled` + the `idle_prompt` backstop), plus `SessionStart`/
`SessionEnd` for parity with the other backends and `PreToolUse`/
`PostToolUse` for the running-state detail. Every registration shares one
command, with a 5-second timeout (grok defaults `Stop`-family gates to 600s;
overcode never needs that long since none of these ever return a block
decision):

```
sh -c '[ -n "$OVERCODE_SESSION_NAME" ] || exit 0; exec <overcode-bin> hook-handler --backend grok'
```

### Why global, not project-scoped

grok's project-local hooks (`.grok/hooks/*.json`) require folder trust
(`--trust`/`/hooks-trust`), which grants MCP+LSP+hook trust to the *whole
directory* — too big a side effect for overcode to grant silently on your
behalf. `~/.grok/hooks/*.json` is **always trusted**, no matter which
project you launch grok in, so overcode writes there instead — inertness
(below) is what keeps that safe.

### Things worth knowing about the footprint

- **The file is visible outside your project.** It lives in your home
  directory, not any repository, so there's nothing to `.gitignore`.
- **It is inert outside overcode.** The command guards on
  `OVERCODE_SESSION_NAME` being set — hook subprocesses inherit the grok
  process's environment, so any `grok` session you launch by hand, in any
  directory, on any machine, runs the exact same registered hooks and exits
  immediately without touching your filesystem.
- **Your own file is never clobbered.** Overcode only rewrites the file if
  its `description` field still carries the `OVERCODE-HOOKS-MARKER` string.
  Replace the contents (or the marker) and overcode leaves it alone
  permanently.
- **It is not removed when the last agent dies.** It's global, not
  per-project — every future grok launch anywhere needs it. Delete it
  whenever you like; overcode recreates it on the next launch.

`overcode doctor` reports `missing-settings` for a grok agent whose global
hooks file is missing or de-markered — see the doctor section below.

**Prompt context does not reach the model.** grok discards the stdout of a
UserPromptSubmit hook that lets the prompt through, and it has no
`additionalContext` for that event either. grok's own hooks guide says so
(`~/.grok/docs/user-guide/10-hooks.md`, and the same text is in the 1.0.34
binary). So a grok agent never sees the enhanced-context line, and a
renamed grok agent is not told its new name. A UserPromptSubmit hook can
only block the prompt, and the reason goes to the user, not the model.
grok does pass `additionalContext` to the model from PreToolUse,
PostToolUse, PostToolUseFailure and Stop hooks. Those could carry the
rename notice on the agent's next tool call, but nothing uses them for it
yet. Not checked live: grok was not signed in on the test machine.

### Dialect and event mapping

grok's hook stdin is **camelCase** (`hookEventName`, `sessionId`,
`promptId`, `toolName`, `toolInput`, `toolResult`, …) where Claude's/codex's
is snake_case — confirmed live, exact JSON captured during Phase 0.
grok's dialect (`hook_dialects.GrokHookDialect`) translates keys (grok's
`toolResult` maps to Claude's `tool_response` — a genuine rename, not just
casing); a second pass, `_apply_grok_semantics()`, handles the parts that
aren't just casing:

| grok event | overcode hook event | Status |
|---|---|---|
| `UserPromptSubmit` | `UserPromptSubmit` | running |
| `PreToolUse` / `PostToolUse` | `PreToolUse` / `PostToolUse` | running |
| `Notification` (matcher `permission_prompt`) | `PermissionRequest` | **waiting_approval** |
| `Stop` (`reason == "end_turn"`) | `Stop` | waiting_user |
| `StopCancelled` | `Stop` | waiting_user |
| `StopFailure` | `StopFailure` | error |
| `Notification` (matcher `idle_prompt`) | `Stop` | waiting_user (idle backstop) |
| `SessionEnd` | `SessionEnd` | terminated |
| `SessionStart` | (records `session_id`) | — |

grok's own lowercase tool names are mapped onto Claude's taxonomy so the
detector's Bash-command activity strings and obligation tracking keep
working: `run_terminal_command`→`Bash`, `read_file`→`Read`,
`search_replace`→`Edit`, `grep`→`Grep`, `list_dir`→`Glob`,
`web_search`→`WebSearch`, `spawn_subagent`→`Task`. An unaliased tool name
passes through unchanged.

Three filtering rules, all load-bearing (verified live during Phase 0 and
Phase 4 smoke testing):

- **Session-teardown `Stop` is dropped.** grok fires a *second* `Stop` at
  session end with `reason` set to `"shutdown"`/`"channel_closed"` instead of
  `"end_turn"` — a handler that doesn't filter on `reason` double-settles on
  every exit. `SessionEnd` is the event that owns teardown.
- **Subagent events never touch the session's own status.** Any event
  carrying `subagentType` is dropped entirely — "a subagent's stop is not
  the session's" (grok's own hooks doc).
- **Stale turn-end reports are ignored.** A `StopCancelled`/`Stop`/
  `StopFailure` report can be dispatched after the *next* turn's
  `UserPromptSubmit` already started (grok's own command loop, not
  overcode's). `hook_handler` tracks the newest `promptId` seen on
  `UserPromptSubmit` (`active_prompt_id` in `hook_state.json`) and
  drops a turn-end report whose `promptId` doesn't match it. Events with no
  `promptId` at all (the `idle_prompt` backstop, the session-end `Stop`)
  always settle unconditionally — that's grok reporting on the *session*,
  not a turn.

---

## Stats: grok's updates.jsonl / summary.json / prompt_history.jsonl

`GrokStatsReader` (`src/overcode/backends/grok_stats.py`) needs no discovery
at all: `SESSION_ID_PRESCRIPTION` means overcode always minted the session
id itself, so it keys straight into
`~/.grok/sessions/<percent-encoded-abs-cwd>/<uuid>/` (`GROK_HOME` honoured,
defaulting to `~/.grok`; the cwd encoding is a full absolute-path
percent-encode, `/`→`%2F`, including the leading slash). `updates.jsonl` and
`prompt_history.jsonl` are parsed incrementally, the same way as codex's
rollout (#525). The burn-rate window is a bisect over the folded turns.

| overcode column | grok source |
|---|---|
| input tokens | every `turn_completed` update's `usage.inputTokens`, **summed** across the session |
| output tokens | same, `usage.outputTokens` + `usage.reasoningTokens`, summed |
| cache read / write | same, `usage.cachedReadTokens` / `usage.cacheCreationTokens`, summed |
| cost | same, `usage.costUsdTicks` summed, divided by 1e9 (nano-dollars — see below) |
| context | latest `params._meta.totalTokens` seen across `updates.jsonl`, in file order |
| model | `summary.json`'s `current_model_id` |
| interactions | count of `prompt_history.jsonl` lines (one per project, not per session) whose `session_id` matches |

Two things the original design research got wrong, corrected empirically
against a real 413-message session before this reader was written (see
`grok_stats.py`'s module docstring for the full account):

- **`turn_completed.usage` is per-turn, not cumulative.** A real session's
  consecutive `usage` objects are *not* monotonically increasing (observed
  `inputTokens` sequence: 4,130,868 → 89,480 → 452,829 → …) — each one
  covers only the turns since the previous report. `GrokStatsReader`
  therefore **sums** every `turn_completed.usage` object rather than taking
  "the latest one" the way codex's genuinely-cumulative `token_count` events
  are read.
- **`costUsdTicks` is nano-dollars** (1e9 ticks per USD), not the millionths
  the design doc's single early sample hadn't ruled out. Cross-checked
  against the same real session: a small turn (~13.6k input tokens, heavy
  reasoning) priced at 113,440,000 ticks → $0.11, and a much larger batch
  (4.1M input, 3.3M of it cached, 137k output/reasoning) priced at
  7,295,125,400 ticks → $7.30 — both land in a plausible dollar-per-token
  range; the millionths reading would have put the second figure at $7,295,
  which is not plausible for the token counts involved.

Any failure — missing directory, a corrupt line, an unreadable file —
returns "unknown", so the columns render dashes rather than misleading
zeros. A `turn_completed.usage` object missing expected keys raises an
`overcode doctor` warning naming them, checked against the most recently
modified session directory rather than every session ever recorded.

`pricing.py`'s `grok-4.6`/`grok-4.5` entries (standard-tier, short-context,
sourced from xAI's own docs) exist only as the generic cost-estimate
fallback every backend gets when the real per-turn figure above is
unavailable — `GrokStatsReader`'s `costUsdTicks` read is the number that
actually reaches the cost column in the normal case. The `grok-4.6` entry
was cross-checked against the real session above: pricing its largest batch
(790,868 non-cached + 3.34M cached input tokens, 137k output/reasoning) at
the long-context tier (≥200k tokens, the whole request billed at the higher
rate) gives ≈$8.15, within ~12% of the real billed $7.30 — consistent with
a session whose per-call context had grown past the long-context threshold.

---

## Telemetry: hermes's plugin

Hermes has three hook surfaces — Python plugins (in-process), shell hooks
(a `hooks:` block in its config.yaml, Claude-compatible JSON on stdin) and
gateway hooks (messaging only). overcode uses the **plugin** one, for the
same reason it uses a plugin for opencode: the CLI's own hook vocabulary
(`pre_llm_call`, `post_tool_call`, `pre_approval_request`, …) can be
translated into Claude's *inside the agent process*, so `overcode
hook-handler` never learns a third dialect. The shell-hook route would have
meant twelve list-valued entries in the user's 100KB commented config.yaml
plus a per-launch consent env var; the plugin route is two files and one
config key Hermes writes itself.

```
$HERMES_HOME/plugins/overcode/plugin.yaml
$HERMES_HOME/plugins/overcode/__init__.py
```

copied from `src/overcode/hermes_plugin/` by `HermesBackend.prepare_launch()`
(`ensure_plugin_installed()`) on every launch/restart/revive, then enabled —
Hermes plugins are opt-in — by shelling out once to

```
hermes plugins enable overcode --no-allow-tool-override
```

(`ensure_plugin_enabled()`; the `--no-allow-tool-override` spelling is the
non-interactive one — bare `enable` prompts on `/dev/tty` about a
tool-override capability this plugin never requests). That is the only
time overcode invokes Hermes outside a launch, it only happens while
`plugins.enabled` in Hermes's config.yaml doesn't yet list `overcode`, and
Hermes rewrites its own config file — overcode never round-trips it.

### Things worth knowing about the footprint

- **It is global, under `$HERMES_HOME`, not in your project.** Hermes only
  discovers plugins under its home; there is no per-project plugin
  directory. Nothing to `.gitignore`.
- **It is inert outside overcode.** Every callback returns immediately
  unless `OVERCODE_SESSION_NAME` and `OVERCODE_TMUX_SESSION` are set — a
  `hermes` session you launch by hand loads the plugin and does nothing.
- **Your own plugin of that name is never clobbered.** overcode only writes
  into the directory if its `plugin.yaml` still carries the
  `OVERCODE-PLUGIN-MARKER: overcode-hermes-telemetry` string. Replace the
  contents (or the marker) and overcode leaves it alone permanently.
- **It is not removed when the last agent dies.** `overcode hooks
  uninstall-backend hermes` removes it (marker-guarded); `hermes plugins
  disable overcode` is the user's own tool for the config entry.
- **It runs in-process, stdlib-only, and never raises.** Each hook pipes
  one JSON object to `overcode hook-handler` (bounded 10s) — the same
  subprocess Claude Code, codex and grok invoke — found via the
  `OVERCODE_HOOK_COMMAND` env var the launcher exports (Hermes's venv
  python has no `overcode` on PATH by default).

### Event mapping

| Hermes hook | overcode hook event | Status |
|---|---|---|
| `on_session_start` | `SessionStart` (records `session_id`) | — |
| `on_session_reset` (`/new`) | `SessionStart` (records the new id) | — |
| `pre_llm_call` | `UserPromptSubmit` | running |
| `pre_tool_call` / `post_tool_call` | `PreToolUse` / `PostToolUse` (`status == "error"` → `PostToolUseFailure`) | running |
| `pre_approval_request` (surface `cli`/`tui`/…) | `PermissionRequest` | **waiting_approval** |
| `post_approval_response` (choice `once`/`session`/`always`) | `PreToolUse` for the approved command | running |
| `post_llm_call` | `Stop` | waiting_user |
| `on_session_end` (`interrupted`) | `Interrupt` | waiting_user |
| `on_session_end` (`failed`) | `StopFailure` | error |
| `on_session_finalize` (`shutdown`/`keyboard_interrupt`) | `SessionEnd` | terminated |

Dropped on purpose: the `smart` approval surface's `pre_approval_request`/
`post_approval_response` pair (that is Hermes's auxiliary model
pre-screening the command, no human involved — it resolves in seconds and
would flash yellow on every dangerous command it waves through), denied
approvals (Hermes fires `post_tool_call` with status `blocked` right after,
which settles the status on its own), and `on_session_finalize` with reason
`session_boundary` (a `/new`, followed by `on_session_reset` for the new id
— not a teardown). `pre_llm_call` is also the one hook whose return value
is used: `overcode hook-handler`'s stdout for `UserPromptSubmit` (the
time/budget context line) comes back as `{"context": …}`, which Hermes
injects into the turn exactly as Claude Code injects a `UserPromptSubmit`
hook's output. A budget-exceeded block (exit 2) cannot stop a Hermes turn
— `pre_llm_call` can inject, not block — so the `UserPromptSubmitRejected`
state still turns the row purple, but the prompt goes through.

Hermes's own tool names are mapped onto Claude's taxonomy so the running-
state detail and obligation tracking keep working: `terminal`→`Bash`,
`read_file`→`Read`, `write_file`→`Write`, `patch`→`Edit`,
`search_files`→`Grep`, `web_search`→`WebSearch`, `web_extract`→`WebFetch`,
`delegate_task`→`Agent`. An unaliased name passes through unchanged.

---

## Stats: hermes's state.db

`HermesStatsReader` (`src/overcode/backends/hermes_stats.py`) reads
`$HERMES_HOME/state.db` — a WAL-mode SQLite store, opened read-only with a
short busy timeout the way opencode's is. The `sessions` row carries
**cumulative** `input_tokens`/`output_tokens`/`cache_read_tokens`/
`cache_write_tokens`/`reasoning_tokens` (reasoning folds into output, as
for opencode/codex), `model`, `cwd`, `started_at`, and `estimated_cost_usd`
with a `cost_status`; the `messages` rows give interaction counts and
per-turn work times (user message → last assistant message of the turn).
Compression-split children (`parent_session_id`) are folded into their
parent.

Three shape facts, all verified live, drive the reader:

- **The live context size is `model_config._usage_anchor.prompt_tokens`** —
  the prompt size of the most recent API call, which is exactly the number
  Hermes's own status bar shows (`12.7K/400K`). CTX% divides it by
  `model.context_length` from Hermes's config.yaml when the user pinned
  one, else by overcode's model tables (which agreed with Hermes's own
  catalogue for the models checked — 400K for `gpt-5-mini`).
- **`messages` carries no per-message token usage**, so the burn-rate
  window can't be rebuilt from history the way opencode's is. The reader
  samples the session totals once per daemon tick and answers "since
  *t*" as the delta from the oldest sample at or after *t* — exact within
  a daemon's lifetime, and after a daemon restart it under-reports (never
  over-reports) until a fresh sample lands inside the window.
- **`estimated_cost_usd` is `0.0` with `cost_status = "unknown"`** for
  providers Hermes has no price list for (`openai-api` at verification), so
  `get_stored_cost` only trusts a non-zero figure whose status isn't
  `unknown`; otherwise the daemon prices the real token counts through
  overcode's own model tables, as it does for codex.

Session discovery is the opencode shape: the plugin's `SessionStart`
records the id (`YYYYMMDD_HHMMSS_<hex>`, so a leftover Claude UUID is never
adopted), and the fallback matches `source = 'cli'` rows by `cwd` + launch
time — weaker than it sounds, because Hermes writes `cwd` when a session is
*finalized*, not started, so a plugin-less running session can carry a NULL
`cwd` until it ends.

---

## Opting out of telemetry

Every non-Claude backend's telemetry has an on-disk footprint of some kind
(codex is the one exception — its hooks are per-launch argv, not a file).
If you'd rather not have overcode write anything until you're sure about a
backend, turn it off per-backend in `~/.overcode/config.yaml`:

```yaml
backend_telemetry:
  opencode: off
  opencode2: off   # skip installing .opencode/plugins/overcode-telemetry-v2/ (bundled plugin)
  codex: off
  grok: off
```

Default is `on` for every backend, so nothing changes until you opt one out.
Each backend's actual footprint, for reference:

| Backend | Footprint | Scope |
|---|---|---|
| `claude-code` | none — hooks ride per-launch `--settings` flags | n/a, and **exempt from this knob** (see below) |
| `codex` | none — hooks ride per-launch `-c 'hooks.<Event>=...'` + `--dangerously-bypass-hook-trust` flags | n/a |
| `opencode` | `<project>/.opencode/plugins/overcode-telemetry.js` plus the shared core's `overcode-telemetry-v2/` directory, written by `prepare_launch()` | per-project |
| `opencode2` | `<project>/.opencode/plugins/overcode-telemetry-v2/` (`index.js` + `tui.js` + the shared reducer core — a plugin *subdirectory*, written by `prepare_launch()`) | per-project |
| `grok` | `~/.grok/hooks/overcode.json`, written by `prepare_launch()` | global (inert outside overcode — see above) |

**Claude Code is exempt from `backend_telemetry`** — its hooks are core to
how overcode supervises Claude agents at all, and (like codex) they leave no
on-disk footprint to opt out of, so the config knob is silently ignored for
it (`config.get_backend_telemetry_enabled` always returns `True` for
`claude-code`).

With a backend's telemetry off, `prepare_launch()` writes nothing and
`build_command()` omits that backend's hook/telemetry argv entirely — codex
skips all eight `-c 'hooks.<Event>=...'` overrides and
`--dangerously-bypass-hook-trust`; opencode and opencode2 skip the plugin
install; grok skips the hooks-file install. Nothing else changes:
per-session status detection (`status_detector_factory.py`) already falls
back to pane polling automatically whenever an agent has no fresh hook
state, which is exactly the condition telemetry-off produces — the same path
an opencode agent already takes if its plugin install failed for some other
reason.

`overcode doctor` knows the difference between "broken" and "opted out": an
agent on a backend whose telemetry is configured off reads as
`telemetry-disabled` (dim, informational) rather than `missing-settings`
(red, implies a broken launch), and `overcode doctor --fix` does not try to
"fix" it by restarting.

Already have a footprint installed and want it gone? Turning the config knob
off does **not** retroactively remove an existing file — pair it with:

```bash
overcode hooks uninstall-backend opencode --dir ~/code/myproject
overcode hooks uninstall-backend opencode2 --dir ~/code/myproject
overcode hooks uninstall-backend grok
overcode hooks uninstall-backend codex        # nothing installed on disk for this backend
overcode hooks uninstall-backend claude-code  # nothing installed on disk for this backend
```

`--dir` is required for opencode and opencode2 (their plugins are
project-scoped); grok's hooks file is global, so no `--dir` is needed.
Every removal checks for overcode's own marker first
(`OVERCODE-PLUGIN-MARKER` / `OVERCODE-HOOKS-MARKER`)
and refuses to touch a file you've since edited yourself. opencode2's
uninstall deletes its three plugin files (`index.js`, `tui.js`,
`overcode-telemetry-core.mjs`) and then removes the
`overcode-telemetry-v2/` directory only if nothing of yours is left in
it.

---

## Status detection (polling fallback)

When the plugin is absent, status comes from **pane polling** — overcode
reads the rendered TUI. The pattern set lives in
`src/overcode/backends/opencode.py` (`OPENCODE_PATTERNS`) and is grounded in
a committed corpus of real captures at
`tests/fixtures_opencode_panes/`, replayed by
`tests/unit/test_status_detector_opencode.py`.

The signals that matter:

| overcode status | opencode chrome |
|---|---|
| `running` | `esc interrupt` (or `esc again to interrupt`) in the bottom bar, plus an animating `⬝ / ■` spinner |
| `waiting_user` (permission) | `△ Permission required` box with `Allow once / Allow always / Reject` |
| `waiting_user` (idle) | input box `┃` gutter with no interrupt hint; hint bar reads `tab agents  ctrl+p commands` |
| `terminated` | shell prompt, none of the above |

Known rough edges, honestly:

- **Errors read as `waiting_user`, not `error`.** opencode renders provider
  failures as plain prose in a red-bordered box using the same `┃` gutter as
  everything else, and overcode strips ANSI before matching — the colour is
  the only structural signal and it is gone by then. A short list of known
  message texts (`Incorrect API key provided`, `ECONNREFUSED`, …) is matched,
  but the general case degrades to "stopped, needs you".
- **The pristine banner screen reports a vague activity string.** On a fresh
  launch opencode centres its input box with blank filler beneath, so the
  bottom-of-pane slice the detector reads contains only the tip line and the
  info bar. The *status* is right (`waiting_user`); the one-line activity
  text is just less useful until the first turn.
- **Finished tool calls are not treated as work.** `→ Read README.md` and
  `✱ Glob "*"` stay on screen after a turn ends, so matching them would
  report a settled agent as running. Tool-execution detection is therefore
  disabled for opencode; `esc interrupt` covers the in-flight case.
- **UNVERIFIED: thinking/reasoning chrome.** No reasoning-capable model was
  driven during corpus capture, so the thinking markers are empty rather
  than guessed.
- **Interrupts are detected from a status-pill suffix.** Pressing Escape
  twice mid-generation rewrites the assistant turn's footer from
  `▣  Build · GPT-4o mini` to `▣  Build · GPT-4o mini · interrupted`, and
  leaves it there. `· interrupted` is what the hook detector matches to
  downgrade a stuck `running` to `waiting_user`; the busy hint
  (`esc again to interrupt`) never contains it. Captured live in Phase 6 —
  see `tests/fixtures_opencode_panes/interrupted.txt`.

---

## codex: hooks-grade status, pane polling as fallback

As of Phase 2, a codex agent whose hook injection fired gets the same
hooks-grade status Claude Code and opencode get — including the
`waiting_approval` distinction pane polling cannot make. Per-session
dispatch (`status_detector_factory.py`) picks hooks mode automatically once
`hook_state.json` exists and is fresh; nothing to configure. **Pane
polling is still the fallback** for the gap between process start and the
first hook firing, and for a codex agent whose hook injection was stripped
out of its argv some other way (a manual relaunch outside overcode, for
instance). The pattern set lives in `src/overcode/backends/codex.py`
(`CODEX_PATTERNS`), grounded in a committed corpus of real Codex CLI
v0.150.1 captures at `tests/fixtures_codex_panes/`, replayed by
`tests/unit/test_status_detector_codex.py`.

The polling-mode signals that matter:

| overcode status | codex chrome |
|---|---|
| `running` | `esc to interrupt` in the `• Working (Ns • esc to interrupt)` spinner line |
| `waiting_user` (permission) | `Would you like to run the following command?` / `Yes, proceed` / `Press enter to confirm or esc to cancel` |
| `waiting_user` (idle) | `› Ask Codex to do anything` placeholder — codex never draws a bare prompt glyph, so idle detection matches this literal placeholder text rather than an empty gutter |
| `terminated` | shell prompt, none of the above |

Known rough edges of the **polling fallback**, honestly (hooks mode does not
have these — permission dialogs distinguish `waiting_approval` there):

- **No `waiting_approval` under polling.** Permission dialogs read as
  `waiting_user`, identically to an idle prompt, when a codex agent is
  running on the polling fallback rather than hooks. The `overcode send
  <name> approve` gesture still works either way.
- **Bad-model errors read as `waiting_user`, not `error`.** codex recovers a
  turn-level failure (e.g. an unsupported model id) on its own, settling
  right back at the ready prompt in the same frame it shows the error JSON —
  see `tests/fixtures_codex_panes/error_bad_model.txt`. Matching the error
  text would misreport a settled agent as stuck.
- **Finished tool/status lines are not treated as work.** `• Ran curl ...`
  and `■ Conversation interrupted ...` stay on screen after they happen, so
  tool-execution detection is disabled the same way it is for opencode; the
  spinner's `esc to interrupt` covers the in-flight case.
- **UNVERIFIED: thinking/reasoning chrome and the slash-command menu.**
  Neither was captured in the Phase 0 corpus, so their pattern fields are
  left empty rather than guessed.
- **`C-c` kills codex instantly, no confirmation** — the same lesson opencode
  taught, repeating on a second backend. overcode never sends it; the safe
  interrupt is a single `Escape`.

---

## grok: hooks-grade status, pane polling as fallback

As of Phase 4, a grok agent whose global hooks file is installed and firing
gets the same hooks-grade status Claude Code, opencode and codex get —
including the `waiting_approval` distinction pane polling cannot make.
Per-session dispatch (`status_detector_factory.py`) picks hooks mode
automatically once `hook_state.json` exists and is fresh; nothing to
configure. **Pane polling is still the fallback** for the gap between
process start and the first hook firing, and for a grok agent whose global
hooks file was deleted or de-markered some other way. The pattern set lives
in `src/overcode/backends/grok.py` (`GROK_PATTERNS`), grounded in a
committed corpus of real Grok Build v1.0.5 captures at
`tests/fixtures_grok_panes/`, replayed by
`tests/unit/test_status_detector_grok.py`.

The polling-mode signals that matter:

| overcode status | grok chrome |
|---|---|
| `running` | `Esc:cancel` in the footer hint bar (`Shift+Tab:mode │ Esc:cancel │ Ctrl+x:shortcuts`) — the spinner line itself (`⠼ Waiting for response…`) is a secondary signal, since it can scroll out of the detector's trailing window on a longer turn, but the footer hint is fixed UI chrome and never does |
| `waiting_user` (permission) | `Yes, and don't ask again for anything` / `No, reject` / `1/3:select` — the dialog replaces the input box entirely |
| `waiting_user` (idle) | the input box's empty-input shape (`│ ❯` ... `│`) — matched as a shape, not a fixed string, since grok's box border width depends on the terminal and there's no bare prompt glyph the way Claude Code draws one |
| `terminated` | shell prompt, none of the above |

Known rough edges of the **polling fallback**, honestly (hooks mode does not
have these — permission dialogs distinguish `waiting_approval` there):

- **No `waiting_approval` under polling.** Same as codex: permission
  dialogs read as `waiting_user`. `overcode send <name> approve` still
  works — it sends grok's digit-2 gesture regardless of which status label
  got it there.
- **The input box has no fixed-width idle marker.** Unlike codex's single
  literal placeholder string ("Ask Codex to do anything"), grok's box
  border is drawn at the terminal's width, so grok's `ready_line_pattern` matches
  the *shape* of an empty input line (`│ ❯` with only whitespace between the
  glyph and the closing border) rather than one fixed string. The same
  constraint means `prompt_ready_chars()` — used once, right after launch,
  to know when it's safe to send the first prompt — can't use the box
  either; it uses the one width-invariant string actually captured live: the
  right-aligned `[stable]` release-channel tag that appears alone on a
  fresh, pre-interaction launch. If a different channel ever renders a
  different tag there, this degrades to the launcher's existing
  30-second-timeout-then-send-anyway fallback, not a crash.
- **Headless bad-model errors read as `waiting_user`, with the raw error
  text as the activity string — not `terminated`.** `error_bad_model.txt`
  was captured from a *headless* (`-p`) run, not the interactive TUI —
  Phase 0 found the interactive TUI silently swallows a bad `--model` id
  instead of erroring, so there is no live TUI error chrome to key a
  pattern on. The headless error text itself doesn't match any grok-
  specific or shell-prompt pattern, so the detector's default phase reports
  `waiting_user` with the cleaned error line as the activity — a documented
  correction to this corpus's own README, which had annotated the fixture
  "terminated" before the detector's actual phase ordering was traced
  through by hand (see `tests/unit/test_status_detector_grok.py`'s
  `test_error_bad_model_reads_as_waiting_user_not_terminated`).
- **Finished tool/status lines are not treated as work.** `◆ Thought for
  Ns` and `◆ Run ...` stay on screen after they happen, so tool-execution
  detection is disabled the same way it is for opencode/codex; the footer
  hint's `Esc:cancel` covers the in-flight case.
- **UNVERIFIED: thinking/reasoning chrome.** No reasoning-capable model
  rendered visible "still thinking" chrome during Phase 0 corpus capture —
  the `◆ Thought for Ns` line is a settled summary, not a live spinner.
- **Bare `C-c` is safe on grok** — the opposite of codex/opencode. overcode
  still prefers `/quit` (after a settling `Escape`) over sending `C-c`
  directly, per Appendix B's recommendation, for consistency with the other
  three backends' graceful-exit shape.

---

## hermes: hooks-grade status, pane polling as fallback

A hermes agent whose plugin is installed and enabled gets the same
hooks-grade status the others get, including `waiting_approval` (verified
live: the daemon flipped to `waiting_approval` on the dialog and back to
`waiting_user` after `overcode send <name> approve`). **Pane polling is
still the fallback** for the gap before the first hook, for a
`--safe-mode`/`--ignore-user-config` launch (both disable plugins), and for
an install whose `plugins.enabled` never got the entry. The pattern set is
`HERMES_PATTERNS` in `src/overcode/backends/hermes.py`, grounded in a
committed corpus of real Hermes v0.21.3 classic-CLI captures at
`tests/fixtures_hermes_panes/`, replayed by
`tests/unit/test_status_detector_hermes.py`.

The polling-mode signals that matter:

| overcode status | hermes chrome |
|---|---|
| `running` | the input line becomes `☤ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel` for the whole turn — the kaomoji spinner above it (`(◔_◔) formulating...`) rotates face and verb and is only a secondary hint |
| `waiting_user` (permission) | `⚠️  Dangerous Command` / `1. Allow once` / `Enter to confirm` — the boxed dialog with a `⚠ ❯` input line; the `/new` confirmation box shares the `Enter to confirm` chrome and is a human's turn too |
| `waiting_user` (idle) | an input line reading `❯ <placeholder>` — the glyph is **never** drawn bare; the placeholder ("Draft a reply to the last email in my inbox", …) rotates |
| `terminated` | the `Resume this session with: hermes --resume <id>` hint, then the shell prompt |

Known rough edges of the **polling fallback**, honestly:

- **No `waiting_approval` under polling.** Same as codex/grok: the dialog
  reads as `waiting_user`; `overcode send <name> approve` still works.
- **The status bar ticks while idle.** ` ☤ gpt-5-mini │ … │ ⏲ 6s │ ✓ 3s`
  changes every second, so `☤ ` is filtered from the content hash; the
  approval dialog's `(298s)` countdown ticks too, which is why permission
  detection runs before the content-changed phase.
- **Model refusals look like idle.** During capture the model twice
  declined an `rm -rf` on its own judgement and asked for confirmation in
  prose — that is `waiting_user` through the ordinary prompt path, not the
  permission path, and indistinguishable from any other question.
- **The Node TUI (`hermes --tui`) is not supported.** Every launch forces
  `--cli`; if you point `HERMES_COMMAND` at something that ignores that,
  status detection has no patterns for the alternate-screen TUI.
- **A single `C-c` is safe; two within two seconds force-exit.** The
  graceful-exit gesture is one `C-c` (settle any turn) then `/quit`; the
  supervisor skill text tells the meta-agent never to send two.

---

## Doctor checks

`overcode doctor` adds three opencode-specific checks, and only when the
fleet actually contains an opencode agent:

1. **Version range.** opencode ships every 2-3 days and overcode reads its
   on-screen chrome, so a version outside the tested range earns a warning.
   The range lives in `TESTED_OPENCODE_RANGE` in
   `src/overcode/backends/opencode.py` (currently `>=1.18.0, <2.0.0`).
2. **Autoupdate.** If `~/.config/opencode/opencode.json[c]` has
   `"autoupdate": true`, overcode warns — an unattended upgrade can move the
   TUI out from under the pattern set. Silent when there is no config or it
   doesn't mention the setting.
3. **Schema drift.** A renamed column in opencode's SQLite store blanks the
   token/cost columns; doctor names the missing columns rather than leaving
   you to guess.

Per-agent, the health verdict for an opencode session is "is there a live
`opencode` process under the pane, and is the telemetry plugin in its project
directory?". A missing plugin reports `missing-settings`, the same verdict
Claude Code gets when it is running without injected hooks.

codex gets two checks of its own, gated on the fleet containing a codex
agent:

1. **Version range.** codex ships even faster than opencode — multiple
   releases a week during Phase 0 verification. The range lives in
   `TESTED_CODEX_RANGE` in `src/overcode/backends/codex.py` (currently
   `>=0.148.0, <1.0.0`).
2. **Auto-update, unconditionally.** `codex features list` reports
   `in_app_updates stable true` (enabled by default) with no config toggle
   found to disable it during Phase 0 verification, so this warning is
   always surfaced rather than read from a config file that doesn't exist.
3. **Rollout JSONL schema drift.** A codex upgrade that renames a
   `token_count` usage field blanks the token/cost/context columns; doctor
   names the missing keys (checked against the most recently modified
   rollout file) rather than leaving you to guess.

Per-agent, the health verdict for a codex session checks argv for
`--dangerously-bypass-hook-trust` — present means hooks are injected and
reads `ok`; absent reports `missing-settings`, the same verdict Claude Code
gets when it is running without `--settings` and opencode gets when its
telemetry plugin is missing. `overcode restart` re-injects it.

grok gets two checks of its own, gated on the fleet containing a grok agent:

1. **Version range.** No fast release cadence was found in Phase 0 (unlike
   codex/opencode, `grok update --help` and `~/.grok/config.toml` show no
   auto-update toggle, and no background update chatter was observed during
   probing), but the guardrail still applies as the corpus ages. The range
   lives in `TESTED_GROK_RANGE` in `src/overcode/backends/grok.py`
   (currently `>=1.0.5, <2.0.0`).
2. **Missing or empty `~/.grok/auth.json`.** grok needs a SuperGrok or X
   Premium+ subscription and a `grok login` run once outside overcode — a
   binary that's installed but never logged in fails every launch with no
   overcode-side explanation otherwise. This check only fires once the
   version check itself succeeds (proof the binary runs at all), and names
   `grok login` explicitly.

3. **`updates.jsonl` schema drift.** A grok upgrade that renames a
   `turn_completed.usage` field blanks the token/cost/context columns;
   doctor names the missing keys (checked against the most recently
   modified session directory across the whole sessions root) rather than
   leaving you to guess.

hermes gets three checks of its own, gated on the fleet containing a hermes
agent:

1. **Version range.** Hermes ships from `main` with a rolling version and
   its classic-CLI chrome moved several times in the 0.2x line. The range
   lives in `TESTED_HERMES_RANGE` in `src/overcode/backends/hermes.py`
   (currently `>=0.21.0, <0.22.0`). No auto-update: Hermes's passive check
   only prints a notice, and `hermes update` is explicit.
2. **Plugin installed but not enabled.** Hermes silently skips a plugin
   that isn't in `plugins.enabled`; doctor names the `hermes plugins
   enable overcode --no-allow-tool-override` command.
3. **No model provider configured.** A launch would open Hermes's setup
   wizard; doctor names `hermes model` (or the `hermes config set` pair)
   instead.
4. **`state.db` schema drift**, as for opencode: a renamed column blanks
   the token/context columns and doctor names it.

Per-agent, the health verdict for a hermes session is the two-pass shape:
a live process under the pane reads `ok` on the first pass — found by the
`hermes-agent/hermes` argv marker, since the pane actually runs Hermes's
venv `python` and no `hermes` basename survives past its shim — then
`refine_health_verdict` checks the plugin directory carries the marker
**and** `plugins.enabled` lists it. Either missing reports
`missing-settings`; `overcode restart` reinstalls and re-enables.

Per-agent, the health verdict for a grok session is a two-pass check, the
same shape opencode's plugin check takes: a live `grok` process under the
pane reads `ok` on the first pass (grok's own argv carries no telemetry
trace to inspect, unlike codex's `--dangerously-bypass-hook-trust`), then
`refine_health_verdict` looks for the global hooks file
(`~/.grok/hooks/overcode.json`) still carrying the `OVERCODE-HOOKS-MARKER`.
Missing or de-markered reports `missing-settings`, the same verdict Claude
Code gets when it is running without `--settings` and opencode gets when its
telemetry plugin is missing. `overcode restart` re-installs it.

opencode2 gets a preview-flavoured pair of checks of its own, gated on the
fleet containing an opencode2 agent:

1. **Preview build, not a tested range.** opencode2 is a rolling dev
   preview (`v0.0.0-dev-<build>`, no stable tags), so the doctor never
   claims a tested range the way it does for opencode/codex/grok — it
   flags the installed build as a dev preview and warns that pane chrome,
   the plugin API and the SQLite schema all move without notice.
2. **`session_v2`/`session_message` schema drift.** A renamed column in
   the v2 tables blanks the token/cost columns; doctor names the missing
   columns rather than leaving you to guess.

Per-agent, the health verdict for an opencode2 session takes the same shape
opencode's plugin check does: `refine_health_verdict` looks for the plugin
*subdirectory* (`.opencode/plugins/overcode-telemetry-v2/`) in the agent's
project directory. Missing reports `missing-settings` — status falls back to
pane polling. `overcode restart` re-installs it. The process match under the
pane accepts both `opencode2` (npm launcher) and `opencode` (what the curl
installer's `opencode2` wrapper execs) — without the second name a
curl-installed preview reported "no opencode2 process under pane" for a
perfectly healthy agent.

---

## Supervising an opencode, opencode2, codex, grok, or hermes agent

The supervisor's own meta-agent stays Claude Code, but its gestures are
backend-resolved:

```bash
overcode send <name> approve   # opencode: confirms "Allow once"; codex: confirms "Yes, proceed"; grok: digit "2" (Yes, proceed — not the default-selected always-approve option); hermes: "1" + Enter (Allow once)
overcode send <name> reject    # Escape — dismisses, abandoning the tool call (grok: digit "3", no Escape needed; hermes: "4" + Enter, Deny)
```

These are *gestures*, not keys: overcode asks the agent's backend which keys
its permission dialog wants. Prefer them over the raw `overcode send <name>
enter` / `escape`, which still exist and still send literal keys. Supervisor
context lines name a non-default backend (`Backend: opencode` /
`Backend: opencode2` / `Backend: codex` / `Backend: grok` / `Backend: hermes`) so the
supervisor knows not to send
Claude slash commands or Enter-based approval gestures at it — codex's
clear-conversation gesture is `/new`, not `/clear`, its graceful exit is
`/quit`, not `/exit`; grok's approve/reject gestures are bare digit keys
(`2`/`3`) with no Enter at all, and its default-selected dialog option is
*always-approve*, not a one-time approval — sending a bare Enter at a grok
permission dialog would silently switch the session into always-approve
mode rather than approving just the one tool call. hermes's `/new` opens a
confirmation box of its own, so its clear-conversation gesture is `/new`
then `1`; and a second `C-c` within two seconds force-exits the process,
so the skill text says never to send two.

---

## Containers: the devcontainer wrapper

`--wrapper devcontainer` works for the five container-verified backends
(Claude Code, opencode, codex, grok, and hermes); opencode2 in a container is
untested. The launcher exports
`OVERCODE_BACKEND` into the wrapper's environment for any non-default
backend (Claude Code leaves it unset, so the wrapper's behaviour there is
byte-for-byte what it was before), and the wrapper keys its install step off
it:

| `OVERCODE_BACKEND` | installs | `overcode hooks install` |
|---|---|---|
| unset / `claude-code` | `npm i -g @anthropic-ai/claude-code` | yes |
| `opencode` | `npm i -g opencode-ai@latest` | skipped — no settings.json hook protocol |
| `codex` | `npm i -g @openai/codex` | skipped — hooks are per-launch `-c hooks...` argv, not a settings file |
| `grok` | `curl -fsSL https://x.ai/cli/install.sh \| bash` (no npm package) | skipped — hooks are the global `~/.grok/hooks/overcode.json` file |
| `hermes` | `curl -fsSL https://hermes-agent.nousresearch.com/install.sh \| bash` (no npm package) | skipped — telemetry is the global `$HERMES_HOME/plugins/overcode/` plugin |

The hooks-install guard is now an equality on the one backend that has a
settings.json hook protocol (`claude-code`), and the two curl installers
share one pipe reading a per-backend `AGENT_INSTALL_URL` — a sixth backend
adds a case arm, not an exclusion.

opencode's and codex's telemetry reach the host without any extra mount:
opencode's plugin is staged into the project directory, which is
bind-mounted as `/workspace`; codex's hooks are injected via argv on every
launch, same as outside a container. grok's global hooks file
(`~/.grok/hooks/overcode.json`) is written to the *host's* home directory by
`GrokBackend.prepare_launch()`, not inside the container — it has no effect
on a grok process running inside the container's own filesystem unless you
mount it in yourself. All backends' hook-state exchange directory is already
mounted at `/overcode-state`. Provider credentials present in your shell
(`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`,
`GEMINI_API_KEY`, `XAI_API_KEY`) are forwarded into the container.

**hermes inside a container is install-only and unverified.** Like grok's
hooks file, hermes's plugin lives under the *host's* `$HERMES_HOME`, so a
Hermes running inside the container sees neither the plugin nor the host's
provider configuration unless you mount `~/.hermes` in yourself; Nous's
installer also provisions its own Python and Node under that directory, so
the install step itself is heavier than the others. No live docker build
was run for this pass.

**grok's container auth story is unverified, not confirmed unsupported.**
Unlike codex/opencode's API-key-friendly auth, grok's normal path is a
SuperGrok/X Premium+ subscription login that writes `~/.grok/auth.json` on
the host. `XAI_API_KEY` is forwarded if set, but whether grok's interactive
browser login flow even works from inside a container's tmux pane has not
been tested with a live docker build (out of scope for this pass — see
[wrappers.md](wrappers.md)). If you need grok to skip that login, mount your host
`~/.grok` into the container at the same path yourself; the wrapper does not
do this automatically, and doing so also would not install the global hooks
file (which the host-side launch already staged at `~/.grok/hooks/` on the
host, not the container).

---

## Mixed fleets across machines

Sisters publish each agent's backend **and** its serialized capability list
in `SessionDaemonState` (`backend`, `backend_capabilities`), which rides the
existing raw daemon-state passthrough. A TUI therefore gates remote actions
on what the *remote* backend can do — including backends the local build has
never heard of — and grays out, for example, fork on a backend without it.

A sister running a version older than this reports neither field. Those
agents are read as `claude-code` with the full capability set, which is what
they effectively were.

---

## Naming

The launch flag for passing raw CLI arguments through is `--backend-arg`.
`--claude-arg` is still accepted as a hidden deprecated alias.

Internally the Claude-flavoured names were renamed in Phase 6 — `ClaudeLauncher` →
`AgentLauncher`, `Session.claude_session_ids` → `agent_session_ids`,
`Session.active_claude_session_id` → `active_agent_session_id`,
`Session.extra_claude_args` → `extra_cli_args`, `Session.claude_agent` →
`agent_persona`, `ClaudeNotFoundError` → `AgentCliNotFoundError`,
`ClaudeSessionStats` → `AgentSessionStats`. The old Python names were
aliases until 0.6.0, which removed them. Persisted `sessions.json` is still
read under both key sets, so state files from older releases load. Deliberately *not* renamed: hook-state file keys, `OVERCODE_*` env vars,
`CLAUDE_COMMAND` (the mock-harness contract), supervisor-daemon internals, and
web API response keys.

---

## Adding another backend

Implement the `AgentBackend` protocol in `src/overcode/backends/base.py`,
register it in `src/overcode/backends/__init__.py`, and supply a
`StatusPatterns` instance built from a captured pane corpus. Declare only
the capabilities you actually support — every gated feature degrades to a
dash or a clean "backend X does not support fork" rather than a crash. The
codex backend (`src/overcode/backends/codex.py`) is worth reading alongside
opencode's for a second telemetry-injection shape: it started with only
`RESUME` and `FORK` declared (Phase 1) and added `HOOK_EVENTS` +
`TRANSCRIPT_STATS` once its hook injection and `codex_stats.py` landed
(Phase 2) — a capability set is a launch-time floor, not a permanent one.
The grok backend (`src/overcode/backends/grok.py`) is a third data point on
the same pattern, from the opposite direction: it started (Phase 3) with
`SESSION_ID_PRESCRIPTION` and `PERMISSION_INJECTION` declared *alongside*
`RESUME`/`FORK` — both are launch-flag-shaped for grok, so there was no
reason to defer them the way codex deferred its (flag-shaped)
`HOOK_EVENTS` — while still deferring `HOOK_EVENTS`/`TRANSCRIPT_STATS` to
Phase 4, exactly the axis codex's Phase 1→2 split was on. Declare whatever a
phase actually verified, in whatever order the underlying CLI's own launch
grammar makes cheap.

The hermes backend (`src/overcode/backends/hermes.py`, design write-up in
`docs/design/agent-backend-hermes.md`) is the fourth data point and the
one that exercised the seam's optional hooks: `process_argv_markers` (a
CLI that runs under an interpreter whose basename isn't distinctive),
`prompt_ready_line` (an idle prompt that is never drawn bare),
`uninstall_telemetry` and `doctor_findings` (so `overcode hooks
uninstall-backend` and `overcode doctor` dispatch to the adapter instead
of growing another `if backend == …` branch each). Its telemetry is also
the second proof that the *adapter side* is the right place for a hook
dialect: like opencode's JavaScript plugin, the bundled Hermes plugin
emits Claude-vocabulary payloads, so `hook_handler` still knows exactly
two dialects. Reach for that shape before teaching `hook_handler` a new
one — grok's in-handler translation was forced by shell-command hooks that
have nowhere else to run.

---

## How each backend is tested

Four tiers, cheapest first. The first two run on every backend with no
credentials; the third is the one that catches what the mocks cannot.

| Tier | What runs | Proves | Where | Cost |
|---|---|---|---|---|
| Unit + corpus replay | adapter argv/keys/capabilities; the backend's `StatusPatterns` replayed over its captured pane corpus (`tests/fixtures_<backend>_panes/`); stats readers over synthetic stores; the telemetry plugin/hook translators | the grammar overcode *thinks* the CLI has | `tests/unit/test_backend_<b>.py`, `test_status_detector_<b>.py`, `test_<b>_stats.py`, `test_<b>_plugin.py` / `test_<b>_hooks.py` | default `pytest` |
| Mock e2e matrix | `overcode launch -B <b>` against `tests/mock_<b>.py` (chrome copied from the corpus) in a real tmux: launch, status flip, permission dialog + the backend-resolved `approve`/`reject` gestures, restart, kill | the CLI, launcher, dispatcher and gestures agree with each other, per backend | `tests/e2e/test_backend_matrix.py` (opencode, codex, grok, hermes), `tests/e2e/test_opencode2_backend.py` | `make test-matrix` (~2 min, no keys) |
| Live smoke | the same flow against the **real** installed CLI: one plain turn (hook state must appear and settle), one tool call that must ask (hook `PermissionRequest`, polling `Permission:` activity, daemon `waiting_approval`, then `approve`), the stats reader over the real store, `overcode doctor` ok | today's binary still speaks the grammar; the install's process name, version string, config keys, startup dialogs | `tests/e2e/test_live_backends.py` | opt-in, ~1 ¢ per backend |
| Container real-LLM | real Claude Code inside docker, scheduled | the Claude path end to end in a clean image | `tests/container/real_llm/` | `make e2e-real` |

For opencode there is a fifth artefact between the corpus and the live
tiers: **event-stream replay**. `tests/fixtures_opencode_events/` holds
verbatim plugin-hook traffic from eleven live v1.18.29 scenarios (tool
calls, both permission answers, a sub-agent with and without its own
permission ask, an interrupt, a provider error, `/new`, a queued prompt,
a resumed session); `tests/unit/test_opencode_plugin_replay.py` feeds each
through the real plugin and checks every publish against the oracle in
`tests/opencode_oracle.py`, and `tests/unit/test_opencode_event_grammar.py`
does the same for 400 streams generated from a grammar of that vocabulary.
`tests/e2e/test_live_opencode_states.py` (`OVERCODE_LIVE_BACKENDS=opencode`)
walks the same scenarios against the installed CLI with a spy plugin
recording, so a new opencode build is checked against the oracle and the
daemon's verdicts at every settle point, including *terminated* after
`/exit`.

The corpora are snapshots of one build each (the version is in every
corpus README), so the first two tiers can stay green while a CLI release
changes its chrome. The live tier is what notices — it found the curl
installer's `opencode` process name and the doubled version prefix for
opencode2, the `permissions` config key, hermes's live-system guard and
codex's update prompt, none of which any mock could have shown.

### Running the live tier

```bash
# name the backends whose CLI *and* credentials this machine has
OVERCODE_LIVE_BACKENDS=opencode,codex,hermes make test-live
OVERCODE_LIVE_BACKENDS=all make test-live

# a binary that is not on PATH (e.g. an npm scratch install of opencode2)
OVERCODE_LIVE_BACKENDS=opencode2 \
OVERCODE_LIVE_OPENCODE2_COMMAND=~/scratch/node_modules/.bin/opencode2 make test-live

# a different cheap model
OVERCODE_LIVE_OPENCODE_MODEL=openai/gpt-4o-mini make test-live
```

Backends that are not requested, not installed, or have no credential
signal are *skipped* with the reason, never failed. Prerequisites per
backend: `claude-code` a Keychain/OAuth login (`claude auth status`) or
`ANTHROPIC_API_KEY`; `opencode`/`opencode2` `OPENAI_API_KEY` (the test
writes a project `opencode.json` selecting `openai/gpt-4o-mini` and an
ask-before-shell rule — v1 `permission` grammar for opencode, v2
`permissions` for opencode2); `codex` its own login (`codex login status`);
`grok` a signed-in `~/.grok/auth.json` — an expired login shows the
device-code sign-in screen instead of the banner and the test fails
there, so sign in first; `hermes` a configured provider in
`~/.hermes/config.yaml`, plus `approvals.mode: manual` if you want the
permission step (otherwise that one step is marked xfail and the rest
runs).

Two things the tier does deliberately: it launches with `--prompt`, which
is the only launch path that dismisses a backend's startup dialogs (codex's
and Claude's trust prompt in a fresh directory, codex's "Update available"
prompt), and for hermes it sets `HERMES_STATE_DB_GUARD_BYPASS=1`, hermes's
own escape hatch for child processes of a pytest run — its guard checks
process ancestry, so without it the real `state.db` is never written and
the stats reader finds nothing.

What it leaves behind is exactly what a real launch leaves: the
opencode/opencode2 telemetry plugin under the temp project (deleted with
it), grok's global hooks file, hermes's global plugin, codex's trust entry
for the temp directory. `overcode hooks uninstall-backend <b>` removes the
global ones.
