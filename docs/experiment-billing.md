# Experiment billing: the local spend gateway

Agents spend money outside their own conversations: evals that call an LLM
API thousands of times, rented GPUs, storage. overcode counts that as
**external spend**. It is billed to the agent and its billing code, charged
against its budget (and every budget above it in the tree), and shown in
the **EXT** column.

There are two ways spend gets in:

- **The spend gateway**: a local OpenAI-compatible proxy that overcode's
  daemon runs for you. Every agent gets its own gateway token as its API
  key, so every eval it runs is metered per agent, per subagent and per
  call. An agent out of budget gets HTTP 429. The gateway forwards to an
  **upstream**: OpenAI with your key at home, or your company's AI gateway
  at work.
- **`overcode spend record`**: anything else, such as a rented box billed by
  the hour, a storage bill or an invoice. It is idempotent, so a cron job can
  call it once per period without double counting.

Design and contract: [design/experiment-billing.md](design/experiment-billing.md).
This release meters the **OpenAI API format** (chat completions, responses,
embeddings). The Anthropic and Bedrock formats come next.

## How it fits together

```
 agent / eval / cron job                overcode's gateway (first hop)        upstream (next hop)
 OPENAI_BASE_URL=http://127.0.0.1:8787/v1  ┌───────────────────────────┐
 OPENAI_API_KEY=ocg_<agent>.<mac>  ──────▶ │ checks the token          │     home: api.openai.com
                                           │ refuses over-budget (429) │ ──▶  (auth: bearer, your key)
                                           │ strips the token          │
                                           │ adds the upstream's auth  │     work: the corp AI gateway
                                           │ meters usage → usage log  │ ──▶  (auth: none; it adds its
                                           └─────────────▲─────────────┘       own credentials)
                                                         │ allowances out, usage in (every 30 s)
                                                 overcode monitor daemon
                                                 (starts it, restarts it, stops it)
```

overcode's gateway is always the first hop, so the budget check and the
meter never depend on the upstream. The token an agent holds is useless
anywhere else: the gateway never forwards it.

**Limitation:** metering covers traffic that goes through overcode's
gateway. A corp AI gateway that adds credentials itself can also be called
directly by anything on the network; such calls are not metered (and not
refused). The agents' env points them at overcode's gateway, and the skill
tells them to use it.

## Set it up

One command. It writes `billing.gateway` in `~/.overcode/config.yaml` (your
other settings and comments are kept), generates the gateway's admin secret
in `~/.overcode/secrets/` (a 0700 directory, 0600 files), starts the gateway,
and checks it can reach the upstream. No shell profile, no
`tmux set-environment`, no keychain. It works with no terminal (a script, a
Dockerfile, a devcontainer's `postCreateCommand`). Run it again to change
anything; the gateway restarts with the new settings.

### At home: OpenAI with your key

```bash
overcode gateway setup --key-from-env OPENAI_API_KEY
```

The key is copied once into `~/.overcode/secrets/gateway-upstream`; after
that nothing needs it in your environment. (With no flags on a terminal,
`overcode gateway setup` asks three short questions instead.) The config it
writes is one line:

```yaml
billing:
  gateway: local
```

### At work: a corp AI gateway that adds its own credentials

```bash
overcode gateway setup --upstream-url https://aigw.corp.example --auth none \
    --ca-bundle /etc/ssl/certs/corp-ca.pem
```

- `--auth none` sends no credential upstream: the corp gateway adds its own.
  The agent's token is always stripped.
- `--ca-bundle` is trusted on top of the system's roots (a corp TLS
  inspection CA). `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` are honoured too.
- `HTTPS_PROXY` / `NO_PROXY` in the daemon's environment are honoured.
- A corp gateway that wants a token of its own: `--auth bearer` (as
  `Authorization: Bearer`) or `--auth header --header-name X-Api-Key`, with
  `--key-file` or `--key-from-env`. Static extra headers:
  `--header X-Team=research` (repeatable).
- Paths go after the URL as they are: `/v1/chat/completions` is sent to
  `https://aigw.corp.example/v1/chat/completions`. If your corp gateway
  serves OpenAI under a prefix, give it: `--upstream-url https://aigw/openai`.

### In a devcontainer: a mounted secret

```bash
overcode gateway setup --key-file /run/secrets/openai      # or the corp recipe above
```

The file is read each time the gateway starts and never copied, so rotating
the mounted secret and re-running setup (or restarting the daemon) is
enough. Everything lives under `OVERCODE_DIR`; nothing is platform-specific.

### Agents in containers

Agents launched with the devcontainer wrapper run in a container, where
`127.0.0.1` is the container itself. Make the gateway listen where the
container can reach it, and tell agents that address:

```bash
overcode gateway setup --bind 0.0.0.0 --advertise-url http://host.docker.internal:8787
```

`bind` is the address the gateway listens on; `advertise_url` is the URL
put in agents' env. The wrapper forwards `OPENAI_BASE_URL` and the token,
and maps `host.docker.internal` to the host on Linux too. Binding beyond
127.0.0.1 exposes the gateway to your network; tokens are still required
for every call, and the admin API needs the admin secret.

### The full block

Everything `setup` writes can be written by hand; `gateway: local` means
all of these defaults:

```yaml
billing:
  gateway:
    mode: local                          # the daemon runs it (remote: someone else does)
    port: 8787                           # setup picks a free one if 8787 is taken
    bind: 127.0.0.1
    advertise_url: http://127.0.0.1:8787 # what agents are given
    upstream:
      url: https://api.openai.com
      auth: bearer                       # none | bearer | header
      header_name: X-Api-Key             # for auth: header
      key_file: /run/secrets/openai      # else ~/.overcode/secrets/gateway-upstream, else $key_env
      key_env: OPENAI_API_KEY            # the last resort
      headers: {X-Team: research}
      ca_bundle: /etc/ssl/corp-ca.pem
    env:                                 # set in every agent and job
      OPENAI_BASE_URL: "{url}/v1"        # {url} is advertise_url
      OPENAI_API_KEY: "{token}"
    sync_seconds: 30
    skip_backends: [codex, opencode, opencode2, hermes, grok]
    admin_key_file: /run/secrets/gw-admin   # else ~/.overcode/secrets/gateway-admin
```

A phase A config (`url`, `admin_key_env`, `env` and a gateway you start
yourself) still works: it is `mode: remote`. `overcode gateway setup`
converts it.

## Check it

```bash
overcode gateway status        # up/down, port, upstream, auth, formats, agents, last sync, last error
overcode doctor                # flags secrets with loose modes, a missing key, a gateway that is down
overcode spend sync            # push limits and pull usage now (the daemon does it every 30 s)
```

The daemon starts the gateway on its next tick, restarts it if it dies
(at once if it had been up a minute, else backing off from 1 s to 60 s) and
stops it when the daemon stops. Its log is `~/.overcode/gateway/serve.log`;
its usage log and the last allowance push live beside it and survive
restarts. `overcode gateway serve` runs it in the foreground with the same
config and secrets (for debugging, or with no daemon); while another gateway
serves, it says so and exits, and the daemon leaves a hand-run gateway alone.

Agents launched after setup carry the gateway's variables. Agents that were
already running keep their old environment. To switch it off, remove
`billing.gateway`: the daemon stops the gateway, and agents launched with
the env fail their eval calls (connection refused) until relaunched.

## What agents do (the bundled skill teaches this)

- An agent's token is in its env: `$OVERCODE_GATEWAY_TOKEN`, and also as
  `OPENAI_API_KEY` with `OPENAI_BASE_URL` pointing at the gateway (on the
  backends below). A `python eval.py` that uses any OpenAI SDK is metered
  with no change.
- **`overcode spend run -- <cmd>`** runs a command with the gateway's
  variables set, then gets out of the way (it `exec`s the command). It is
  the way to run an eval anywhere: inside an agent (`overcode spend run --
  python eval.py`), and in anything that does not inherit an agent's env
  (cron, nohup, ssh, a container, CI: `overcode spend run --agent exp1 --
  python eval.py`). `--sub <label>` bills a subagent's sub-token.
- **Subagents.** For each subagent it gives eval work to, the agent has it
  run `overcode spend run --sub <label> -- …`, or issues
  `overcode spend token --sub <label>` and puts the token in the subagent's
  prompt. That spend shows on the subagent's own row (EXT) and is charged to
  the agent's budget. A subagent that forgets is billed to the agent as
  *direct* spend. The EXT hover splits subagents from direct spend, and
  names the probable subagent when one was running alone at the time.
- Without a token the gateway refuses the call (401), so a forgotten
  handover fails loudly instead of going unbilled.
- **429 `overcode_budget_exceeded`** means the agent, or a budget above it,
  is spent.

### Which agents get which variables

| backend | reads for its own conversation | gets from the gateway |
|---|---|---|
| claude-code | `ANTHROPIC_*` (or Bedrock / Max login) | `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OVERCODE_GATEWAY_TOKEN` |
| shell | nothing | `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OVERCODE_GATEWAY_TOKEN` |
| codex, opencode, opencode2, hermes, grok | `OPENAI_API_KEY` / `OPENAI_BASE_URL` | `OVERCODE_GATEWAY_TOKEN` only (`skip_backends`) |

codex, opencode, opencode2, hermes and grok read `OPENAI_*` for their own
conversations. With the gateway env, their own traffic would be metered on
the agent's token *and* billed from their transcripts. So they get only
the token; their evals use `overcode spend run`. Claude Code reads
`ANTHROPIC_*`, so the OpenAI variables are safe there. The Anthropic family
(`ANTHROPIC_BASE_URL`, for evals on the Anthropic SDK) comes with the
Anthropic format, and is never put into Claude Code agents.

### Shell rc files

An interactive shell runs your `.zshrc`. If that exports `OPENAI_API_KEY`,
it puts your real key back in place of the token in that shell: a
shell-backend row, or a tmux pane you open. Claude Code's own shell does not
do this, because its snapshot carries only `PATH`. The gateway then refuses
the real key with 401, so nothing is spent unbilled, but the eval fails. Use
`overcode spend run -- …` there, or only export `OPENAI_API_KEY` in your rc
when it is not already set:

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
dir, on a private tmux socket and private ports. It prints PASS/FAIL per
step and leaves your `~/.overcode` alone:

```bash
python scripts/demo_experiment_billing.py            # home: gateway -> OpenAI (your OPENAI_API_KEY)
python scripts/demo_experiment_billing.py --chained  # work: gateway -> a fake corp AIGW over HTTPS -> OpenAI
python scripts/demo_experiment_billing.py --canned   # the fake AIGW answers itself: no key, no network
```

The real-API modes cost a few thousandths of a cent. `--chained` starts a
fake corp gateway with a self-signed CA (passed as `--ca-bundle`) that holds
your key, forwards to OpenAI and refuses any request carrying
`Authorization` or `x-api-key`: it proves `auth: none` strips the agents'
tokens. All three set up from scratch with `overcode gateway setup`, kill
the gateway to see the daemon restart it, and re-run setup with a
`--key-file`. They run headless, so they also run in the e2e container:

```bash
docker run --rm --entrypoint bash -v "$PWD:/workspace:ro" overcode-e2e:local \
    -c 'cd /workspace && python scripts/demo_experiment_billing.py --canned'
```
