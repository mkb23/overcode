# Experiment billing: agents' spend plus everything they spend outside it

Status: phase A merged (2026-12-02). Phase A.1 increment 1 (a
self-contained, daemon-supervised gateway with file secrets and a chained
upstream; OpenAI format) on branch `billing-a1`: §2a. Phase B (weft tasks)
is a proposal: see the last section.
How-to for users: [../experiment-billing.md](../experiment-billing.md).

The owner asked to measure the full cost of an experiment. That is the tokens its
agents spend *and* everything they spend outside their conversations:
eval and sim runs calling LLM APIs, rented GPUs, storage. That spend should
count against overcode's budgets and show in its columns.

## Decisions (owner, 2026-11-25 to 12-02)

1. **Billing codes stay coarse.** Dozens of agents share one over time
   (hundreds in all). An experiment is **not** a billing code; experiment
   accounting is a weft concern (phase B).
2. **One ledger, three roll-ups.** Every spend row carries its agent (and so
   its tree), its billing code, its weft task (phase B) and its kind (own or
   external). It rolls up three ways:
   - **per billing code**, for accounting, with external spend in its own
     columns. There are no per-code limits;
   - **per agent tree**, for **enforcement**: a budget at any level caps the
     own + external spend of everything below it;
   - **per weft task** (phase B).
3. **No weft task budgets yet.** Spend with no claim on the agent or any
   ancestor is *unattributed* (shown as such per code). overcode will be the
   only writer onto weft. The gateway's usage records carry an optional
   `task`, so the gateway can write it later.
4. **The skill teaches token handover; hooks do not rewrite commands.**
   - Every agent's own token is in its env as the **default**. Anything that
     forgets the handover is still billed to the agent, its tree and its
     budget.
   - **Subagents** get a sub-token each (`overcode spend token --sub`), put
     in their prompt.
   - **Unanchored processes** (cron, nohup, ssh, containers, CI) are handed
     the token explicitly (`overcode spend env`). Without it the gateway
     refuses them: a forgotten handover is an error, never uncounted spend.
5. **A subagent that forgets its token** lands on the agent row as
   *direct* spend. The hover splits subagents vs direct, with a "probably
   <subagent>" hint from timing. It is never invisible.
6. **EXT columns** on agent and subagent rows.
7. **Use it locally now**: a gateway in front of the owner's own `OPENAI_API_KEY`.
8. **Miscellaneous spend from the CLI**: rentals and invoices are recorded
   idempotently by `overcode spend record`, with categories. A cron job
   records one period at a time, and the command exits non-zero once the
   tree is over budget.
9. **Expand EXT by category** in the column configurator.

## 1. The ledger: one set of rows, three roll-ups

Agents' own spend is unchanged: cumulative rows per agent segment, from
transcripts (`ledger.py`). External spend is recorded as **runs**, which
are ledger pseudo-agents (`sid` `ext:<run>`, `parent` the agent, `external:
true`, always `final`, cumulative). Each run adds its delta to its
cumulative, and a newer closing row replaces the older one in the fold, so
a run is counted once.

| run | what | category |
|---|---|---|
| `gw-<agent>` | the agent's own gateway token (*direct*) | llm |
| `gw-<agent>.<sub>` | one sub-token: a subagent's evals | llm |
| `gw-unattributed` | a token that does not verify, billed to `billing.default_code` | llm |
| `<resource>@<payer>` | a rental, one run per resource and payer | as recorded |
| `<uuid>` / `--run` | any other record | as recorded |

Rows carry `category` (llm, compute, storage, other, or an agent's own
word; older rows read as llm) and a `source` (gateway event id, `task`,
`resource`, `period`, `note`).

Roll-ups:

- **Per code** (`ledger.totals()` / `report()`): `cost`, plus `ext_cost`,
  `ext_tokens`, `runs` and `ext_by` (by category). `overcode billing` shows
  own vs external and one column per category.
- **Per agent** (`SessionStats`, written in the same sessions transaction
  as the rows): `external_cost_usd`, `external_by_category`,
  `external_by_sub` (`{sub: {category: usd}}`), `external_direct_usd`,
  `external_direct_times` (minute buckets, for the hint) and
  `external_gateway_usd` (the part the gateway metered).
- **Per tree**: *charged cost* = own + external (`budget_gate.charged_cost`).
  The prompt gate, `budget_exceeded`, SUB$, reclaim and `budget show` all
  use it.

Exactly once (unchanged from the first increment): `record_batch` saves the
run state and the gateway cursor first (flagged `unrowed`), then the rows,
then clears the flag. The next batch heals a crash between the two. One sync
runs at a time (`.gateway_sync.lock`).

## 2. The gateway contract

```
 overcode (daemon, CLI)                         gateway (overcode gateway serve,
 ┌───────────────────────┐   PUT /allowances      or a corp one with the same API)
 │ gateway.sync          │ ─────────────────────▶ ┌──────────────────────┐   ┌────────┐
 │  every sync_seconds   │ ◀───────────────────── │ auth by token        │──▶│ OpenAI │
 │                       │   GET /usage?after=    │ meter usage, refuse  │   └────────┘
 │ agents / jobs:        │                        │ over-limit (429)     │
 │  OPENAI_BASE_URL=gw   │ ── eval traffic ─────▶ │ usage.jsonl (cursor) │
 │  OPENAI_API_KEY=ocg_… │    Bearer ocg_…        └──────────────────────┘
 └───────────────────────┘
```

Both admin calls carry `Authorization: Bearer <admin key>` (since A.1 the
file `~/.overcode/secrets/gateway-admin`, or `admin_key_file`, or the env
var `admin_key_env` when set). overcode
calls the gateway and the gateway never calls overcode, so NAT or a VPN
doesn't matter.

**`PUT /allowances`**, each sync, carries every live agent:

```json
{"agents": [{"token": "ocg_<id>.<mac>", "agent_id": "…", "agent_name": "exp1-lead",
             "parent_id": null, "code_id": "c_…", "code_name": "exp1",
             "subs": [{"sub": "sweep", "token": "ocg_<id>.sweep.<mac>"}],
             "limit_usd": 7.0, "metered_usd": 2.5}]}
```

- A token absent from the last push is unknown and refused (**401**). That
  revokes finished agents.
- **Sub-tokens are listed under their agent** (the alternative was prefix
  matching). The gateway needs no secret and accepts exactly the tokens
  overcode issued. All of an agent's tokens draw on its one `limit_usd`. A
  new sub-token is pushed at once (`spend token --sub`), not at the next
  sync.
- `limit_usd` is **cumulative**, as the gateway counts:
  `external_gateway_usd + room` (see §4); `null` means no budget at or above
  the agent. `metered_usd` is overcode's view of the gateway's metering
  (`external_gateway_usd`). The gateway enforces against
  `max(its own running total, metered_usd)`, so between syncs its own
  total keeps it tight.
- Over the limit: **429** with
  `{"error": {"type": "overcode_budget_exceeded", "agent_id", "agent_name",
  "limit_usd", "metered_usd", "message"}}`. SDKs surface 429 and back off;
  a 402 would be retried for ever by some.

**`GET /usage?after=<cursor>&limit=<n>`** returns events after a cursor:

```json
{"events": [{"id": 81, "t": "2026-12-02T18:01:02Z", "token": "ocg_…",
             "model": "gpt-4o-mini-2024-07-18", "provider": "openai",
             "input_tokens": 1200, "output_tokens": 300,
             "cache_creation_input_tokens": 0, "cache_read_input_tokens": 200,
             "task": "wft-42"}],
 "next": 81, "more": false}
```

- `next` is an opaque monotonic cursor; overcode reads up to 50 pages a sync.
- `cost_usd` is optional. The local gateway leaves it out, so overcode
  prices the tokens through `pricing.py` (the single source) at `provider`.
  A corp gateway that knows negotiated prices may send it
  (`priced: reported`).
- `task` comes from an `X-Overcode-Task` request header (phase B).
- OpenAI names (`prompt_tokens`…) are accepted too.

### The local gateway (`gateway_server.py`)

- Stdlib `ThreadingHTTPServer`; binds 127.0.0.1 by default.
- Proxies `/v1/*` to the configured upstream (§2a), replacing the token
  with the upstream's own auth. It never logs headers, the key or tokens.
- Meters chat completions, responses and embeddings from `usage`, including
  streams. A streamed chat completion gets
  `stream_options.include_usage=true`, and the extra usage chunk is passed
  on only when the client asked for it. The Responses API's
  `response.completed` event carries the usage. Cached prompt tokens become
  `cache_read_input_tokens`.
- If a client leaves mid-stream, the gateway keeps reading the stream (up to
  the timeout) for its usage, because the provider bills it.
- Request bodies are capped at 32 MB. Upstream errors are passed on and not
  metered. An unreachable upstream returns 502.
- `usage.jsonl` (append-only, fsync'd, ids 1, 2, …) and `allowances.json`
  live in its state dir and survive restarts. A torn last line is cut on
  load. Running totals are rebuilt from the log, priced at `pricing.py`
  rates for enforcement only.

## 2a. Phase A.1: the self-contained gateway (increment 1)

Decisions (owner, 2026-12-02): no macOS Keychain, everything works on a
headless Ubuntu devcontainer; overcode's gateway is always the **first hop**
(meter + budget), its upstream a configurable next hop; both API formats
(OpenAI now; Anthropic in increment 2, direct Bedrock in 3, attribution
headers, reported cost and `gateway login` in 4).

```
 agents, evals, cron ──ocg_ token──▶ overcode gateway ──upstream auth──▶ OpenAI           (home)
   (OPENAI_BASE_URL =                 (first hop:        none|bearer|    corp AIGW ──▶ …  (work)
    advertise_url/v1)                  meter, 429,        header, CA,
                                       strip token)       proxies
                                            ▲  PUT /allowances, GET /usage
                                     monitor daemon (supervises it)
```

- **Secrets** (`secrets_store.py`): `~/.overcode/secrets/` (0700, files 0600,
  atomic writes) under `OVERCODE_DIR`. `gateway-admin` is generated on first
  use by whichever of the daemon, the CLI or the gateway needs it first
  (exclusive create: they agree). `gateway-upstream` is imported once by
  `setup --key-from-env`. Any secret can come from a mounted file instead
  (`upstream.key_file`, `admin_key_file`), read on each start and never
  copied; `*_env` names still work. Upstream key order: file, store, env
  (an explicit import beats an ambient `OPENAI_API_KEY`). Admin key order:
  file, then a variable only when `admin_key_env` is configured (a remote,
  phase A config defaults to `OVERCODE_GATEWAY_KEY`), then the store. A
  local gateway ignores a stray `OVERCODE_GATEWAY_KEY` (phase A put one in
  tmux's global env): the daemon and a gateway started from a clean shell
  would disagree. Errors name
  paths and variables, never values. `overcode doctor` flags loose modes.
- **Config** (`config.get_gateway_config`): `billing.gateway: local` is a
  mapping with every default: port 8787, bind 127.0.0.1,
  `url`/`advertise_url` `http://127.0.0.1:8787`, env
  `OPENAI_BASE_URL={url}/v1` + `OPENAI_API_KEY={token}` (`{url}` is
  `advertise_url`), upstream `https://api.openai.com` with `auth: bearer`.
  A block with `url` or `env` and no `mode` is `remote` (phase A configs;
  overcode starts nothing). Bad values warn and fall back; never raise.
- **Upstream** (`gateway_server.Upstream`): the request path is appended to
  `url` (a `url` ending `/v1` is not doubled). The caller's `Authorization`
  and `x-api-key` are always stripped; `none` sends no credential, `bearer`
  and `header` send the key; static `headers` are added. TLS trusts the
  system roots plus `ca_bundle` / `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE`.
  urllib's ProxyHandler gives `HTTPS_PROXY`/`NO_PROXY`. An upstream failure
  is a 502 and is remembered as `last_error` for `status`. The caller's
  token may be a bearer token or `x-api-key` (the Anthropic SDK's header,
  for increment 2).
- **Supervision** (`gateway_supervisor.py`, called from the daemon's
  housekeeping each tick): with `mode: local`, start
  `python -m overcode.gateway_server --supervised --parent-pid <daemon>`
  when nothing holds `gateway/serve.lock`; restart on exit (at once after a
  healthy minute, else 1 → 60 s backoff); restart on a config fingerprint
  change; stop with the daemon or when switched off. The gateway exits when
  its parent pid changes, so a SIGKILLed daemon takes it along. A gateway
  another daemon or a person runs is left alone; one `gateway setup`
  started (`supervised` in `serve.json`) is adopted. Exit 3 means "another
  gateway serves": adopt, not a failure. State in `gateway/supervisor.json`.
- **Setup / status** (`cli/gateway.py`): `setup` validates the flags (key
  file readable, env var set, CA bundle loads), rewrites only
  `billing.gateway` (`save_config` keeps every other top-level block and its
  comments; inside `billing`, other keys are kept), drops phase A's
  `url`/`admin_key_env`, picks a free port if 8787 is taken, writes the
  secrets, restarts the gateway and calls `/overcode/check` (an admin
  endpoint: `GET /v1/models` upstream with its auth). `status` reads
  `serve.json`, `supervisor.json` and the admin `/health` (pid, upstream,
  formats, agents, events, `allowances_at` = last sync, `last_error`).
- **`overcode spend run [--token|--sub|--agent] -- cmd`**: resolves the
  token (explicit, else `$OVERCODE_GATEWAY_TOKEN`, else the agent's; `--sub`
  issues and pushes a sub-token), sets `token_env` (every variable of
  `billing.gateway.env` plus the token) and `exec`s the command.
- **Containers**: `bind` + `advertise_url`; the devcontainer wrapper
  forwards `OPENAI_BASE_URL` and adds `host.docker.internal:host-gateway`.
- **Limitation**: an AIGW that adds credentials itself can be called
  directly; only traffic through overcode's gateway is metered.

## 3. Tokens

- An agent token is `ocg_<agent id>.<mac>`, with the MAC an HMAC-SHA256
  (128 bits) of the id. A sub-token is `ocg_<agent id>.<label>.<mac>`, with
  the MAC over `<id>/<label>` and the label `[a-z0-9][a-z0-9_-]{0,39}`.
  The secret is `ledger/.gateway_secret` (0600). overcode verifies tokens
  alone, with nothing stored per token. The same label gives the same
  token.
- Issued sub-tokens are kept in `ledger/gateway_subs.json` (per agent, the
  200 newest), so the push can list them. A sub-token is forgotten when its
  agent is no longer live.
- `billing.gateway.env` (`{token}`, `{agent_id}` substituted) goes on every
  agent's launch line and every `overcode bash` job an agent starts.
  `OVERCODE_GATEWAY_TOKEN` is always set: no agent CLI reads it.
- **`skip_backends`** (default `codex, opencode, opencode2, hermes, grok`):
  these backends get only `OVERCODE_GATEWAY_TOKEN`. Each reads `OPENAI_*`
  for its own conversations, so with the env their own traffic would reach
  the gateway on the agent's token and be counted twice (gateway +
  transcript). codex and opencode use `OPENAI_API_KEY`/`OPENAI_BASE_URL`;
  hermes's `openai-api` provider does (`hermes_cli/auth.py`); grok's binary
  reads `OPENAI_API_KEY` for its OpenAI provider. Claude Code reads
  `ANTHROPIC_*` and gets the full env. So does the shell backend.
- Linking a sub-token to a subagent (`swarm.py`, hook side): a `PreToolUse`
  on `Agent`/`Task` whose prompt holds a sub-token records `{label: call}`.
  The next `SubagentStart` within 120 s takes the oldest unlinked call's
  labels. The call's `PostToolUse` response (`agentId`, at once for
  background agents) confirms or corrects that. `swarm["subtokens"]`
  keeps the 100 newest.
- **Gotcha**: an interactive shell's rc that exports `OPENAI_API_KEY` puts
  the real key back over the token. That affects shell-backend rows and
  panes a person opens, not Claude Code's shell, which snapshots only PATH.
  The gateway refuses the real key (401), so the failure is loud and costs
  nothing.

## 4. Enforcement: budgets anywhere in the tree

Budgets are granted down the tree (`budget transfer`, `--budget` on
launch), so a budgeted agent's **tree budget** is its own budget plus its
descendants' budgets. Its **tree spend** is the charged spend of it and its
live descendants, plus what released children carried. Its **room** is
tree budget − tree spend. An agent's room is the least room over itself
and its budgeted ancestors (`gateway.tree_remaining`). That is
"(budget − subtree charged spend)" with grants counted once: a parent that
granted $4 of $10 to a child that spent it still has $6.

The allowance is `limit_usd = external_gateway_usd + max(0, room)`. Recorded
spend such as a rental reduces the room but is never added to the gateway's
count. The acceptance demo caught the first version doing that, which let
an over-budget child through. The prompt gate keeps stopping the agent's own
conversation (own budget, charged cost). The gateway stops eval traffic for
the whole tree. `spend record` exits 3 when the tree is spent.

The overshoot between syncs is bounded. The gateway's own running total
enforces between pushes; what it cannot see until the next push is the
agents' own conversations and recorded spend since the last one.

## 5. Miscellaneous spend: `overcode spend record`

- **Amount:** `--usd`, `--rate 2.40/h --period <start>/<duration|end>`
  (rate × period; ISO times, durations like `1h30m` or `PT1H`), or tokens
  priced at `--model`.
- **Category:** `--category` (a free word, lower-cased); the default is llm
  for tokens and other for a bare cost. `--resource` and `--note` are kept
  in the row's `source`.
- **Idempotent** on `--id`, or on `(payer, resource, period)` with the
  period in canonical UTC form. Keys are appended to
  `ledger/spend_keys.jsonl` and kept as long as the ledger, inside the
  ledger lock and after the run state: a crash can at worst record a retry
  again, never lose a record. A repeat answers `duplicate`, adds nothing
  and exits 0.
- **Payer:** the token's agent (`--token`, else `$OVERCODE_GATEWAY_TOKEN`; a
  sub-token bills that subagent), verified locally. `--agent` / `--code`
  win over the env token. Then the old env chain (`OVERCODE_BILL_TO`, a
  job's owner, `OVERCODE_SESSION_ID`). An archived agent's spend lands on
  the code it ended on.
- **Budget:** the record always lands. Exit **3** when the payer's tree is
  then at or over budget. `spend_client.SpendMeter` treats 3 as recorded
  and over budget, not as a failure to retry.

## 6. The UI

The TUI computes nothing. The daemon publishes, per agent
(`ext_spend_view`), values that only change at a sync:
`external_cost_usd`, `external_by_category`, `external_subs_usd`,
`external_direct_usd` and `external_direct_hint`. Per subagent row
(`swarm.virtual_rows`, from `external_by_sub` and the hook state's links)
it publishes `ext_usd` and `ext_by`.

- **EXT** (was EVAL): `+$x` beside `$` in the cost presets, with a `-`
  placeholder of the same width, coloured by the budget. It also shows on
  subagent rows and their group rows. The hover gives own, external, by
  category, subagents vs direct ("probably <subagent> ($x of $y in its
  run)": the minutes of direct spend when exactly one delegated agent was
  running; named when it explains half or more), charged, budget and what
  is left.
- **Expand external spend** (C dialog, per detail level, off by default):
  EXT becomes one column per category in the fleet's data, largest fleet
  total first, up to six, the rest summed under `+N`. Headers come from
  the data (`header_of`). The columns show only where EXT would (the `$`
  presets) and use the same grid and placeholders. The layout matrix
  covers 120-260 columns × every level × every content mode, with the cap
  reached.
- `overcode billing`: own | external | one column per category | runs.
  `overcode list --ext` / `--ext-split`.

## 7. Built in phase A (files)

- `gateway_server.py` and `cli/gateway.py`: `overcode gateway serve`
  (A.1: `setup`, `status`, `Upstream`, `serve.lock`/`serve.json`, the
  `python -m overcode.gateway_server` entry point).
- A.1: `secrets_store.py`, `gateway_supervisor.py`, `cli/spend.py` (`run`),
  `doctor.gateway_findings`.
- `gateway.py`: tokens and sub-tokens, `issue_sub`, `worker_env`
  (`skip_backends`), `tree_remaining`, `allowances`, `push_allowances`,
  `sync`.
- `external_spend.py`: categories, idempotency keys, rates and periods,
  `resolve_token`, per-agent splits.
- `ext_spend_view.py`: the published split and the hint.
- `swarm.py`: sub-token linking; `ext_usd` / `ext_by` on virtual rows.
- `columns/`: EXT, its hover, the expanded family (`default_off`,
  `follows`, `requires`, `replaced_by`, `header_of`).
- `cli/spend.py` (`record`, `token`), `cli/budget.py` (billing by category),
  `cli/agent.py` (`list --ext`).
- The skill's "Spend outside your conversation" section.
- `scripts/demo_experiment_billing.py`: the acceptance demo.
- Fixes found on the way (both on main too):
  - the shell backend's launch line put `exec` after `env -u …`, which
    fails. Broken since 174f140.
  - a shell row adopted Claude background sessions (🌙) by directory or
    repository, and their spend was billed to its code: a terminal sitting
    in a repo took every `claude --bg` session there. A shell row runs no
    Claude, so now only its hooks or a conversation id give it one
    (`claude_bg.FleetAgent.by_place`). The demo caught it, through real
    🌙 sessions in this repo ($98 of "own" spend on two shell agents).

## 8. Phase B (not built): weft tasks

The third roll-up: spend per weft task, so that an experiment spread over
codes and agents can be costed.

- **Attribution:** a spend row's task is the weft claim held by its agent
  at record time, else the nearest ancestor's claim, else *unattributed*.
  The gateway's `task` (from `X-Overcode-Task`) wins when given.
- **Writing:** overcode is the only writer onto weft. It would post a
  task's spend as it records rows, never the gateway.

Open questions:

1. Which claim wins when an agent holds several? Newest, or split evenly?
2. Should spend move with the claim when it is handed to another agent
   mid-run (forward only, like `rebill`)?
3. Does a task's spend include its sub-tasks' (a weft tree roll-up), or
   does weft sum that itself?
4. Task budgets: not yet (owner decision). If they come, do they join the tree
   minimum in §4 as one more cap?
5. Should unattributed spend per code nag (a badge), or only show in
   `overcode billing`?
