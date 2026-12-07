# TUI Guide

Complete guide to the overcode terminal user interface.

## Overview

The TUI provides a real-time dashboard for monitoring and controlling your coding agents. It runs as the top pane of a tmux split, with the focused agent's live terminal below it (see [Tmux Split Layout](#tmux-split-layout)). Launch it with any of:

```bash
overcode            # the same as `overcode tmux`
overcode tmux
overcode monitor    # an alias, kept for old habits and scripts
```

## Display Modes

### Agent List
Shows all agents as single-line summaries with live status, metrics, and a content area. The focused agent's terminal is the bottom pane of the split. A sister agent (one on another machine) has no local terminal, so selecting one zooms the dashboard and shows a preview pane of its polled output instead; jobs view (`J`) does the same for the focused job.

When using "Tree" sort order (`S`, then pick Tree), agents display in a parent/child hierarchy with tree connectors (├─/└─). `←` / `→` / `X` work like a tree view over every kind of row (see [Folding](#folding)); `←` on a parent folds its children, `→` unfolds them. Folds are remembered per session in `tui_preferences.json`, so a parent you folded stays folded after restarting the TUI or the tmux session (#464). The child count column (👶) shows direct children per agent.

The agent you last moved the highlight to is remembered the same way: quit and reopen `overcode tmux` and the highlight comes back on it, with the bottom pane on its window. If that agent has gone, the first agent is highlighted.

### Folding

`←`, `→` and `X` treat the agent list as one tree, whatever kind of row
the highlight is on. An agent's children are its overcode child agents
and 🌙 background sessions (nested in tree sort) and its delegated work
(👥 subagents, 🧩 workflows: the virtual rows below); a subagent row's
child is its detail line.

- `→` on a closed row opens it: children and delegated work together. On
  an open row it moves the highlight onto the first row under it (the
  delegated work, drawn first, else the first child). On a row with
  nothing under it: "Nothing to expand".
- `←` on an open row closes it, all kinds together. On a closed row or a
  leaf it moves to the parent (a child agent or 🌙 session to its agent, a
  virtual row to the agent that owns it); at a top-level agent it does
  nothing.
- `X`: anything open anywhere → close everything; nothing open → open
  everything.
- Only children the visibility settings would show count: an agent whose
  only child is a hidden done agent is a leaf. Done, killed and sleeping
  children you show (`d`) fold with their parent.
- If the agent you chose is folded away, its nearest shown ancestor is
  highlighted meanwhile; unfold it and the highlight goes back to it.
- Folded children are remembered in `tui_preferences.json`; what
  delegated work is open is remembered as described below.
- In the other sorts children stay grouped under their parent but are
  never folded: `←` / `→` / `X` open and close delegated work only, and
  `←` on a child does not move to its parent. The ▶ fold marker shows in
  tree sort only.
- **Fold / unfold row** in the `/` palette (no default key;
  `toggle_collapse_children` in `keys:` config) toggles the focused row,
  or a leaf child's parent.
- `X` closing everything also forgets the "open" choices of agents folded
  out of sight, so nothing reopens by itself when they are unfolded.
  `←`, `→` and Fold / unfold row show no toast; `X` says "Expanded all"
  or "Collapsed all".

### Delegated work (👥, 🧩)

A Claude agent can hand work out inside its own session: subagents
(background by default), forks, workflows and teammates. None of them is an
overcode agent; the SubAgents column (`SUBA`) rolls them up on the
parent's row, e.g. `▸👥 ▶15 🟡2 🟠1 ✅26 ❌1 🧩1`: how many are working (▶),
waiting on background work of their own (🟡, as on their rows), waiting for
approval (🟠), idle (⚪, teammates listening), finished, failed, and
workflow runs. Only non-zero counts show and there is no total; hover the
cell for it. An agent with no hook counts (no hooks installed, or a sister
on an older overcode) still shows the subagents its transcript files say are
running, e.g. ` 👥 ▶2`, without the fold marker. The column appears once any
agent delegates, and replaces 0.6.0's DLG and SUB columns: saved column
settings naming `swarm` or `subagent_count` carry over to it.

While an agent runs a Claude Code workflow (the Workflow tool), the WF
column, after the name, shows how far it is: `🧩 review-changes · 2/3 ·
7/12✅` is phase 2 of the 3 its script declares, and 7 of the 12 agents it
has started so far finished (a script decides as it goes how many it
starts, so there is no "of N in all"). Low detail leaves the name out
(`🧩 2/3 · 7/12✅`); a second run going adds `+1`. A script that declares
no phases shows the phase's title instead of `2/3`. Hover the cell, or the
SubAgents cell, for every run (running and the last three finished) with
each phase's counts; `overcode show <agent>` prints the same under
Workflows. The column appears only while some agent has a run going.

Press `→` on that row to expand it: its delegated agents appear as
read-only rows right under it, and the fold marker turns to `▾`. The rows
sit on the same column grid as the agent rows, cell for cell (trimmed
here to status, time, SubAgents, NAME, TYPE, TOK, $ and MDL):

```
🟢 10.0d ▾👥 ▶1 🟡1 🟠1 ✅6 ❌1 🧩1→ bravo                   agent               Σ  1.5K  $0.50  Op4.6 │ 💬 bravo working
🟠   20s                          -  ├─🧩 verify-1           review-060 · Verify Σ  9.0K  $1.25  Op4.6 │ 💬 needs approval in the parent's pane
🟡  5.0m                          -  ├─👥 Fix the done glyph general-purpose     Σ940.3K  $2.10  Op4.6 │ 💬 waiting on its own background work
🟢   30s                          -  └─👥 map the engine     Explore             Σ 15.3K  $0.50  Hk4.5 │ 💬 Read src/engine.py
```

No group or phase lines: the agent's row already sums up its delegated
work, so the lines under it are the agents themselves, and what has
finished is its ✅/❌ counts. With one type of agent the TYPE column
takes no width at all:

```
🟢 10.0d ▾👥 🟡2 ✅15              → charlie              Σ  1.5K  $0.50  Op4.6 │ 💬 charlie working
🟡  1.4h                          -  ├─👥 general-purpose  Σ 13.1M  $5.60  Op4.6 │ 💬 waiting on its own background work
🟡  1.2h                          -  └─👥 general-purpose  Σ 16.1M  $6.90  Op4.6 │ 💬 waiting on its own background work
```

- Live agents come first: 🟠 (waiting for your approval in the parent's
  pane) at the top, then the rest by when they started, oldest first.
  One that finished moments ago stays a while (below).
- TYPE says what kind of agent each is: its subagent type
  (`general-purpose`, `Explore`, …), `fork`, `teammate`, or the
  workflow's name with its phase when that fits (`review-060 · Verify`;
  otherwise the phase leads the summary text). It shows only while the
  expanded rows on screen hold two or more types; agent rows then show
  their own kind (agent / child / bg), dim.
- Each row fills the columns it has a value for: its light, time in state
  (since it started; its run time once finished), NAME (tree connector,
  👥 or 🧩 for a workflow agent, title), TYPE, MDL, TOK, $, Q% and uptime. TOK, $ and Q% are its own
  spend, read from its transcript at the stats cadence (Q% is its whole
  run's points of the weekly quota, with a subscription). MDL is its own
  model, or the parent's drawn dim when it inherits it. BILL shows the
  parent's code, dim: its spend is billed there. Every other column shows
  a dim `-` where its values end, so nothing of the parent's (repo,
  branch, diff, context, mode, …) is repeated. The NAME column widens for
  the titles as it would for a longer agent name. MDL still hides while
  every agent runs the same model.
- The summary column follows `l`. A member shows, per mode: **AI short**
  what it is doing (its last tool call, or "needs approval in the parent's
  pane", "idle, listening", "waiting on its own background work"; once
  finished, its result and run time); **AI context** its agent type, kind
  and phase, then the same; **standing orders** its task as given (the full
  title); **last command** its last tool call; **result** ✅ / ❌ and its
  result text once finished, else `-`; **annotation** and **heartbeat**
  `-`. A summary line (`+k more`) shows its own text in every
  mode.
- The KIND column (hidden by default; switch it on with `C`) spells out
  agent / child for fleet rows, and sub / fork / team / wf for delegated
  work.
- More than 8 live agents under one parent: it opens with its top three
  "needs you" (🟠 first, then 🟢, 🟡, ⚪, oldest first) and `+k more`;
  `→` on that line lists them all. Collapsing the agent (`←` on its row)
  makes the list compact again for next time.
- `j`/`k` move the highlight through the rows and on to the next agent. The
  parent keeps focus, so the pane below stays on the parent: a virtual row
  has no terminal of its own.
- `→` on a member opens a detail line under the NAME column (model, type,
  phase, start time, tokens, cost, last tool, result). `←` closes what the
  highlight is on, or goes back to the agent's row; on the agent's own row
  it closes the whole thing (children too, in tree sort). See
  [Folding](#folding).
- Virtual rows are read only. With the highlight on one, the agent keys
  (send, kill, restart, rename, …) say so and do nothing; `Enter` moves to
  the parent's pane, where a subagent's permission prompt is answered.
- A finished member stays (dimmed, ✅/❌) for 30 seconds, then is only a
  count in the agent's SubAgents cell
  (`observability.finished_row_seconds` in config.yaml).
  Subagents never ring the bell: their permission prompt already turns
  the parent 🟠.
- `f` cycles which agents' delegated work opens by itself: **off** (the
  default: only what you open with `→`), **groups** (every agent with
  delegated work in flight; it closes again when the work is done) and
  **needs you** (only agents with a subagent waiting for approval, listing
  just those until you open `+k more`). `→` / `←` on an agent still
  override the rule for that agent; `f` starts afresh, dropping those
  choices.
- `d` (or **Agent visibility…** in the `/` palette) opens one dialog
  for what the table shows. **Agents**: killed agents (ghost rows),
  sleeping agents, done child agents. **Subagents**:
  the `f` rule; what finished subagents show as (**recent**, the default:
  their row for a while, ✅ for those that finished in the last 6 hours
  (`observability.recent_finished_hours` in config.yaml) and ❌ for every
  failure; **all**: ✅ for every one since the agent started or last
  `/clear`ed; **failures only**: just the ❌ ones; **hide**: live work
  only); how long a finished subagent keeps its row
  (0s, 10s, 30s, 2m, saved in config.yaml). Changes apply as you make
  them; `Esc` closes it.
- `X` opens every agent's delegated work and, in tree sort, every
  parent's children; with something open, it closes everything instead.
  It does not change the `f` rule.
- What is open (agents, opened `+k more` lists, and the `f`
  rule) is remembered in `tui_preferences.json`, so it comes back after
  restarting the TUI. Entries for agents that are gone are dropped, and so
  are the group, phase and done-line entries earlier 0.6.1 builds saved.
- Hover the parent's tokens or $ cell for its spend split: its own turns
  and its delegated work (which is inside the total, never added again).
- Only expanded parents cost anything: the engine reads the subagents'
  meta files and workflow journals, and sends their rows, for those alone.
- The timeline (`t`) draws a density strip of the delegated work under the
  agent, unfolded per group while the agent is expanded here (see
  "Delegated work in the timeline").

### Claude background sessions (🌙)

A Claude background session (`claude --bg`, `/fork` or `←` in Claude, or one
dispatched from `claude agents`) runs under Claude's own supervisor, not
overcode's. When its directory is inside one of your agents' directories, or
in another git worktree of a repository one of them works in, it gets a row
of its own, marked 🌙 (`Bs` emoji-free), right under the agent it came from:

```
🟡 bravo            opus   Waiting on 2 background agents            $4.20
🔴 └─🌙 migrate-db  haiku  Allow rm -rf build?                       $0.31
```

- It is nested under the agent whose hooks it ran under (it inherited that
  agent's environment, as `/fork` from the agent's Claude does), or whose
  conversation it continues, or else whose directory holds it (the deepest
  one). A session in a worktree outside every agent's directory nests under
  the agent working in that worktree's repository: the one in the main
  checkout, else the one with the shortest directory path, then by name. A
  session in none of these is not shown. KIND says `bg`.
- Its light comes from Claude's own record of it: 🟢 working, 🟡 waiting on
  its own background work, 🔴 blocked on a question or permission (the
  status text is what it asks), ⚪ finished, with a result (✅ done, ❌
  failed, 📭 stopped) in the `l` result mode. A blocked session rings the bell, once per stretch.
- A finished session keeps its row for 30 seconds
  (`observability.finished_row_seconds`), then the row goes.
- Its tokens and $ are its own conversation's, read at the stats cadence
  (every 5 s while you watch) while it runs, and count once in the totals;
  they are never added to the agent it is nested under. Its spend is billed
  to that agent's billing code: `overcode billing` counts it among the
  code's agents and in a `background` column (see
  [Billing Codes](configuration.md#billing-codes)).
- Only Claude's own actions work on it. `Enter` attaches: `claude attach
  <id>` opens in the pane below (leave it with Claude's `←` or `Ctrl+Z`).
  `x` stops it after a second press (`claude stop`). "Remove background
  session" in the `/` palette deletes it (`claude rm`), also confirmed.
  Every other agent key says so and does nothing.
- Selecting the row shows its attach window if one is open, else a short
  note about these keys.
- `observability.background_sessions: false` in config.yaml turns the rows
  off.

**An agent's own conversation in Claude's background worker** is not a 🌙
row. Claude moves an interactive conversation into its background worker
when you message it from another device (Remote Control) or send it there
with `/background` (`/bg`); it carries on under a new id, from a copy of its
history, and the agent's pane shows it as before. overcode follows it: that
conversation is the agent's (its turns drive the agent's light, `restart`
resumes it, its spend is the agent's and the copied history counts once),
and the agent shows 🌙 (`Bw` emoji-free) in its status detail while it runs
there; hover it for "running in Claude's background worker". If the
conversation comes back to the agent's pane, overcode follows that too. Work
the agent sends off on its own (`claude --bg`, `/fork`, an Agent background
session) keeps its 🌙 row.

### Sorting and Column Headers

Click any column header to sort by that column; click it again to reverse. The sorted column is drawn bold with ▼ (largest first) or ▲ (smallest / A→Z first). Numbers sort largest first by default, text A→Z; agents with no value for the column (e.g. no CPU sample yet) always go last. Child agents stay grouped under their parent in every sort.

Click an agent's row to select it, just like moving to it with `j`/`k`: the tmux pane below switches to that agent. Hover a row's emoji cells (skills, PRF, tools, status detail) to see what each emoji means.

### A conversation overcode did not start (🔀)

Only an agent's own Claude moves its status. A Claude the agent starts
itself (`claude -p` in its Bash tool inherits the agent's overcode
environment) is told apart by its process, and its turns never change the
agent's light, obligations or 👥 list. When a conversation overcode never
saw does run in an agent's name, the agent shows 🔀 (`Cv` emoji-free) in its
status detail for 30 minutes, beside its own light; hover it for which one:

- **resumed a conversation overcode did not start; now tracked as this
  agent's**: you `/resume`d into it in the agent's own pane (or started
  `claude` by hand there after the agent's exited). It is the agent: its
  turns drive the row, and `restart` resumes it.
- **in a conversation another agent owns**: the same, into another live
  agent's conversation. The row follows it, but the record stays on the old
  conversation, so `restart` returns there.
- **a conversation overcode can't place ran in this agent's name; its events
  are ignored**: neither the agent's own Claude nor one it started.

`overcode doctor` lists the same warning for a day.

From the keyboard, `S` opens the command palette on sort choices: every sortable column plus Tree order. Type a few letters of the column's name or its header code (`cpu`, `tok`, `git`) and press `Enter`; choosing the current sort again reverses it, and `Tab` does the same while keeping the picker open. "Reverse sort" in the `/` palette flips the current direction. The sort is saved in `tui_preferences.json`.

Hover a column header to see what the column means. The column configurator (`C`) is the full guide: every column is listed under its group with its header code, what it shows for the focused agent, and what it means, and the foot explains the highlighted one — its default detail levels and whether it sorts. It sits at the bottom of the screen so the first agents stay in view as you toggle columns. "Column headers" in the `/` palette hides or shows the header row.

In sorts driven by live data (status, value, CPU, time in state…) the list re-orders itself as agents change. The highlight follows the *agent*, not the row, so the selected agent — and the tmux pane synced to it — stay the same when a row moves (#471).

## Keyboard Shortcuts

These are the default keys. Any of them can be remapped, or switched to the VSCode-safe or classic preset, under `keys:` in config.yaml — see [Configuration → Keybindings](configuration.md#keybindings). Settings you set once and daemon admin have no key by default (prose typed into the pane by mistake used to flip them): they are in the `/` palette, marked `·` in help, and `keys: {preset: classic}` gives them their old keys back. The help overlay (`h`/`?`) always shows the keys in effect, grouped like the command palette, in one to three columns depending on terminal width; scroll it with `↑`/`↓`, `PgUp`/`PgDn`, `Home`/`End`.

### Navigation

| Key | Action |
|-----|--------|
| `j` / `↓` | Move to next agent |
| `k` / `↑` | Move to previous agent |
| `→` | Open the row (its children, 🌙 sessions and delegated work at once); on an open row, step onto its first child ([Folding](#folding)) |
| `←` | Close the row (all of it at once); on a closed row, go to its parent |
| `X` | Close everything open; with nothing open, open everything |
| `f` | Cycle which agents' delegated work opens by itself: off → groups → needs you |
| `b` | Jump to next agent needing attention |
| `Ctrl+P` | Jump to an agent by name (fuzzy search) |
| `J` | Switch between the agents and jobs views |
| `e` | Open the [overagent](#the-overagent): ask overcode for help, advice or changes |
| `u` | [Your journey](#your-journey): what you've found in overcode, and what's next |
| `!` | Open a new shell row in your home directory: `shell`, then `shell-2`, `shell-3`, … |

### View Controls

| Key | Action |
|-----|--------|
| `t` | Toggle timeline display (hidden at start: the top pane is short) |
| `d` | Agent visibility: killed, sleeping and done agents; subagent options |
| `Z` | Show/hide sleeping agents |
| `h` / `?` | Show/hide help overlay |

The daemon log panel and the TUI diagnostic log are in the `/` palette
(no key).

### Display Customization

| Key | Action |
|-----|--------|
| `s` | Cycle summary detail: low → med → high → full |
| `l` | Cycle summary content: AI short → AI long → orders → annotation → heartbeat → last command → result |
| `S` | Sort by any column or tree order (picker; choosing the current sort reverses it) |
| `$` | Cycle cost display (tokens / dollars / energy: joules, with the burn rate in watts / weekly quota on a subscription) |
| `C` | Open column configuration |
| `/` → "Column headers", "Monochrome", "Emoji-free", "Theme" | Header row, monochrome and emoji-free modes, light/dark theme (no default key; `L`, `M`, `E`, `Y` in the classic preset) |

### Agent Control

Some actions depend on what the agent's backend supports — see the
[feature support table](backends.md#feature-support-at-a-glance) in the
Backends guide. Unsupported actions are grayed out for that agent.

| Key | Action |
|-----|--------|
| `i` / `:` | Open command bar to send instruction |
| `o` | Set standing orders |
| `a` | Edit human annotation |
| `I` | Browse instruction history |
| `Enter` | Send Enter to agent (approve prompts) |
| `1-5` | Send numbered option to agent |
| `n` | Create new agent (Host field picks local or a remote sister) |
| `F` | Fork agent (with conversation context) |
| `g` | New agent in a git worktree of its own: a clear context, on a new branch from the focused agent's commit, in `<repo>-wt/<name>` beside the main checkout |
| `Ctrl+N` | Rename agent (it keeps running, even mid-turn; the old name stays an alias), and choose who names it: you or overcode (see [Agent names](#agent-names)) |
| `Ctrl+R` | Cycle the focused agent's focal repo (multi-repo workspaces) |
| `R` | Restart agent (double-press to confirm) |
| `x` | Kill agent (double-press to confirm) |
| `z` | Toggle sleep mode |
| `V` | Edit agent priority value |
| `B` | Edit cost budget |
| `c` | Sync to main + clear (double-press to confirm) |
| `T` | Filter agents by tag (the TAG column lists each agent's `#tags` while they differ; it gives way first on a narrow row) |
| `H` | Configure heartbeat |
| `Ctrl+T` | Toggle time context |
| `/` → "Status detection" | Toggle detection mode (hooks/polling) (no default key; `K` in the classic preset) |
| `/` → "New agent defaults…" | Backend, permissions, skill profile, where billing codes come from (no default key; `G` in the classic preset) |
| `/` → "Skill profiles…" | Build named sets of skills, pin them to folders ([guide](skill-profiles.md)) (no default key; `W` in the classic preset) |
| `/` → "Sister visibility…" | Which sisters' agents show (no default key; `U` in the classic preset) |
| `/` → "Rebill this agent…" | Bill the agent's spend to another code from now on (no default key; see [Billing codes](#billing-codes)) |
| `/` → "Naming lab…" | Try naming advice on the whole fleet (no default key; see [Agent names](#agent-names)) |
| `/` → "Reset trip counter" | Zero the agent's row spend; "Reset trip + children" and "Reset all trip counters" do its tree or every agent (no default key; see [Trip counters](#trip-counters)) |
| `m` | Billing codes & spend: every code's spend; rename, merge, collapse or unmerge codes (see [Billing codes](#billing-codes)) |

### Daemon Control

None of these has a default key: run them from the `/` palette. The classic
preset (`keys: {preset: classic}`) binds the keys in brackets.

| Palette command | Action |
|-----|--------|
| "Start supervisor daemon" (`[`) | Start supervisor daemon (run it twice to confirm) |
| "Stop supervisor daemon" (`]`) | Stop supervisor daemon (run it twice to confirm) |
| "Restart monitor daemon" (`\`) | Restart monitor daemon |
| "API server (sisters)" (`w`) | Toggle the API server (sister API) |
| "AI summarizer" (`A`) | Toggle AI summarizer |

### Utility

| Key | Action |
|-----|--------|
| `p` | Pause/resume heartbeat |
| `y` | Toggle copy mode (disable mouse for text selection) |
| `r` | Resize focused agent's tmux window to the bottom pane |
| `J` | Toggle jobs mode |
| `,` | Move timeline baseline back 15 minutes |
| `.` | Move timeline baseline forward 15 minutes |
| `0` | Reset timeline baseline to now |
| `Ctrl+Z` | Undo the last setting you changed, from a key or the palette (see [Typing guard](#typing-guard)) |
| `q` | Quit |

### Typing guard

Typing a sentence into the TUI pane by mistake (you thought the agent's
pane had the keyboard) used to fire a key per character. Now overcode
notices: a burst of four or more typing keys, at least three of them
different, each within 0.6 s of the last, is typing. When it sees one it

- ignores every key until you stop for a second;
- puts back what the burst changed: toggles and cycles (timeline, summary
  detail, sleep…), the agent you had chosen, and any dialog or command bar
  it opened (closed, its text dropped, nothing sent);
- drops the keys that act outside the TUI — quit, the overagent, a new
  shell, sending `1`-`5`, Enter or Esc to an agent, restarting the monitor
  daemon. Those wait until a burst of keys settles before they run, so
  they never fire mid-sentence; `e`, `q` and `!` pressed on their own run
  a quarter of a second late, while `1`-`5`, Enter and Esc run at once;
- says so once: `Typing went to overcode — ignored "hi team, the build…";
  undid Timeline, Summary detail. Ctrl+Z undoes more.`

Opening a dialog with the first key and typing into it straight away (`i`
then an instruction, `/` then a command) is what you meant, and works as
before. Repeating one key (`jjjj`, a held key, `x x`) never counts as
typing.

`Ctrl+Z` (or "Undo last change" in the palette) undoes the last setting
changed from a key or the palette, newest first, up to 20; a per-agent
setting is undone on the agent you changed it on. Turn the guard off with
"Typing guard" in the palette or `tui: {typing_guard: false}` in
config.yaml; undo keeps working.

### Billing codes

Every agent bills its spend to a code — by default its name, its repo or
the default code, per `billing.new_agent_code` (see [Billing Codes](configuration.md#billing-codes)).
The TUI sets it in two places, both cycling with `Space` through the
default (shown in brackets: the agent's name, `(myrepo)` or `(general)`
in the new-agent dialog; the agent's own name when rebilling) and then
the `billing.codes` shortlist from config.yaml:

```yaml
billing:
  codes: [client-a, client-b, internal]
```

- **New agent** (`n`): the Billing row. `Space` cycles, `Enter` types a
  code of your own. (A child always takes its parent's code; a dialog
  opened for a child shows that code, locked.)
- **An existing agent**: `/`, then "Rebill this agent…". The dialog opens on
  its current code, ready to type; `Space` cycles, `Enter` applies, `Esc`
  cancels. Applying it is `overcode rebill`: forward only — the spend so
  far stays on the old code. Only this agent moves: children already
  running keep their codes, children it launches later take the new one.
  A sister's agent has to be rebilled on its own machine.

**All codes**: `m` (or `/`, then "Billing codes & spend…"). One row per code, most spend
first: its name, total, this month, last month, agents (and how many are
running) and source, with the totals underneath; the highlighted code's
previous names and id are in the foot. The figures are read from the
ledger once, when the dialog opens. The agents and running counts are
ledger segments (what `overcode billing` shows), not live agents. A
legacy string the registry does not map shows with source `legacy` and
cannot be renamed. The line above the table says where
new agents' codes come from and names the default code (★ in the list).

| Key | In the billing codes dialog |
|-----|-----------------------------|
| `j`/`k`, `↑`/`↓` | Move |
| `Enter` or `r` | Rename the code in place; `Enter` applies, `Esc` cancels |
| `a` or `→` | The code's agents and their spend (`Esc`/`←` back) |
| `/` | Filter as you type (names and previous names); `Esc` clears |
| `Space` | Mark or unmark the code |
| `*` | Mark every code the list shows (after a `/` filter, the matching ones); again unmarks them |
| `M` | Merge into…: the marked codes, else the highlighted one. Type to filter the existing codes, `↑`/`↓` and `Enter` to pick one (an exact typed name wins); the confirm states the result — "merge 3 codes ($12.50, 4 agents) into shirka? ↵ confirm · esc cancel" |
| `$` / `i` | Mark every code under $X total / idle N days (no running agent, no ledger row since); type the number, `Enter` |
| `c` | Collapse the marked codes, else the highlighted one, into the default code; a second `c` confirms (it shows how many and their spend) |
| `m` | Show or hide merged codes |
| `u` | On a merged code: unmerge it; a second `u` confirms. Its live agents stay on the code it was merged into |
| `s` | Where new agents' codes come from: opens New agent defaults on its Billing code and Default code rows, and comes back |
| `?` | The keys the bottom border has no room for |
| `Esc` / `q` | Close (`Esc` clears a filter, then marks, first) |

A rename is `overcode billing rename`: every report, past spend included,
shows the new name, and the old one becomes a previous name that still
works. The name is checked as you type: empty or id-shaped names, and
another code's name ("taken by 'shirka' — press M to merge into it"), are
refused. Merging is its own action, `M`: `overcode billing merge` (the
codes' spend, past and future, reports under the one picked). It only
folds into a code that exists — the default code too — never one of the
codes being merged, and never makes a new code (that is a rename).
To merge a family of codes: `/` to filter (`shirka`), `*` to mark them,
`Space` to unmark the one to keep, `M`, pick it, `Enter`, `Enter`.
Collapsing is `overcode billing collapse`: a merge into the default code
(`billing.default_code`), which can't itself be collapsed. A merge or
collapse only changes the code registry, so `u` (or `overcode billing
unmerge`) undoes it: the code reports its own spend again, past and future.
Codes are local: a sister's are renamed on its own machine.

The Billing column (BILL; hidden below full detail, shown by
`overcode list`) shows each agent's code by its current name, dim while it
is still the agent's name; after a rename (the dialog, or `overcode billing
rename`) it shows the new name within a moment: the agents' copies are
updated at once and the engine is woken to publish them. Codes are typed and shown by name; a code's
previous name still picks it. A bad `billing:` entry is skipped and the
dialog says so.

### Agent names

The NAME column marks names nobody chose:

- **dim**: a default name, made up by overcode: the new-agent dialog's
  directory name left as it was, or a fork's `<name>-fork`.
- **`~name`**: overcode named the agent (auto-naming, `naming.enabled`).
- **`name*`**: a Claude agent renamed since; Claude's own session name (its
  prompt box, `/resume`) still shows the old one until overcode types
  `/rename` in, when the agent is idle with an empty input line. Asleep
  agents take it too, and it doesn't wake them.

A name you typed (in the new-agent dialog, `Ctrl+N`, or `-n` in a shell)
or one a parent agent gave its child is plain, and overcode never
renames it. The `~` takes a cell from the name, so the column keeps its
width.

The column grows to the widest name it shows, counting what leads it (the
tree connector of a nested child, 🌙, `~`), a `*` and a fold's ` ▶`, so a nested
name is not the one cut short. It stops at 42 cells at low detail, 38 at
med and 34 at high and full, where more columns compete for the line. Hover the name to see who named it, whether it was launched with
`--force-name`, the names it had before, and, while it has its `*`, the
name Claude still shows.

- `Ctrl+N` renames the agent; its **Named by** row says who names it from
  then on: `you` (locked) or `overcode`. A name you type switches it to
  `you`; set it back to `overcode` to keep auto-naming. Changing only the
  row, with the name as it was, just hands the name over (or takes it back).
- In the palette (`/`): "Let overcode name it" and "Keep this name" do the
  same for the focused agent (`overcode rename <agent> --auto` / `--lock`).

With auto-naming on (`/` → "Auto-naming", or `naming.enabled`; see
[Naming](configuration.md#naming); `/` → "Auto-naming settings…" sets
its timings, cap and cost cap), the engine names an agent with a
default name 5 minutes after its first prompt
(`naming.first_after.minutes`), once it has started on it, working or
waiting; an agent never given a task is not named. It checks again every
30 minutes of work (`naming.rename_every.minutes`) and renames only when
the work has clearly moved on. The palette
row says whether it is on; the new-agent dialog's tip for the name says
what will happen to a name left as it is. A toast says so
(`overcode-main2 → jwt-refresh (auto)`), the name gets its `~`, and the
daemon panel (`d`) logs it with the model's reason. The agent keeps
running; its old name still reaches it. To undo, `Ctrl+N` it back: the name
is then yours and is not renamed again. The old name keeps working, so a
rename never breaks a command you are typing.
For a Claude Code agent the name also shows in Claude's own prompt box,
and a `/rename` typed inside Claude renames the agent.

**The naming lab** (`/` → "Naming lab…") tunes the naming advice by showing
the names it gives. Its header says whether auto-naming is on. The editor above holds the advice (`Ctrl+O` switches
to the namer's whole prompt); below is one row per agent: its name and
source (`human locked` and `parent locked` names are never auto-renamed,
but still get a suggestion), the draft's pick, its length against
`naming.max_length`, and the candidates passed over with why (`taken by
agent 'x'`, `too long`, `repeats repo`). A pick two agents share is red,
with `same pick as <other>`. The draft runs about 2 s after you stop
typing, only for agents whose prompt changed.

| Key | Action |
|-----|--------|
| `Ctrl+S` | Save (`~/.overcode/prompts/naming-advice.md` or `naming.md`; the built-in text deletes the file) |
| `Ctrl+R` / `Ctrl+L` | Revert to the saved text / load the built-in default |
| `Ctrl+O` | Edit the advice or the whole prompt |
| `Ctrl+T` | Live agents or the last 30 archived ones (from their day bundles) |
| `Ctrl+D` | Pin the draft as A: rows show A \| B, the header counts changed names, collisions and mean length for each; again to unpin |
| `Ctrl+N` | Move the focus between the advice editor and the agent rows. The lab opens in the editor, where every key types text; `Enter` and `A` act on the rows only. The legend reads `^N switch focus: advice <-> agent list`, and the agent list's header says `focused` or `^N to switch here` |
| `↑`/`↓`, `Enter` | Pick a row; `Enter` twice renames that agent to the pick, as your choice (locked) |
| `A` (in the rows) | Rename every live agent to its pick, as your choice: `y` those with default or auto names; `a` then `a` again every one, names people chose included. Shared picks are left out |
| `Esc` | Cancel a confirm, or close (twice with unsaved edits) |

The footer shows the lab's calls and spend, and the naming spend today
against `naming.cost_cap_per_day`; each call is billed to `overcode`, like
the namer's. With no model configured nothing is called, but editing and
saving work. `overcode name lab` runs the same thing in a shell.

### Weekly quota (subscriptions)

On a Claude subscription, `$` has a **weekly quota** mode that hides the
token, dollar and energy columns and shows the `Q%` column: each agent's
estimated share of the weekly quota this week, in percentage points with
two decimals (`1.37%`; `-` for an agent off the subscription). It is a
prediction from the agent's tokens, because Claude reports the window only
in whole percents; the cell is dim until the model has been fitted to your
account. Hover it for the agent's share of the current 5-hour window, the
account's own weekly and 5-hour percentages and the model's confidence. In
this mode the burn column and the status bar's 🔥 show weekly-quota
points per hour (`🔥0.42%/h`): the burn window's tokens priced with the
same model, at each agent's model; `-` without a quota estimate. The
status bar's Σ sums the agents' points; the Usage section
shows the account's percentages as the engine last read them. The column
can also be switched on in the column configurator (`C`), and never shows
for a fleet with no subscription agent. See
[Subscription Quota](configuration.md#subscription-quota) and
`overcode usage model`.

### Trip counters

Like a car's trip meter: resetting an agent's trip zeroes the spend its row
shows (TOK, ENRG, `$`, `Q%`) while the odometer keeps counting everything.
`/` then "Reset trip counter" (the highlighted agent), "Reset trip +
children" (it and every agent under it; its delegated subagents are inside
its own spend already) or "Reset all trip counters". No key is bound by
default; bind `reset_trip` under `keys:` if you want one.

A reset row leads its spend cells with `↺` (`*` emoji-free), so a small
number is not mistaken for a cheap agent. Hover `$`, TOK or ENRG for the
trip beside the total and when it was reset; hover `Q%` for the trip's
points beside this week's. `Q%` restarts each quota week anyway: within the
week of the reset its trip is the points since, after the week rolls over
it is simply this week's points.

**Budgets count the total**: a reset never gives an agent more budget, and
the `$` cell still turns yellow and red on the total. The ledger, billing
codes, `overcode billing`, the billing dialog (`m`) and the status bar's Σ
keep counting all spend. `SUB$` follows the rows: while any agent in the
subtree has a trip it is the sum of what their rows show, marked `↺`, with
the subtree's total in the hover.

The engine publishes the trip, so `overcode list` shows the same values;
`overcode trip reset` / `overcode trip show` do it from a shell.

Rates are never trips: the burn column, tokens/s and the status bar's Σ
always count the total, and subagent (virtual) rows show no trip. A
sister's agents cannot be reset from here: run `overcode trip reset` on
their machine. In `Q%` mode, burn prices each agent's window at its
current model, ignoring the long-context tier and any model changes
inside the window.

## Command Bar

Press `i` or `:` to open the command bar for sending instructions to the selected agent.

| Key | Action |
|-----|--------|
| `Enter` | Send instruction |
| `Ctrl+E` | Toggle multi-line editing |
| `Ctrl+S` / `Ctrl+Enter` | Send (in multi-line mode) |
| `Ctrl+O` | Set as standing order instead of sending |
| `Escape` | Clear and close command bar |

## Status Indicators

The traffic light answers one question: what is the agent doing, and does it
need you?

| Light | Name | Meaning |
|-------|------|---------|
| 🟢 | Working | Generating or running a tool |
| 🟡 | Waiting on something automatic | Background work, a wakeup or child agents will resume it |
| 🟠 | Needs approval | A permission prompt, a question or a plan to approve |
| 🔴 | Needs input | Its turn is over and it waits for you |
| ⚪ | At rest | A child agent that stopped, reported or not |
| ❔ | Unknown | Starting up, or its status cannot be read |
| ⚫ | Gone | The agent exited or its window is gone |

Shades of those: 💚 working (a heartbeat started this turn), 💛 waiting on a
heartbeat that will re-prompt it, 🟣 an API or hook error needs attention,
💤 asleep (paused by you, left out of stats).

### Idle stages

An agent that just needs input (🔴, its turn over and nothing pending)
shows 📥 in the status detail. Left alone it moves on:

| Stage | Shows | When |
|-------|-------|------|
| Idle | 📥 | from the end of its turn |
| Idle a while | 😴, dim | after `idle.drowsy_after` (default 1h) |
| Put to sleep | 💤 | after `idle.sleep_after` (default never) |

At the last stage the engine puts the agent to sleep as `z` does (left out
of stats, hidden while Sleeping agents is hidden), and it wakes by itself as
soon as it works again (a prompt, a child's report) or asks for approval. A
`z` sleep is yours: it stays until you wake it. Only plain idle counts: an
approval or question, a heartbeat wait, a child at rest, an error or an
unknown status never moves through the stages, and sisters' agents follow
their own machine. Set both in **Agent visibility** (`d`, the two Idle rows)
or in [config.yaml](configuration.md#idle-stages); `overcode list` shows
the same badge, and `?` says the stages in use.

A question (Claude's AskUserQuestion menu) is an approval: 🟠 with ❓ in the
status detail, where a permission shows 🔐 and a plan 📋.

These are the classic colours; `?` always shows the ones in use.

### Status colours

The palette's **Status colours** steps through four presets, and
**Status colours…** (Settings) changes single lights. Both save to
`status_theme` in `~/.overcode/config.yaml` (see
[configuration](configuration.md#status-colours)), which `overcode list`
reads too.

| Preset | Working | Automatic | Approval | Input | At rest | Gone |
|--------|---------|-----------|----------|-------|---------|------|
| `classic` (default) | 🟢 | 🟡 | 🟠 | 🔴 | ⚪ | ⚫ |
| `calm` | 🟢 | 🟡 | 🔴 | 🔵 | ⚪ | ⚫ |
| `colorblind` | 🔷 | 🟦 | 🟧 | 🔶 | ⬜ | ⬛ |
| `shapes` | ● | ◐ | ▲ | ■ | ○ | · |

`calm` keeps red for what you must answer now (a permission, a question,
a plan) and shows an idle agent in neutral blue. `colorblind` uses only
blue (nothing to do) and orange (you), the pair that stays apart with
red/green colour blindness, and a shape in each family (diamond: acting
or asking; square: waiting). `shapes` is monochrome. A light's text colour
(time in state, the status detail, the timeline) follows its glyph. In
emoji-free mode every theme shows the same letters (`[R]` working, `[W]`
needs input, `[A]` approval…) in the theme's colours.

In the dialog, `←`/`→` steps the preset or the highlighted light's glyph,
`r` resets it, and a sample fleet shows the result; the foot warns when two
main lights look the same.

A parent whose own turn ended while any of its children still work reads 🟡,
with 👶 in the status detail ("Waiting on 2 children"). Once every child is at
rest, the usual rules apply: 🔴 if it waits for you.

### Results

How a child's task went is not the light: press `l` until the summary
shows **Result** (the last mode):

| Result | Meaning |
|--------|---------|
| 📭 | Stopped without a report |
| ✅ | Reported success (with its reason) |
| ❌ | Reported failure (with its reason) |
| ⌛ | Oversight timeout expired |

Each glyph comes with the report's reason (or what the glyph means, when
the report gave none), as much as fits; an agent without a result shows
`🏁 (no result)`. `overcode list` prints the result in full after the
activity. The 👶 column rolls a parent's children up the same way, e.g.
`👶 5 ▶2 📭1 ✅1 ❌1` (only non-zero counts: ▶ still working). Unlike
SubAgents it keeps the total: the states overlap and don't cover every
child.

### Mode column

The Mode column (MOD; hidden while every agent shows the same mode) is the
agent's permission mode. The first three are how it was launched; the
others are what you switched a Claude agent to with `shift+tab`, read from
its status bar:

| Mode | Emoji-free | Meaning |
|------|------------|---------|
| 👮 | `N:` | Normal: asks before edits and commands |
| 🏃 | `P>` | Permissive (Claude: don't ask) |
| 🔥 | `B!` | Bypass: every permission check skipped |
| ⚡ | `>>` | Accept edits: edits go through, commands still ask |
| 🧠 | `A~` | Auto mode: a classifier decides what to allow |
| 🧭 | `P?` | Plan mode: read-only until the plan is approved |

Plan mode shows whatever the launch mode. Accept edits and auto mode show
over a normal launch; a permissive or bypass agent keeps 🏃 / 🔥. Hover the
cell for the mode and, when switched, how it was launched.

### Bell Indicator

A bell icon (🔔) appears on agents that have stalled and haven't been visited yet. Focus the agent to clear the bell. Press `b` to jump directly to agents with bells.

## Summary Content Modes

Press `l` to cycle through what's shown in the summary line:

1. **AI Short** (💬) - Brief AI-generated summary of current activity
2. **AI Long** (📖) - Detailed AI summary with broader context
3. **Orders** (🎯) - Standing orders for this agent
4. **Annotation** (📝) - Human-written notes
5. **Heartbeat** (💓) - Latest heartbeat data
6. **Last command** (⌨) - The last instruction sent to the agent
7. **Result** - A child's outcome: 📭 unreported, ✅ / ❌ with its reason,
   ⌛ timeout ([Results](#results)); `🏁 (no result)` otherwise

The summary always keeps at least 24 cells: on a narrow terminal the
columns at the right end of the row (and their headers) are cut instead,
whole columns at a time.

AI summaries require the summarizer to be enabled ("AI summarizer" in the `/` palette) and configured with an API key.

## Timeline

Press `t` to show a timeline visualization of agent status over time. Each agent shows a bar representing the last few hours of activity:

- **Green** - Running/working
- **Yellow/Orange/Red** - Various waiting states
- **Grey hatching** - Sleeping

🌙 background sessions get a row of their own like any agent, for as long
as their list row is shown.

### Delegated work in the timeline

An agent that delegated work (a 👥 cell in the list) gets a density strip
right under its timeline row:

```
  review-060        ████████▓▓▓▓▓▓████████████████
  └ 👥 swarm          ▁▂▅▇██▇▆▆▇█▇▅▃▂▁········ ↑20
  fix-flaky         ██████████████████████████████
```

- **Height** is how many of its subagents, workflow agents and teammates
  were live, as the mean over each slot's time, scaled to the strip's own
  peak. `↑20` at the end is that peak (the most live at once in the
  window). `·` means nothing was live; a blank, no record.
- **Colour** is the worst light in the slot: orange (a permission prompt)
  over green (working) over yellow (waiting on its own background work).
- A slot where a member failed is **red and underlined**.
- The strips fold with the list: expanding the agent with `→` replaces
  the one strip with one per group (each workflow run, the team, loose
  subagents), in the list's order; `←` folds them back.
- Only groups with something live inside the window get a strip.

The engine writes these counts to `swarm_history.csv` (beside
`agent_status_history.csv`) only when they change, plus one row every
5 minutes while something is live; the file is rotated and compressed with
the status history.

### Baseline Adjustment

The status bar's `Spin: N/M` counts what is spinning out of M agents: each
green agent, plus every subagent, fork or teammate it has running and every
batch background shell that is not stuck (watchers and services wait by
design and do not count). N can be more than M. The mean (`μ`) averages the
same count over the baseline window; history written before 0.6.3 counts
only green agents.

The timeline can show a "mean spin" efficiency metric. Adjust the baseline with:
- `,` - Move baseline back 15 minutes
- `.` - Move baseline forward 15 minutes
- `0` - Reset to instantaneous (no baseline)

This helps compare current activity against a past baseline, useful for ignoring breaks or meetings.

## Daemon Panel

Open the daemon log panel at the bottom from the `/` palette ("Daemon panel"). It displays:
- Monitor daemon status and logs
- Supervisor daemon activity
- API server port when running
- Recent interventions and decisions

## Tmux Split Layout

The only layout the dashboard has. `overcode tmux` (or plain `overcode`, or `overcode monitor`) gives a two-pane layout with the dashboard on top and the focused agent's live terminal on the bottom.

```bash
overcode tmux
```

### Split-Specific Controls

| Key | Where | Action |
|-----|-------|--------|
| `Tab` | Anywhere | Toggle focus between dashboard and terminal |
| `Option+J/K` | Terminal pane | Navigate agents without leaving the terminal |
| `PageUp/Down` | Terminal pane | Enter scrollback mode (full-screen agents such as opencode scroll their own transcript instead) |
| `=` / `-` | Dashboard | Grow / shrink dashboard pane |
| `q` | Dashboard | Stop the dashboard and detach (return to previous tmux session); the pane offers a one-key relaunch |

### Sidebar Layout

`overcode tmux --layout sidebar` puts the dashboard in a slim pane on the left (32 columns by default) with the agent's terminal on the right. Each row shows only the agent's status light, its alert and fold markers, and its name. There is no summary text, column header, timeline or usage bar, and `l` does nothing. Dialogs, the palette, the sister view and jobs view zoom to the full width as usual.

The choice is saved as `tmux.layout` in config.yaml, so `overcode` and `overcode monitor` open the same layout; `overcode tmux --layout stacked` goes back. `=` / `-` widen and narrow the sidebar, and the width is saved as `tmux.sidebar_width` and kept when the terminal is resized.

### Sister Agents in Split Mode

When you navigate to a remote/sister agent, the dashboard automatically zooms to show a preview pane with the sister's terminal content (polled every 1.5 seconds). Navigate back to a local agent to restore the normal split layout.

## Copy Mode

The TUI captures mouse events for interaction (row selection, header click-to-sort and tooltips). To select and copy text:

1. Press `y` to enter copy mode (disables mouse capture)
2. Select text with your mouse
3. Copy with `Cmd+C` (macOS) or `Ctrl+Shift+C` (Linux)
4. Press `y` again to exit copy mode

## Monochrome Mode

If you experience color rendering issues in your terminal, run "Monochrome" from the `/` palette to toggle monochrome mode. This strips ANSI color codes from the preview pane (sister agents and jobs).

## Priority Sorting

Organize agents by priority:

1. Press `V` on an agent to set its priority value (default: 1000)
2. Higher values = higher priority
3. Press `S` and pick "Agent Value" (or click the `VAL` header)
4. Agents with higher values appear first

You can sort by any other column the same way — status (stalled agents first), name, cost, CPU and so on.

## Your Journey

Press `u` to see how much of overcode you have found. The panel shows:

- four tracks (Basics, Fleet, Oversight, Orchestration), each with a level
  bar and what's next
- the selected track's syllabus: ✓ done, → next, ◦ later, 🔒 needs another
  step first
- **the hard way**: things you do often but rarely by their key
- keys you press that do nothing
- every capability with how well you know it: ○ unaware, ◑ tried,
  ◐ habitual, ● fluent. A capability's key is shown only while you haven't
  used it.

`j`/`k` pick a track, `t` tries its next step, `a` asks the
[overagent](#the-overagent) to show you it, `esc` closes.
`overcode journey [--json]` prints the same thing.

It is worked out from the [usage log](configuration.md#usage-log) and from
what your agents show (a standing order set, an agent launched by an agent),
so something you set up another way still counts. Nothing about progress is
stored: turn the usage log off and the journey only sees the latter.
Unused capabilities slip back one level after `journey.decay_grace_days`
(30) and one more each `journey.decay_step_days` (45), never below "tried".

The panel never pops up by itself. If you'd like the occasional tip, turn
on the mentor (off by default):

```yaml
journey:
  mentor: occasional   # off (default) | occasional | coach
```

A tip replaces the footer line for up to 90 seconds, only when you've been
idle for 5 s, nothing is open and no agent is waiting on you. It suggests
one thing the journey shows you haven't found yet, or a key for something
you do the long way. `occasional` gives at most one per TUI run, 30 minutes
apart; `coach` up to four, 10 minutes apart. Doing what a tip suggests (or
opening `u`) makes tips a little more frequent. Letting one pass makes them
less frequent and snoozes that tip for a week. After your first month only
the single most useful tip is offered. New achievements get one toast each.
Achievements already earned when you first turn the mentor on are recorded
silently. The mentor's memory is `~/.overcode/journey_state.json`.

## The Overagent

Press `e` to talk to overcode itself. The overagent is a Claude Code agent
that knows overcode: ask it how to do something, why a column says `n/a`,
what you could be doing faster, or to change things ("hide cost and show
branch", "sort by status", "restart every dead agent").

It is an ordinary agent row, launched with the `overagent` backend the first
time you press `e`, in `~/.overcode`, named `overagent`. Its name is pink in
the list (underlined in monochrome) so it stands out from your agents. Later
presses focus it; in `overcode tmux` the bottom pane switches to it and takes
the keyboard.
You can also start one yourself: `overcode launch -n helper -B overagent`.

What it can do without asking: read overcode's state, change what the TUI
shows (`overcode view`, see the [CLI reference](cli-reference.md#view-commands)),
read your usage summary, and edit `~/.overcode/config.yaml`. Everything else
(kill, restart, launch, send, budgets) asks first, and it never runs with
permissions bypassed. It resolves "this" from what you have focused, and
when it suggests a key it lights it up in your TUI.

It always has the `overcode-configurator` skill, loaded as a plugin for its
own session only (`~/.overcode/overagent/plugin`). Nothing is added to
`~/.claude/skills`, so your other Claude sessions don't see it, and which
overcode skills you install globally (`overcode skills install`) stays up
to you.

## Tips

- **Quick attention**: Press `b` repeatedly to cycle through all agents needing attention
- **Approve quickly**: `Enter` sends Enter to approve permission prompts
- **Numbered options**: Press `1-5` to quickly select menu options
- **Bulk sleep**: Use `z` to sleep agents you're not actively using—they won't count toward stats
- **Watch from another machine**: Run "API server (sisters)" from the `/` palette to start the API server, then add this machine as a sister on the other one
