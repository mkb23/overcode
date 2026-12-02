#!/usr/bin/env python3
"""Acceptance demo: experiment billing (phase A + A.1), end to end.

Everything runs in a fresh temp dir (OVERCODE_DIR / OVERCODE_STATE_DIR), on a
private tmux socket and private ports: your real ~/.overcode, config and tmux
sessions are never touched, and no key is ever printed. No shell profile and
no OVERCODE_GATEWAY_KEY: `overcode gateway setup` makes the secrets.

    python scripts/demo_experiment_billing.py              # direct: gateway -> OpenAI (your key)
    python scripts/demo_experiment_billing.py --chained    # gateway -> fake corp AIGW (HTTPS) -> OpenAI
    python scripts/demo_experiment_billing.py --canned     # gateway -> fake AIGW that answers itself
    python scripts/demo_experiment_billing.py --keep       # keep the temp dir to look at

Modes:
  direct   `gateway setup --key-from-env OPENAI_API_KEY`: the home recipe.
  chained  a fake AIGW on 127.0.0.1 over HTTPS with a self-signed CA (passed
           as --ca-bundle). It holds the real OPENAI_API_KEY and forwards to
           OpenAI; it REJECTS any request carrying Authorization or x-api-key,
           which proves `auth: none` strips the agents' tokens. overcode's own
           processes never see OPENAI_API_KEY. The corp recipe.
  canned   as chained, but the AIGW answers with canned, realistic responses
           (usage included, streamed and not): no key, no network. For a
           container or CI.

Steps:
  0  (chained/canned) the fake AIGW is up and refuses a request with credentials
  1  `gateway setup` from scratch (+ upstream check), the daemon adopts the
     gateway, `gateway status`, and the daemon restarts it after a kill -9
  2  a parent (budget $0.05) and a child under it (shell backend: no agent
     CLI, no model spend), both with the gateway env
  3  from the child's own pane, gpt-4o-mini calls (plain and streamed) on the
     token it inherited; synced as llm spend on the child, in the parent's
     subtree; `overcode spend run --agent` from outside (cron-style) too;
     (chained/canned) the AIGW saw every call and never a credential
  4  a sub-token: `spend token --sub helper`, billed to it, linked to a
     subagent through a *synthetic* hook event
  5  a mounted key file: `gateway setup --key-file` (direct: bearer to OpenAI;
     chained/canned: `--auth header` to an AIGW that now requires that header);
     the gateway restarts with it and calls still work
  6  a rental recorded twice lands once
  7  budget: the tree goes over $0.05: 429 overcode_budget_exceeded, exit 3
  8  output: `overcode billing`, `overcode list --ext`/`--ext-split`, the EXT
     hover and a headless render with the expanded columns
  9  the real API cost (canned: the canned tokens' notional price, $0 spent)
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


# ── the fake corp AI gateway ("AIGW") ───────────────────────────────────


def make_certs(directory: Path) -> tuple:
    """A throwaway CA and a 127.0.0.1 certificate it signed (openssl CLI)."""
    def run(*args):
        subprocess.run(["openssl", *args], cwd=directory, check=True, capture_output=True)

    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem",
        "-days", "2", "-subj", "/CN=fake corp AIGW CA",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "aigw.key", "-out", "aigw.csr",
        "-subj", "/CN=127.0.0.1")
    (directory / "ext").write_text(
        "subjectAltName=IP:127.0.0.1,DNS:localhost\nbasicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n"
        "authorityKeyIdentifier=keyid,issuer\nsubjectKeyIdentifier=hash\n")
    run("x509", "-req", "-in", "aigw.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
        "-CAcreateserial", "-out", "aigw.pem", "-days", "2", "-extfile", "ext")
    return directory / "ca.pem", directory / "aigw.pem", directory / "aigw.key"


def canned_chat(body: dict) -> dict:
    """A realistic chat completion, as OpenAI would answer gpt-4o-mini."""
    words = sum(len(str(m.get("content", "")).split()) for m in body.get("messages") or [])
    return {"id": "chatcmpl-canned", "object": "chat.completion", "created": int(time.time()),
            "model": "gpt-4o-mini-2024-07-18", "system_fingerprint": "fp_canned",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "Hi!", "refusal": None}}],
            "usage": {"prompt_tokens": 8 + words, "completion_tokens": 3,
                      "total_tokens": 11 + words,
                      "prompt_tokens_details": {"cached_tokens": 0, "audio_tokens": 0},
                      "completion_tokens_details": {"reasoning_tokens": 0}}}


class FakeAIGW:
    """A corp AI gateway stand-in: HTTPS, adds its own credentials, rejects callers' ones.

    ``forward_key`` set: forwards to the real OpenAI API with that key.
    Unset: answers itself (canned). ``required_header``, once set, must be
    present with its value (a gateway that wants a token of its own).
    """

    def __init__(self, cert: Path, key: Path, forward_key: str = ""):
        self.forward_key = forward_key
        self.required_header = None  # (name, value)
        self.seen: list = []         # (method, path, had credentials)
        self.rejected = 0
        aigw = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def _json(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else None
                creds = bool(self.headers.get("Authorization") or self.headers.get("x-api-key"))
                aigw.seen.append((method, self.path, creds))
                if creds:
                    aigw.rejected += 1
                    return self._json(403, {"error": {"type": "aigw_credentials_refused",
                                                      "message": "fake AIGW: callers must not "
                                                                 "send credentials"}})
                if aigw.required_header:
                    name, value = aigw.required_header
                    if self.headers.get(name) != value:
                        aigw.rejected += 1
                        return self._json(401, {"error": {"message": f"fake AIGW: {name} required"}})
                if aigw.forward_key:
                    return self._forward(method, body)
                if self.path.startswith("/v1/models"):
                    return self._json(200, {"object": "list", "data": [
                        {"id": "gpt-4o-mini", "object": "model", "owned_by": "system"}]})
                if self.path.startswith("/v1/chat/completions") and body:
                    request = json.loads(body)
                    reply = canned_chat(request)
                    if not request.get("stream"):
                        return self._json(200, reply)
                    return self._stream(reply, (request.get("stream_options") or {})
                                        .get("include_usage") is True)
                return self._json(404, {"error": {"message": "fake AIGW: unknown path"}})

            def _stream(self, reply, include_usage):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                base = {k: reply[k] for k in ("id", "created", "model", "system_fingerprint")}
                base["object"] = "chat.completion.chunk"
                for delta, finish in (({"role": "assistant", "content": ""}, None),
                                      ({"content": "Hi"}, None), ({"content": "!"}, None),
                                      ({}, "stop")):
                    chunk = {**base, "choices": [{"index": 0, "delta": delta,
                                                  "finish_reason": finish}]}
                    if include_usage:
                        chunk["usage"] = None
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                if include_usage:
                    self.wfile.write(f"data: {json.dumps({**base, 'choices': [], 'usage': reply['usage']})}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")

            def _forward(self, method, body):
                request = urllib.request.Request("https://api.openai.com" + self.path, data=body,
                                                 method=method)
                for name in ("Content-Type", "Accept"):
                    if self.headers.get(name):
                        request.add_header(name, self.headers[name])
                request.add_header("Authorization", f"Bearer {aigw.forward_key}")
                try:
                    response = urllib.request.urlopen(request, timeout=60)
                except urllib.error.HTTPError as e:
                    response = e
                with response:
                    status = getattr(response, "status", None) or response.getcode()
                    self.send_response(status)
                    self.send_header("Content-Type", response.headers.get("Content-Type") or "")
                    self.end_headers()
                    while True:
                        line = response.readline()
                        if not line:
                            break
                        self.wfile.write(line)
                        self.wfile.flush()

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.url = f"https://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def calls(self) -> list:
        return [s for s in self.seen if s[1].startswith("/v1/chat")]


class Demo:
    def __init__(self, root: Path, mode: str = "direct"):
        self.root = root
        self.mode = mode
        self.port = free_port()
        self.gw_url = f"http://127.0.0.1:{self.port}"
        self.socket = f"ocdemo{os.getpid()}"
        self.procs: list = []
        self.real_key = os.environ.get("OPENAI_API_KEY", "")
        self.aigw = None
        bin_dir = root / "bin"
        bin_dir.mkdir()
        shim = bin_dir / "overcode"
        shim.write_text(f"#!/bin/sh\nPYTHONPATH={SRC} exec {sys.executable} -m overcode.cli \"$@\"\n")
        shim.chmod(0o755)
        (root / "call.py").write_text(CALL_PY)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("OVERCODE_") and k not in ("TMUX", "TMUX_PANE", "WEFT_ACTOR")}
        if mode != "direct":
            # Chained: only the fake AIGW holds the real key; overcode never sees it
            env.pop("OPENAI_API_KEY", None)
        env.update({
            "OVERCODE_DIR": str(root / "overcode"),
            "OVERCODE_STATE_DIR": str(root / "state"),
            "OVERCODE_TMUX_SOCKET": self.socket,
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "PYTHONPATH": str(SRC),
            # The child is a plain bash with no rc files: an rc that exports
            # OPENAI_API_KEY would put the real key back over the token (the
            # gateway refuses that with 401; docs/experiment-billing.md)
            "SHELL": "/bin/bash",
            "HOME": os.environ.get("HOME", ""),
            "NO_PROXY": ",".join(filter(None, [os.environ.get("NO_PROXY"), "127.0.0.1,localhost"])),
        })
        self.env = env
        # This process too (it imports overcode): never the real state
        os.environ.clear()
        os.environ.update(env)
        (root / "overcode").mkdir()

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
        path = self.root / "overcode" / "gateway" / "usage.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def stop(self) -> None:
        for proc in self.procs:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        self.oc("monitor-daemon", "stop", timeout=30)
        pid = self.gateway_pid()  # the daemon stops it; this is the backstop
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        if self.aigw is not None:
            self.aigw.server.shutdown()
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True)

    # -- the steps --------------------------------------------------------

    def real_key_seen(self) -> bool:
        """Whether a real key reached overcode's config or secrets (canned: there is none)."""
        key = self.real_key
        if not key:
            return False
        for path in (self.root / "overcode").rglob("*"):
            try:
                if path.is_file() and key in path.read_text(errors="ignore"):
                    return True
            except OSError:
                pass
        return False

    def gateway_pid(self):
        info = self.root / "overcode" / "gateway" / "serve.json"
        try:
            return json.loads(info.read_text()).get("pid")
        except (OSError, ValueError):
            return None

    def wait_new_gateway(self, old_pid, deadline_s: float = 30.0):
        from overcode.gateway_server import wait_ready
        end = time.time() + deadline_s
        while time.time() < end:
            pid = self.gateway_pid()
            if pid and pid != old_pid and wait_ready(self.gw_url, 1):
                return pid
            time.sleep(0.3)
        return None

    def run(self) -> None:
        sys.path.insert(0, str(SRC))
        # 0. the fake AIGW
        if self.mode != "direct":
            ca, cert, key = make_certs(self.root)
            self.ca = ca
            self.aigw = FakeAIGW(cert, key, forward_key=self.real_key if self.mode == "chained" else "")
            context = ssl.create_default_context(cafile=str(ca))
            probe = urllib.request.Request(self.aigw.url + "/v1/models",
                                           headers={"Authorization": "Bearer sk-should-be-refused"})
            try:
                urllib.request.urlopen(probe, context=context, timeout=10)
                code = 200
            except urllib.error.HTTPError as e:
                code = e.code
            self.probes = len(self.aigw.seen)  # step 0's own credentialed probe
            step("0  fake AIGW up over HTTPS (self-signed CA); it refuses a caller's credentials",
                 code == 403, f"{self.aigw.url} ({'forwards to OpenAI with the real key' if self.aigw.forward_key else 'canned answers'}); "
                 f"a request with Authorization got {code}")

        # 1. setup from scratch, the daemon, supervision
        if self.mode == "direct":
            setup = ["--key-from-env", "OPENAI_API_KEY"]
        else:
            setup = ["--upstream-url", self.aigw.url, "--auth", "none", "--ca-bundle", str(self.ca)]
        done = self.oc("gateway", "setup", *setup, "--port", str(self.port), "--json", timeout=60)
        try:
            out = json.loads(done.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            out = {}
        secrets_dir = self.root / "overcode" / "secrets"
        modes = {p.name: oct(p.stat().st_mode & 0o777) for p in secrets_dir.iterdir()} \
            if secrets_dir.exists() else {}
        ok = (done.returncode == 0 and out.get("started") and (out.get("upstream_check") or {}).get("ok")
              and oct(secrets_dir.stat().st_mode & 0o777) == "0o700"
              and all(m == "0o600" for m in modes.values())
              and "OVERCODE_GATEWAY_KEY" not in self.env)
        cfg_text = (self.root / "overcode" / "config.yaml").read_text()
        step("1a `gateway setup` from scratch: gateway up, upstream reachable, secrets 0600",
             ok, f"setup {' '.join(setup)}; upstream check {out.get('upstream_check')}; "
                 f"secrets {modes}; config:\n" + "\n".join("       | " + l for l in cfg_text.splitlines())
                 + (f"\n       stderr: {done.stderr[-500:]}" if not ok else ""))
        if not ok:
            return
        if self.mode == "direct" and self.real_key and self.real_key in (done.stdout + done.stderr + cfg_text):
            step("1a' the key is never printed or written to config", False)
        self.spawn("monitor-daemon", "start", "-i", "2", log="daemon.log")
        time.sleep(3)
        status = self.oc("gateway", "status", "--json")
        try:
            st = json.loads(status.stdout)
        except ValueError:
            st = {}
        step("1b monitor daemon started; it adopts the gateway; `gateway status`",
             all(p.poll() is None for p in self.procs) and st.get("up") and st.get("supervised")
             and (st.get("supervisor") or {}).get("gateway_pid") == st.get("pid"),
             f"status: up={st.get('up')} pid={st.get('pid')} supervised={st.get('supervised')} "
             f"upstream={(st.get('upstream') or {}).get('url')} auth={(st.get('upstream') or {}).get('auth')} "
             f"formats={(st.get('health') or {}).get('formats')}")
        old = self.gateway_pid()
        if old:
            os.kill(old, signal.SIGKILL)
        new = self.wait_new_gateway(old)
        step("1c kill -9 the gateway: the daemon restarts it", bool(new),
             f"pid {old} killed; now pid {new}")
        print(self.oc("gateway", "status").stdout)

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

        # spend run from outside any agent (cron, nohup): billed to the child
        before = len(self.usage_log())
        run = subprocess.run(["overcode", "spend", "run", "--agent", "demo-child", "--",
                              sys.executable, str(self.root / "call.py"), "plain",
                              str(self.root / "c3.json")],
                             env={k: v for k, v in self.env.items() if k != "OPENAI_API_KEY"},
                             capture_output=True, text=True, timeout=120)
        try:
            c3 = json.loads((self.root / "c3.json").read_text())
        except (OSError, ValueError):
            c3 = {}
        self.sync()
        after = self.usage_log()
        child_token = self.sessions_token(child_id)
        step("3d `overcode spend run --agent demo-child -- python call.py` (cron-style) is metered",
             run.returncode == 0 and c3.get("status") == 200 and c3.get("key_is_token")
             and len(after) == before + 1 and after[-1]["token"] == child_token,
             f"exit {run.returncode}, call {c3.get('status')}; usage events {before} -> {len(after)}"
             + (f" {run.stderr[-300:]}" if run.returncode else ""))
        if self.aigw is not None:
            calls = self.aigw.calls()
            step("3e every call went through the AIGW, none with a credential",
                 len(calls) >= 3 and not any(c for _, _, c in calls),
                 f"{len(calls)} chat calls reached {self.aigw.url}")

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

        # 5. a mounted key file (the devcontainer pattern): setup again
        key_file = self.root / "mounted-secret"
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT, 0o600)
        if self.mode == "direct":
            os.write(fd, self.real_key.encode())
            again = ["--key-file", str(key_file)]
        else:
            synthetic = secrets.token_hex(16)
            os.write(fd, synthetic.encode())
            self.aigw.required_header = ("X-Aigw-Key", synthetic)
            again = ["--key-file", str(key_file), "--auth", "header", "--header-name", "X-Aigw-Key"]
        os.close(fd)
        old_pid = self.gateway_pid()
        redo = self.oc("gateway", "setup", *again, "--json", timeout=60)
        try:
            out = json.loads(redo.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            out = {}
        new_pid = self.wait_new_gateway(old_pid, 15) or self.gateway_pid()
        status, _ = self.call_direct(self.sessions_token(child_id))
        st = json.loads(self.oc("gateway", "status", "--json").stdout or "{}")
        source = (st.get("upstream") or {}).get("key_source")
        step("5  `gateway setup --key-file` (a mounted secret): restarted, calls still work",
             redo.returncode == 0 and out.get("upstream_check", {}).get("ok") and new_pid != old_pid
             and status == 200 and source == f"file:{key_file}",
             f"setup {' '.join(again[:1] + ['<file>'] + again[2:])}; gateway pid {old_pid} -> {new_pid}; "
             f"call {status}; key from {source}")
        self.sync()

        # 6. a rental, recorded twice
        start = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(microsecond=0)
        period = f"{start.isoformat().replace('+00:00', 'Z')}/30s"
        rent = ["spend", "record", "--resource", "gpu-test", "--rate", "2.40/h", "--period", period,
                "--category", "compute", "--agent", "demo-child", "--json"]
        first, again = self.oc(*rent), self.oc(*rent)
        a, b = json.loads(first.stdout or "{}"), json.loads(again.stdout or "{}")
        s = self.sessions()
        compute = s["demo-child"]["stats"]["external_by_category"].get("compute", 0)
        step("6  rental: same period twice lands once ($2.40/h x 30s = $0.02)",
             first.returncode == 0 and abs(a.get("cost", 0) - 0.02) < 1e-9 and b.get("duplicate")
             and abs(compute - 0.02) < 1e-9,
             f"first ${a.get('cost')}, second duplicate={b.get('duplicate')}; compute ${compute}")

        # 7. over budget
        over = self.oc("spend", "record", "--usd", "0.04", "--category", "storage",
                       "--agent", "demo-lead", "--note", "dataset bucket")
        self.sync()  # the allowance push now says the tree is spent
        status, body = self.call_direct(self.sessions_token(child_id))
        try:
            err = json.loads(body)["error"]
        except (ValueError, KeyError, TypeError):
            err = {}
        more = self.oc("spend", "record", "--usd", "0.001", "--agent", "demo-child")
        step("7  tree over budget: gateway 429 overcode_budget_exceeded; spend record exits 3",
             over.returncode == 3 and status == 429 and err.get("type") == "overcode_budget_exceeded"
             and more.returncode == 3,
             f"record exit {over.returncode}/{more.returncode}; gateway {status}: "
             f"{err.get('message', body[:200])}")

        # 8. output
        billing = self.oc("billing")
        print(billing.stdout)
        step("8a overcode billing: own vs external, by category",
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
        step("8b own spend is $0: both agents and the code's own total",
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
        step("8c overcode list --ext-split: exactly one column per category, no +N",
             "EXT" in split_headers(lst.stdout) and cats <= heads
             and not any(h.startswith(("EXT", "+")) for h in heads),
             f"--ext-split headers: {sorted(heads)}")
        tui = subprocess.run([sys.executable, "-c", TUI_RENDER], env=self.env, capture_output=True,
                             text=True, timeout=120)
        print(tui.stdout[-3000:])
        expanded = tui.stdout.split("--- TUI columns, expanded ---")[-1].splitlines()[1:2]
        theads = split_headers("\n".join(expanded))
        step("8d TUI: EXT hover split and exactly the four category columns (headless render)",
             tui.returncode == 0 and "External spend" in tui.stdout and "Not included in $" in tui.stdout
             and cats <= theads and not any(h.startswith(("EXT", "+")) for h in theads),
             f"expanded headers: {sorted(theads)} {tui.stderr.strip()[-400:]}")

        # 9. what it cost
        from overcode.gateway_server import price_usage
        total = sum(price_usage(e["model"], e) for e in self.usage_log())
        if self.mode == "canned":
            step(f"9  canned tokens' notional price ${total:.6f}; nothing reached a real API",
                 not self.aigw.forward_key and not self.real_key_seen(),
                 f"{len(self.usage_log())} calls metered")
        else:
            step(f"9  real API cost ${total:.6f} (< ${COST_CAP})", total < COST_CAP,
                 f"{len(self.usage_log())} calls metered")
        if self.aigw is not None:
            calls = self.aigw.calls()
            through = self.aigw.seen[self.probes:]
            step("9b the AIGW never saw a credential from overcode's gateway",
                  bool(through) and not any(c for _, _, c in through)
                 and (self.mode != "chained" or not self.real_key_seen()),
                 f"{len(through)} requests through the gateway ({len(calls)} chat calls), "
                 f"none with Authorization or x-api-key"
                 + ("; the real key is in none of overcode's files" if self.mode == "chained" else ""))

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
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--chained", action="store_true",
                       help="gateway -> fake HTTPS AIGW (auth: none) -> the real OpenAI API")
    group.add_argument("--canned", action="store_true",
                       help="gateway -> fake HTTPS AIGW that answers itself (no key, no network)")
    args = parser.parse_args()
    mode = "chained" if args.chained else "canned" if args.canned else "direct"
    if mode != "canned" and not os.environ.get("OPENAI_API_KEY"):
        print("[FAIL] OPENAI_API_KEY is not set: this mode calls the real API (try --canned)")
        return 1
    if mode != "direct" and not shutil.which("openssl"):
        print("[FAIL] the fake AIGW's certificates need the openssl CLI")
        return 1
    if not shutil.which("tmux"):
        print("[FAIL] tmux is not installed")
        return 1
    root = Path(tempfile.mkdtemp(prefix="oc-billing-demo-"))
    print(f"temp state: {root}  (mode: {mode})\n")
    demo = Demo(root, mode)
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
