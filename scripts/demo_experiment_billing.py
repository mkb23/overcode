#!/usr/bin/env python3
"""Acceptance demo: experiment billing phase A, end to end, against real OpenAI.

Everything runs in a fresh temp dir (OVERCODE_DIR / OVERCODE_STATE_DIR), on a
private tmux socket and a private gateway port: your real ~/.overcode, config
and tmux sessions are never touched. Needs OPENAI_API_KEY (real calls to
gpt-4o-mini, a few tokens each: well under a cent in all).

    python scripts/demo_experiment_billing.py            # prints PASS/FAIL per step
    python scripts/demo_experiment_billing.py --keep     # keep the temp dir to look at

Steps:
  1. start `overcode gateway serve` and the monitor daemon on the temp state
  2. launch a parent (budget $0.05) and a child under it (shell backend: no
     agent CLI, no model spend), both with the gateway env
  3. agent token: from the child's own pane, a gpt-4o-mini call, plain and
     streamed, on the token it inherited; synced as llm spend on the child,
     inside the parent's subtree
  4. sub-token: `overcode spend token --sub helper`, a call on it, billed to
     that sub-token; linked to a subagent through a *synthetic* hook event
     (a real Claude subagent is impractical here)
  5. rental: `spend record --resource gpu-test --rate 2.40/h --period <t>/30s
     --category compute` twice: lands once
  6. budget: a `spend record --usd` takes the tree over $0.05; the gateway
     answers the child's next call 429 overcode_budget_exceeded and `spend
     record` exits 3
  7. output: `overcode billing`, `overcode list --ext`/`--ext-split`, the EXT
     hover text and a headless TUI render with the expanded columns
  8. the real API cost, from the gateway's usage log priced by pricing.py
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
RESULTS: list = []
COST_CAP = 0.01

CALL_PY = r'''
import json, os, sys, urllib.request, urllib.error
base, key = os.environ["OPENAI_BASE_URL"].rstrip("/"), os.environ["OPENAI_API_KEY"]
stream = sys.argv[1] == "stream"
body = {"model": "gpt-4o-mini", "max_tokens": 5,
        "messages": [{"role": "user", "content": "Say hi."}]}
if stream:
    body["stream"] = True
req = urllib.request.Request(base + "/chat/completions", data=json.dumps(body).encode(),
                             headers={"Content-Type": "application/json",
                                      "Authorization": "Bearer " + key})
out = {"key_is_token": key.startswith("ocg_")}
try:
    with urllib.request.urlopen(req, timeout=60) as r:
        text = r.read().decode()
        out["status"] = r.status
        out["text"] = text[-300:]
except urllib.error.HTTPError as e:
    out["status"] = e.code
    out["text"] = e.read().decode()[:500]
with open(sys.argv[2], "w") as f:
    json.dump(out, f)
'''


def step(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok))
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f"\n       {detail}" if detail else ""), flush=True)
    return ok


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Demo:
    def __init__(self, root: Path):
        self.root = root
        self.port = free_port()
        self.gw_url = f"http://127.0.0.1:{self.port}"
        self.socket = f"ocdemo{os.getpid()}"
        self.procs: list = []
        bin_dir = root / "bin"
        bin_dir.mkdir()
        shim = bin_dir / "overcode"
        shim.write_text(f"#!/bin/sh\nPYTHONPATH={SRC} exec {sys.executable} -m overcode.cli \"$@\"\n")
        shim.chmod(0o755)
        (root / "call.py").write_text(CALL_PY)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("OVERCODE_") and k not in ("TMUX", "TMUX_PANE", "WEFT_ACTOR")}
        env.update({
            "OVERCODE_DIR": str(root / "overcode"),
            "OVERCODE_STATE_DIR": str(root / "state"),
            "OVERCODE_TMUX_SOCKET": self.socket,
            "OVERCODE_GATEWAY_KEY": secrets.token_hex(24),
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "PYTHONPATH": str(SRC),
            # The child is a plain bash with no rc files: an rc that exports
            # OPENAI_API_KEY would put the real key back over the token (the
            # gateway refuses that with 401; docs/experiment-billing.md)
            "SHELL": "/bin/bash",
            "HOME": os.environ.get("HOME", ""),
        })
        self.env = env
        # This process too (it imports overcode): never the real state
        os.environ.clear()
        os.environ.update(env)
        (root / "overcode").mkdir()
        (root / "overcode" / "config.yaml").write_text(
            "billing:\n"
            "  gateway:\n"
            f"    url: {self.gw_url}\n"
            "    admin_key_env: OVERCODE_GATEWAY_KEY\n"
            "    env:\n"
            f"      OPENAI_BASE_URL: {self.gw_url}/v1\n"
            "      OPENAI_API_KEY: \"{token}\"\n"
            "    sync_seconds: 5\n")

    # -- helpers ----------------------------------------------------------

    def oc(self, *args, check=False, input=None, timeout=120) -> subprocess.CompletedProcess:
        done = subprocess.run(["overcode", *args], env=self.env, capture_output=True, text=True,
                              input=input, timeout=timeout)
        if check and done.returncode != 0:
            raise RuntimeError(f"overcode {' '.join(args)}: exit {done.returncode}\n"
                               f"{done.stdout}\n{done.stderr}")
        return done

    def spawn(self, *args, log: str):
        f = open(self.root / log, "w")
        proc = subprocess.Popen(["overcode", *args], env=self.env, stdout=f, stderr=subprocess.STDOUT,
                                start_new_session=True)
        self.procs.append(proc)
        return proc

    def sync(self) -> dict:
        deadline = time.time() + 30
        while time.time() < deadline:
            done = self.oc("spend", "sync", "--json")
            if done.returncode == 0 and done.stdout.strip().startswith("{"):
                return json.loads(done.stdout)
            time.sleep(0.5)  # the daemon's sync holds the lock: try again
        raise RuntimeError(f"spend sync: {done.stdout} {done.stderr}")

    def sessions(self) -> dict:
        code = ("import json; from overcode.session_manager import SessionManager; "
                "print(json.dumps({s.name: {'id': s.id, 'budget': s.cost_budget_usd, "
                "'stats': s.stats.to_dict(), 'parent': s.parent_session_id} "
                "for s in SessionManager().list_sessions()}))")
        done = subprocess.run([sys.executable, "-c", code], env=self.env, capture_output=True,
                              text=True, timeout=60)
        return json.loads(done.stdout)

    def in_pane(self, agent: str, command: str, out: Path, deadline_s: float = 60) -> dict:
        """Run ``command`` in the agent's own pane (its env); wait for ``out``."""
        self.oc("send", agent, command, check=True)
        end = time.time() + deadline_s
        while time.time() < end:
            if out.exists() and out.stat().st_size:
                time.sleep(0.2)
                return json.loads(out.read_text())
            time.sleep(0.3)
        raise RuntimeError(f"no output from {agent}'s pane after {deadline_s}s")

    def call_direct(self, token: str, stream: bool = False) -> tuple:
        body = {"model": "gpt-4o-mini", "max_tokens": 5,
                "messages": [{"role": "user", "content": "Say hi."}], "stream": stream}
        req = urllib.request.Request(self.gw_url + "/v1/chat/completions",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              "Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def usage_log(self) -> list:
        path = self.root / "gateway" / "usage.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def stop(self) -> None:
        for proc in self.procs:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        self.oc("monitor-daemon", "stop", timeout=30)
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True)

    # -- the steps --------------------------------------------------------

    def run(self) -> None:
        # 1. gateway + daemon
        self.spawn("gateway", "serve", "--port", str(self.port), "--state-dir",
                   str(self.root / "gateway"), log="gateway.log")
        sys.path.insert(0, str(SRC))
        from overcode.gateway_server import wait_ready
        ok = wait_ready(self.gw_url, 15)
        step("1a gateway serve answers on a private port", ok, f"{self.gw_url}")
        if not ok:
            print((self.root / "gateway.log").read_text())
            return
        self.spawn("monitor-daemon", "start", "-i", "2", log="daemon.log")
        time.sleep(2)
        step("1b monitor daemon started on the temp state",
             all(p.poll() is None for p in self.procs), f"log: {self.root / 'daemon.log'}")

        # 2. parent with a budget, child under it
        lead = self.oc("launch", "--name", "demo-lead", "-B", "shell", "--budget", "0.05",
                       "--billing-code", "demo-exp", "--no-parent")
        child = self.oc("launch", "--name", "demo-child", "-B", "shell", "--parent", "demo-lead",
                        "--backend-arg=--norc", "--backend-arg=--noprofile")
        s = self.sessions()
        ok = (lead.returncode == 0 and child.returncode == 0 and "demo-child" in s
              and s["demo-child"]["parent"] == s["demo-lead"]["id"])
        step("2  parent (budget $0.05) and child launched with the gateway env", ok,
             (lead.stdout + lead.stderr + child.stdout + child.stderr).strip()[:400])
        if not ok:
            return
        lead_id, child_id = s["demo-lead"]["id"], s["demo-child"]["id"]
        time.sleep(1.5)  # the shells settle
        self.sync()  # allowances out

        # 3. agent-token calls from the child's own pane
        plain = self.in_pane("demo-child", f"python3 {self.root}/call.py plain {self.root}/c1.json",
                             self.root / "c1.json")
        streamed = self.in_pane("demo-child", f"python3 {self.root}/call.py stream {self.root}/c2.json",
                                self.root / "c2.json")
        step("3a the child's pane calls with the token it inherited (plain + streamed)",
             plain.get("status") == 200 and streamed.get("status") == 200
             and plain.get("key_is_token") and "[DONE]" in streamed.get("text", ""),
             f"plain {plain.get('status')}, streamed {streamed.get('status')}")
        counts = self.sync()
        s = self.sessions()
        cst = s["demo-child"]["stats"]
        log = self.usage_log()
        step("3b synced as llm spend on the child; the gateway log has both calls",
             len(log) == 2 and cst["external_by_category"].get("llm", 0) > 0
             and cst["external_direct_usd"] > 0,
             f"{counts['events']} events; child external ${cst['external_cost_usd']:.6f} "
             f"by category {cst['external_by_category']}; log tokens "
             f"{[(e['input_tokens'], e['output_tokens']) for e in log]}")
        subtree = self.subtree(lead_id)
        step("3c inside the parent's subtree spend", subtree >= cst["external_cost_usd"] > 0,
             f"lead's subtree (charged, evals included): ${subtree:.6f}")

        # 4. a sub-token
        tok = self.oc("spend", "token", "--sub", "helper", "--agent", "demo-child").stdout.strip()
        status, _ = self.call_direct(tok)
        self.sync()
        s = self.sessions()
        by_sub = s["demo-child"]["stats"]["external_by_sub"]
        from overcode import swarm
        subs, sw = swarm.apply_parent_event({}, {}, "PreToolUse", "Agent",
                                            {"prompt": f"Run the eval with OPENAI_API_KEY={tok}"},
                                            {"tool_use_id": "toolu_demo"}, time.time())
        subs, sw = swarm.apply_subagent_event(subs, sw, "SubagentStart", "a0demo",
                                              {"agent_type": "general-purpose"}, time.time() + 1)
        rows, _ = swarm.virtual_rows(child_id, {"subagents": subs, "swarm": sw}, time.time() + 2,
                                     30, ext_by_sub=by_sub)
        member = rows.get(f"{child_id}/sa/a0demo", {})
        step("4  sub-token call billed to its subagent (linked by a synthetic hook event)",
             tok.startswith("ocg_") and ".helper." in tok and status == 200
             and by_sub.get("helper", {}).get("llm", 0) > 0 and member.get("ext_usd"),
             f"sub-token spend {by_sub}; subagent row ext_usd={member.get('ext_usd')}")

        # 5. a rental, recorded twice
        start = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(microsecond=0)
        period = f"{start.isoformat().replace('+00:00', 'Z')}/30s"
        rent = ["spend", "record", "--resource", "gpu-test", "--rate", "2.40/h", "--period", period,
                "--category", "compute", "--agent", "demo-child", "--json"]
        first, again = self.oc(*rent), self.oc(*rent)
        a, b = json.loads(first.stdout or "{}"), json.loads(again.stdout or "{}")
        s = self.sessions()
        compute = s["demo-child"]["stats"]["external_by_category"].get("compute", 0)
        step("5  rental: same period twice lands once ($2.40/h x 30s = $0.02)",
             first.returncode == 0 and abs(a.get("cost", 0) - 0.02) < 1e-9 and b.get("duplicate")
             and abs(compute - 0.02) < 1e-9,
             f"first ${a.get('cost')}, second duplicate={b.get('duplicate')}; compute ${compute}")

        # 6. over budget
        over = self.oc("spend", "record", "--usd", "0.04", "--category", "storage",
                       "--agent", "demo-lead", "--note", "dataset bucket")
        self.sync()  # the allowance push now says the tree is spent
        status, body = self.call_direct(self.sessions_token(child_id))
        try:
            err = json.loads(body)["error"]
        except (ValueError, KeyError, TypeError):
            err = {}
        more = self.oc("spend", "record", "--usd", "0.001", "--agent", "demo-child")
        step("6  tree over budget: gateway 429 overcode_budget_exceeded; spend record exits 3",
             over.returncode == 3 and status == 429 and err.get("type") == "overcode_budget_exceeded"
             and more.returncode == 3,
             f"record exit {over.returncode}/{more.returncode}; gateway {status}: "
             f"{err.get('message', body[:200])}")

        # 7. output
        billing = self.oc("billing")
        print(billing.stdout)
        step("7a overcode billing: own vs external, by category",
             "external" in billing.stdout and "compute" in billing.stdout
             and "storage" in billing.stdout and "llm" in billing.stdout)
        # Both agents are shell rows with no model: their own spend, and the
        # code's own (non-external) spend, must be exactly $0. A Claude
        # background session in the repo they sit in once leaked in here
        # by directory (fixed: claude_bg.FleetAgent.by_place)
        codes = json.loads(self.oc("billing", "--json").stdout)["codes"]
        code = next(c for c in codes.values() if c.get("name") == "demo-exp")
        own_code = code["cost"] - code.get("ext_cost", 0.0)
        s = self.sessions()
        own_agents = {n: s[n]["stats"]["estimated_cost_usd"] for n in ("demo-lead", "demo-child")}
        step("7b own spend is $0: both agents and the code's own total",
             all(v == 0 for v in own_agents.values()) and abs(own_code) < 1e-12
             and not code.get("background"),
             f"agents' own {own_agents}; code own ${own_code:.6f}, agents {code.get('agents')}, "
             f"background {code.get('background')}, external ${code.get('ext_cost', 0):.6f}")
        wide = dict(self.env, COLUMNS="250")
        lst = subprocess.run(["overcode", "list", "--low", "--ext"], env=wide, capture_output=True,
                             text=True, timeout=120)
        split = subprocess.run(["overcode", "list", "--low", "--ext-split"], env=wide,
                               capture_output=True, text=True, timeout=120)
        print(lst.stdout)
        print(split.stdout)
        cats = {"STORAG", "COMPUT", "OTHER", "LLM"}  # the four categories with data
        heads = split_headers(split.stdout)
        step("7c overcode list --ext-split: exactly one column per category, no +N",
             "EXT" in split_headers(lst.stdout) and cats <= heads
             and not any(h.startswith(("EXT", "+")) for h in heads),
             f"--ext-split headers: {sorted(heads)}")
        tui = subprocess.run([sys.executable, "-c", TUI_RENDER], env=self.env, capture_output=True,
                             text=True, timeout=120)
        print(tui.stdout[-3000:])
        expanded = tui.stdout.split("--- TUI columns, expanded ---")[-1].splitlines()[1:2]
        theads = split_headers("\n".join(expanded))
        step("7d TUI: EXT hover split and exactly the four category columns (headless render)",
             tui.returncode == 0 and "External spend" in tui.stdout and "Not included in $" in tui.stdout
             and cats <= theads and not any(h.startswith(("EXT", "+")) for h in theads),
             f"expanded headers: {sorted(theads)} {tui.stderr.strip()[-400:]}")

        # 8. what it cost
        from overcode.gateway_server import price_usage
        total = sum(price_usage(e["model"], e) for e in self.usage_log())
        step(f"8  real API cost ${total:.6f} (< ${COST_CAP})", total < COST_CAP,
             f"{len(self.usage_log())} calls metered")

    def subtree(self, agent_id: str) -> float:
        code = ("from overcode.session_manager import SessionManager as M; m = M(); "
                "s = m._locked_state().__enter__(); "
                f"print(M._subtree_spend({agent_id!r}, s))")
        done = subprocess.run([sys.executable, "-c", code], env=self.env, capture_output=True,
                              text=True, timeout=60)
        return float(done.stdout.strip() or 0)

    def sessions_token(self, agent_id: str) -> str:
        code = ("from overcode.gateway import token_for; from overcode.paths import ledger_dir; "
                f"print(token_for(ledger_dir(), {agent_id!r}))")
        return subprocess.run([sys.executable, "-c", code], env=self.env, capture_output=True,
                              text=True, timeout=60).stdout.strip()


# A headless render of the agent table (the TUI's column code, its EXT hover
# and the expanded columns), from the temp state's sessions.json
TUI_RENDER = r'''
from rich.console import Console
from overcode.session_manager import SessionManager
from overcode.summary_columns import (FleetRow, build_cli_context, compute_column_widths,
    compute_fleet_flags, pad_and_join_cells, render_header_cells, render_summary_cells,
    resolve_column_visible, SUMMARY_COLUMNS, COLUMNS_BY_ID)
from overcode.columns.hover import hover_eval_cost
console = Console(width=200, force_terminal=False, color_system=None)
sessions = SessionManager().list_sessions()
fleet = compute_fleet_flags(FleetRow(session=s, status="waiting_user") for s in sessions)
for label, overrides in (("EXT", {"cost": True, "eval_cost": True}),
                         ("expanded", {"cost": True, "eval_cost": True, "ext_split": True})):
    def col_filter(col, overrides=overrides):
        return resolve_column_visible(col, "low", overrides) or col.id in overrides and \
            resolve_column_visible(col, "full", overrides)
    ctxs = [build_cli_context(session=s, stats=s.stats, claude_stats=None, git_diff_stats=None,
                              status="waiting_user", bg_bash_count=0, live_sub_count=0,
                              fleet=fleet, summary_detail="low", max_name_width=12) for s in sessions]
    for c in ctxs:
        c.show_cost = "cost"
    cells = [render_summary_cells(c, column_filter=col_filter) for c in ctxs]
    widths = compute_column_widths(cells)
    console.print(f"--- TUI columns, {label} ---")
    console.print(render_header_cells(column_filter=col_filter, column_widths=widths, fleet=fleet))
    for line in (pad_and_join_cells(r, widths) for r in cells):
        console.print(line)
for c in ctxs:
    hover = hover_eval_cost(c)
    if hover is not None:
        console.print(f"--- EXT hover: {c.session.name} ---")
        console.print(hover)
'''


def split_headers(text: str) -> set:
    """The header words of a rendered table (its line starting with the ST column)."""
    for line in text.splitlines():
        if line.strip().startswith("ST ") or " ST " in line[:12]:
            return set(line.split())
    return set()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--keep", action="store_true", help="keep the temp dir")
    args = parser.parse_args()
    if not os.environ.get("OPENAI_API_KEY"):
        print("[FAIL] OPENAI_API_KEY is not set: the demo calls the real API")
        return 1
    if not shutil.which("tmux"):
        print("[FAIL] tmux is not installed")
        return 1
    root = Path(tempfile.mkdtemp(prefix="oc-billing-demo-"))
    print(f"temp state: {root}\n")
    demo = Demo(root)
    try:
        demo.run()
    except Exception as e:  # a step that could not even run
        step("demo aborted", False, f"{type(e).__name__}: {e}")
    finally:
        demo.stop()
        if not args.keep:
            shutil.rmtree(root, ignore_errors=True)
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} steps passed"
          + (f"; failed: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
