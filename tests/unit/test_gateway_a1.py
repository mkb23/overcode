"""Experiment billing A.1 (increment 1): file secrets, ``gateway: local`` defaults,
the chained upstream (auth none/bearer/header, extra headers, CA bundle,
proxies), supervision, ``gateway setup``/``status``, ``spend run``.

Synthetic keys, a fake upstream on localhost, certificates made per run.
"""

import json
import os
import shutil
import ssl
import stat
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from overcode import config, secrets_store
from overcode.cli import app
from overcode.gateway import admin_key, token_env, worker_env
from overcode.gateway_server import (EXIT_ALREADY_SERVED, EXIT_CONFIG, GatewayState,
                                     ServeLockHeld, Upstream, UpstreamError, _hold_serve_lock,
                                     config_fingerprint, make_server, read_serve_info, run,
                                     serve_from_config, serve_lock_held, upstream_from_config)
from overcode.gateway_supervisor import GatewaySupervisor

runner = CliRunner()
ADMIN = "admin-test-key"
TOKEN = "ocg_agent-1.0123456789abcdef0123456789abcdef"
UPSTREAM_KEY = "sk-synthetic-upstream"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("OVERCODE_") and key not in ("OVERCODE_DIR", "OVERCODE_TMUX_SOCKET"):
            monkeypatch.delenv(key, raising=False)
    for key in ("OPENAI_API_KEY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "HTTP_PROXY",
                "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy",
                "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OVERCODE_DIR", str(tmp_path / "oc"))
    monkeypatch.setenv("OVERCODE_STATE_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "oc" / "config.yaml")
    config._clear_config_cache()
    yield
    config._clear_config_cache()


def _config(text: str) -> None:
    path = config.CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    config._clear_config_cache()


# ── a fake upstream ─────────────────────────────────────────────────────


class Recorder(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    seen: list = []

    def log_message(self, *a):
        pass

    def _reply(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        type(self).seen.append({"path": self.path, "headers": {k.lower(): v for k, v in
                                                              self.headers.items()},
                                "body": body})
        data = json.dumps({"model": "gpt-4o-mini", "data": [],
                           "usage": {"prompt_tokens": 7, "completion_tokens": 3}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _reply


def _serve(server):
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    return server


@pytest.fixture
def upstream():
    Recorder.seen = []
    server = _serve(ThreadingHTTPServer(("127.0.0.1", 0), Recorder))
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _gateway(tmp_path, up: Upstream):
    state = GatewayState(tmp_path / "gw", pricer=lambda m, f: 0.001)
    state.put_allowances([{"token": TOKEN, "agent_id": "agent-1", "limit_usd": None}])
    server = _serve(make_server(state, port=0, upstream=up, admin_key=ADMIN))
    return server, f"http://127.0.0.1:{server.server_address[1]}", state


def _call(url, headers, path="/v1/chat/completions"):
    request = urllib.request.Request(url + path, method="POST",
                                     data=json.dumps({"model": "gpt-4o-mini"}).encode(),
                                     headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(request, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


# ── secrets ─────────────────────────────────────────────────────────────


class TestSecrets:
    def test_store_modes_and_atomic_write(self):
        path = secrets_store.write("gateway-upstream", "sk-abc\n")
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert secrets_store.read("gateway-upstream") == "sk-abc"
        assert not [p for p in path.parent.iterdir() if p.name.startswith(".")]

    def test_ensure_generates_once(self):
        first = secrets_store.ensure(secrets_store.GATEWAY_ADMIN)
        assert len(first) == 48 and secrets_store.ensure(secrets_store.GATEWAY_ADMIN) == first
        assert stat.S_IMODE(secrets_store.path_of(secrets_store.GATEWAY_ADMIN).stat().st_mode) == 0o600

    def test_resolve_order_and_sources(self, tmp_path):
        mounted = tmp_path / "mounted"
        mounted.write_text("from-file\n")
        secrets_store.write("s", "from-store")
        env = {"VAR": "from-env"}
        assert secrets_store.resolve(file=str(mounted), env="VAR", store="s", environ=env) == \
            ("from-file", f"file:{mounted}")
        assert secrets_store.resolve(env="VAR", store="s", environ=env) == ("from-env", "env:VAR")
        assert secrets_store.resolve(env="VAR", store="s", environ={}) == ("from-store", "store:s")
        assert secrets_store.resolve(env="NOPE", store="missing", environ={}) == (None, "none")

    def test_errors_never_hold_the_value(self, tmp_path):
        with pytest.raises(secrets_store.SecretError) as e:
            secrets_store.read_file(tmp_path / "absent")
        assert "does not exist" in str(e.value)
        empty = tmp_path / "empty"
        empty.write_text("  \n")
        with pytest.raises(secrets_store.SecretError, match="empty"):
            secrets_store.read_file(empty)

    def test_permission_problems(self):
        secrets_store.write("a", "x")
        assert secrets_store.permission_problems() == []
        os.chmod(secrets_store.path_of("a"), 0o644)
        os.chmod(secrets_store.secrets_dir(), 0o755)
        problems = secrets_store.permission_problems()
        assert any("should be 700" in p for p in problems)
        assert any("should be 600" in p for p in problems)
        assert not any("x" == p for p in problems)

    def test_admin_key_from_store_with_no_env(self):
        cfg = {"admin_key_env": "OVERCODE_GATEWAY_KEY", "admin_key_file": None}
        key = admin_key(cfg, env={})
        assert key == secrets_store.read(secrets_store.GATEWAY_ADMIN)
        assert admin_key(cfg, env={"OVERCODE_GATEWAY_KEY": "legacy"}) == "legacy"


# ── config ──────────────────────────────────────────────────────────────


class TestConfig:
    def test_one_line_local(self):
        _config("billing:\n  gateway: local\n")
        cfg = config.get_gateway_config()
        assert cfg["mode"] == "local" and cfg["url"] == "http://127.0.0.1:8787"
        assert cfg["advertise_url"] == cfg["url"] and cfg["sync_seconds"] == 30.0
        assert cfg["env"] == {"OPENAI_BASE_URL": "{url}/v1", "OPENAI_API_KEY": "{token}"}
        assert cfg["upstream"]["url"] == "https://api.openai.com"
        assert cfg["upstream"]["auth"] == "bearer" and cfg["upstream"]["key_env"] == "OPENAI_API_KEY"
        assert cfg["warnings"] == [] and cfg["admin_key_env"] is None

    def test_local_admin_key_ignores_a_stray_env_var(self, monkeypatch):
        """Phase A's tmux-global OVERCODE_GATEWAY_KEY must not split the daemon from the gateway."""
        monkeypatch.setenv("OVERCODE_GATEWAY_KEY", "left-over")
        _config("billing:\n  gateway: local\n")
        assert admin_key(config.get_gateway_config()) == secrets_store.read(secrets_store.GATEWAY_ADMIN)
        _config("billing:\n  gateway:\n    mode: local\n    admin_key_env: OVERCODE_GATEWAY_KEY\n")
        assert admin_key(config.get_gateway_config()) == "left-over"

    def test_full_block_overrides(self):
        _config("billing:\n  gateway:\n    mode: local\n    port: 9000\n    bind: 0.0.0.0\n"
                "    advertise_url: http://host.docker.internal:9000/\n"
                "    upstream:\n      url: https://aigw.corp.example/\n      auth: header\n"
                "      key_file: ~/aigw\n      headers: {X-Team: research, Authorization: x}\n"
                "      ca_bundle: /etc/ssl/corp.pem\n      anthropic_url: https://x\n")
        cfg = config.get_gateway_config()
        assert cfg["url"] == "http://127.0.0.1:9000" and cfg["bind"] == "0.0.0.0"
        assert cfg["advertise_url"] == "http://host.docker.internal:9000"
        up = cfg["upstream"]
        assert up["url"] == "https://aigw.corp.example" and up["auth"] == "header"
        assert up["header_name"] == "X-Api-Key" and up["key_file"] == os.path.expanduser("~/aigw")
        assert up["headers"] == {"X-Team": "research"}  # Authorization is the gateway's
        assert any("anthropic_url: not supported yet" in w for w in cfg["warnings"])
        assert any("Authorization is set by the gateway" in w for w in cfg["warnings"])
        env = worker_env(cfg, Path(os.environ["OVERCODE_DIR"]) / "ledger", "a1",
                         backend="claude-code")
        assert env["OPENAI_BASE_URL"] == "http://host.docker.internal:9000/v1"
        assert env["OPENAI_API_KEY"] == env["OVERCODE_GATEWAY_TOKEN"].strip()

    def test_auth_none_needs_no_key_env(self):
        _config("billing:\n  gateway:\n    upstream: {url: 'http://aigw', auth: none}\n")
        cfg = config.get_gateway_config()
        assert cfg["mode"] == "local" and cfg["upstream"]["key_env"] is None

    def test_phase_a_config_is_remote(self):
        _config("billing:\n  gateway:\n    url: http://127.0.0.1:8787\n"
                "    env: {OPENAI_API_KEY: '{token}'}\n")
        cfg = config.get_gateway_config()
        assert cfg["mode"] == "remote" and cfg["url"] == "http://127.0.0.1:8787"
        assert cfg["env"] == {"OPENAI_API_KEY": "{token}"}

    def test_bad_values_warn_never_raise(self):
        _config("billing:\n  gateway:\n    mode: weird\n    port: 99999\n"
                "    upstream: {auth: magic, url: ftp://x}\n")
        cfg = config.get_gateway_config()
        assert cfg["mode"] == "local" and cfg["port"] == 8787
        assert cfg["upstream"]["auth"] == "bearer" and cfg["upstream"]["url"] == "https://api.openai.com"
        assert len(cfg["warnings"]) == 4
        _config("billing:\n  gateway: off\n")
        assert config.get_gateway_config() is None

    def test_token_env_substitutes_url(self):
        cfg = {"advertise_url": "http://gw:1", "env": {"OPENAI_BASE_URL": "{url}/v1",
                                                     "OPENAI_API_KEY": "{token}"}}
        assert token_env(cfg, "ocg_x.y", "x") == {"OVERCODE_GATEWAY_TOKEN": "ocg_x.y",
                                                  "OPENAI_BASE_URL": "http://gw:1/v1",
                                                  "OPENAI_API_KEY": "ocg_x.y"}


# ── the upstream ────────────────────────────────────────────────────────


class TestUpstream:
    def test_target_never_doubles_v1(self):
        assert Upstream("https://api.openai.com/v1", key="k").target("/v1/models") == \
            "https://api.openai.com/v1/models"
        assert Upstream("https://aigw/openai", auth="none").target("/v1/models") == \
            "https://aigw/openai/v1/models"

    def test_auth_needs_a_key(self):
        with pytest.raises(UpstreamError):
            Upstream("https://x", auth="bearer")
        with pytest.raises(UpstreamError, match="no key"):
            upstream_from_config({"url": "https://x", "auth": "bearer", "key_env": "NOPE"})

    def test_key_sources(self, tmp_path, monkeypatch):
        monkeypatch.setenv("UP_KEY", "from-env")
        ucfg = {"url": "https://x", "auth": "bearer", "key_env": "UP_KEY"}
        assert upstream_from_config(ucfg).key == "from-env"
        secrets_store.write(secrets_store.GATEWAY_UPSTREAM, "from-store")
        assert upstream_from_config(ucfg).key == "from-store"  # setup's import wins over env
        mounted = tmp_path / "k"
        mounted.write_text("from-file")
        assert upstream_from_config({**ucfg, "key_file": str(mounted)}).key == "from-file"

    @pytest.mark.parametrize("client_auth", [{"Authorization": f"Bearer {TOKEN}"},
                                             {"x-api-key": TOKEN}])
    def test_auth_none_strips_the_token(self, tmp_path, upstream, client_auth):
        server, url, state = _gateway(tmp_path, Upstream(upstream, auth="none",
                                                         headers={"X-Team": "research"}))
        try:
            status, _ = _call(url, client_auth)
        finally:
            server.shutdown()
            server.server_close()
        assert status == 200
        sent = Recorder.seen[-1]["headers"]
        assert "authorization" not in sent and "x-api-key" not in sent
        assert sent["x-team"] == "research"
        assert TOKEN not in json.dumps(Recorder.seen, default=str)
        assert len(state.offsets) == 1  # metered

    def test_bearer_and_header_auth(self, tmp_path, upstream):
        for up, name, value in ((Upstream(upstream, auth="bearer", key=UPSTREAM_KEY),
                                 "authorization", f"Bearer {UPSTREAM_KEY}"),
                                (Upstream(upstream, auth="header", key=UPSTREAM_KEY,
                                          header_name="X-Api-Key"), "x-api-key", UPSTREAM_KEY)):
            server, url, _ = _gateway(tmp_path, up)
            try:
                status, _ = _call(url, {"Authorization": f"Bearer {TOKEN}"})
            finally:
                server.shutdown()
                server.server_close()
            assert status == 200
            sent = Recorder.seen[-1]["headers"]
            assert sent[name] == value
            if name != "authorization":
                assert "authorization" not in sent
            assert TOKEN not in json.dumps(sent)

    def test_unknown_token_is_refused_before_upstream(self, tmp_path, upstream):
        server, url, _ = _gateway(tmp_path, Upstream(upstream, auth="none"))
        try:
            status, body = _call(url, {"x-api-key": "sk-real-key"})
        finally:
            server.shutdown()
            server.server_close()
        assert status == 401 and not Recorder.seen

    def test_status_details_need_the_admin_key(self, tmp_path, upstream):
        server, url, state = _gateway(tmp_path, Upstream(upstream, auth="bearer", key=UPSTREAM_KEY))
        try:
            with urllib.request.urlopen(url + "/health") as r:
                plain = json.loads(r.read())
            req = urllib.request.Request(url + "/health",
                                         headers={"Authorization": f"Bearer {ADMIN}"})
            with urllib.request.urlopen(req) as r:
                full = json.loads(r.read())
            req = urllib.request.Request(url + "/overcode/check",
                                         headers={"Authorization": f"Bearer {ADMIN}"})
            with urllib.request.urlopen(req) as r:
                check = json.loads(r.read())
        finally:
            server.shutdown()
            server.server_close()
        assert "upstream" not in plain and plain["ok"]
        assert full["upstream"]["url"] == upstream and full["formats"] == ["openai"]
        assert full["allowances_at"] and full["last_error"] is None
        assert UPSTREAM_KEY not in json.dumps(full)
        assert check["ok"] and check["status"] == 200
        assert Recorder.seen[-1]["path"] == "/v1/models"

    def test_unreachable_upstream_is_502_and_remembered(self, tmp_path):
        server, url, state = _gateway(tmp_path, Upstream("http://127.0.0.1:9", auth="none",
                                                         timeout=2))
        try:
            status, body = _call(url, {"Authorization": f"Bearer {TOKEN}"})
        finally:
            server.shutdown()
            server.server_close()
        assert status == 502 and body["error"]["type"] == "upstream_unreachable"
        assert state.last_error and "127.0.0.1:9" in state.last_error["message"]

    def test_http_proxy_and_no_proxy(self, tmp_path, upstream, monkeypatch):
        """HTTP(S)_PROXY routes the upstream call through the proxy; NO_PROXY bypasses it."""
        proxied = []

        class Proxy(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def do_POST(self):
                proxied.append(self.path)  # a proxy sees the absolute URL
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                req = urllib.request.Request(self.path, data=body, method="POST",
                                             headers={"Content-Type": "application/json"})
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req) as r:
                    data = r.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        proxy = _serve(ThreadingHTTPServer(("127.0.0.1", 0), Proxy))
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy.server_address[1]}")
        monkeypatch.setenv("NO_PROXY", "")
        try:
            server, url, _ = _gateway(tmp_path, Upstream(upstream, auth="none"))
            assert _call(url, {"Authorization": f"Bearer {TOKEN}"})[0] == 200
            server.shutdown()
            server.server_close()
            assert proxied == [upstream + "/v1/chat/completions"]
            monkeypatch.setenv("NO_PROXY", "127.0.0.1")
            server, url, _ = _gateway(tmp_path, Upstream(upstream, auth="none"))
            assert _call(url, {"Authorization": f"Bearer {TOKEN}"})[0] == 200
            server.shutdown()
            server.server_close()
            assert len(proxied) == 1
        finally:
            proxy.shutdown()
            proxy.server_close()


# ── TLS: a CA bundle ────────────────────────────────────────────────────


def make_ca_and_cert(directory: Path) -> tuple:
    """A synthetic CA and a 127.0.0.1 server certificate it signed (openssl CLI)."""
    d = directory
    run_ = lambda *a: subprocess.run(["openssl", *a], cwd=d, check=True, capture_output=True)  # noqa: E731
    run_("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem",
         "-days", "2", "-subj", "/CN=overcode test CA",
         "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    run_("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "srv.key", "-out", "srv.csr",
         "-subj", "/CN=127.0.0.1")
    (d / "ext").write_text("subjectAltName=IP:127.0.0.1,DNS:localhost\n"
                           "basicConstraints=critical,CA:FALSE\n"
                           "keyUsage=critical,digitalSignature,keyEncipherment\n"
                           "extendedKeyUsage=serverAuth\n"
                           "authorityKeyIdentifier=keyid,issuer\nsubjectKeyIdentifier=hash\n")
    run_("x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
         "-CAcreateserial", "-out", "srv.pem", "-days", "2", "-extfile", "ext")
    return d / "ca.pem", d / "srv.pem", d / "srv.key"


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl CLI")
class TestCABundle:
    @pytest.fixture
    def https_upstream(self, tmp_path):
        Recorder.seen = []
        ca, cert, key = make_ca_and_cert(tmp_path)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        _serve(server)
        yield f"https://127.0.0.1:{server.server_address[1]}", ca
        server.shutdown()
        server.server_close()

    def test_untrusted_without_the_bundle(self, tmp_path, https_upstream):
        url_up, _ = https_upstream
        server, url, state = _gateway(tmp_path, Upstream(url_up, auth="none", timeout=5))
        try:
            status, _ = _call(url, {"Authorization": f"Bearer {TOKEN}"})
        finally:
            server.shutdown()
            server.server_close()
        assert status == 502 and "CERTIFICATE" in state.last_error["message"].upper()

    def test_trusted_with_ca_bundle(self, tmp_path, https_upstream):
        url_up, ca = https_upstream
        server, url, _ = _gateway(tmp_path, Upstream(url_up, auth="none", ca_bundle=str(ca)))
        try:
            assert _call(url, {"Authorization": f"Bearer {TOKEN}"})[0] == 200
        finally:
            server.shutdown()
            server.server_close()

    @pytest.mark.parametrize("var", ["SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"])
    def test_trusted_with_env_bundle(self, tmp_path, https_upstream, monkeypatch, var):
        url_up, ca = https_upstream
        monkeypatch.setenv(var, str(ca))
        server, url, _ = _gateway(tmp_path, Upstream(url_up, auth="none"))
        try:
            assert _call(url, {"Authorization": f"Bearer {TOKEN}"})[0] == 200
        finally:
            server.shutdown()
            server.server_close()

    def test_bad_bundle_fails_at_start(self, tmp_path):
        bad = tmp_path / "bad.pem"
        bad.write_text("not a cert")
        with pytest.raises(UpstreamError, match="CA bundle"):
            Upstream("https://x", auth="none", ca_bundle=str(bad)).ssl_context()


# ── serving: the lock, serve.json, the parent watch ─────────────────────


class TestServe:
    def test_run_holds_the_lock_and_stops_with_its_parent(self, tmp_path):
        state_dir = tmp_path / "gw"
        state = GatewayState(state_dir)
        server = make_server(state, port=0, upstream=Upstream("http://127.0.0.1:9", auth="none"),
                             admin_key=ADMIN)
        seen = {}

        def watch():
            import time
            for _ in range(50):
                if serve_lock_held(state_dir):
                    seen["held"] = True
                    seen["info"] = read_serve_info(state_dir)
                    with pytest.raises(ServeLockHeld):
                        _hold_serve_lock(state_dir)
                    return
                time.sleep(0.05)

        watcher = threading.Thread(target=watch)
        watcher.start()
        # A parent pid that is not ours: run() sees "the daemon is gone" and returns
        assert run(server, state_dir, {"url": "u"}, parent_pid=os.getppid() + 999999) == 0
        watcher.join()
        assert seen.get("held") and seen["info"]["pid"] == os.getpid()
        assert not serve_lock_held(state_dir) and read_serve_info(state_dir) is None

    def test_serve_refuses_without_an_upstream_key(self, capsys):
        _config("billing:\n  gateway: local\n")
        assert serve_from_config(state_dir=None, port=0) == EXIT_CONFIG
        assert "no key" in capsys.readouterr().err

    def test_serve_says_already_served(self, tmp_path, capsys):
        _config("billing:\n  gateway:\n    upstream: {auth: none}\n")
        fd = _hold_serve_lock(tmp_path / "gw")
        try:
            assert serve_from_config(state_dir=str(tmp_path / "gw")) == EXIT_ALREADY_SERVED
        finally:
            os.close(fd)


# ── supervision ─────────────────────────────────────────────────────────


class FakeProc:
    count = 0

    def __init__(self):
        FakeProc.count += 1
        self.pid = 40000 + FakeProc.count
        self.code = None

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        return self.code


class Log:
    def __init__(self):
        self.lines = []

    def info(self, m):
        self.lines.append(m)

    warn = info


class TestSupervisor:
    LOCAL = {"mode": "local", "port": 1, "upstream": {"auth": "none"}}

    def make(self, tmp_path):
        self.now = 0.0
        self.spawned, self.stopped = [], []

        def spawn(state_dir, parent):
            proc = FakeProc()
            self.spawned.append((proc, parent))
            return proc

        def stopper(pid):
            self.stopped.append(pid)
            for proc, _ in self.spawned:
                if proc.pid == pid:
                    proc.code = -15
            return True

        return GatewaySupervisor(Log(), state_dir=tmp_path / "gw", spawn=spawn,
                                 clock=lambda: self.now, stopper=stopper)

    def test_starts_restarts_with_backoff_and_stops(self, tmp_path):
        sup = self.make(tmp_path)
        sup.tick(self.LOCAL)
        assert len(self.spawned) == 1 and self.spawned[0][1] == os.getpid()
        sup.tick(self.LOCAL)
        assert len(self.spawned) == 1  # running: nothing to do
        delays = []
        for _ in range(4):  # it keeps dying at once: 1, 2, 4, 8 s
            self.spawned[-1][0].code = 1
            sup.tick(self.LOCAL)
            start = self.now
            n = len(self.spawned)
            while len(self.spawned) == n:
                self.now += 0.5
                sup.tick(self.LOCAL)
            delays.append(self.now - start)
        assert delays == [1.0, 2.0, 4.0, 8.0]
        info = json.loads((tmp_path / "gw" / "supervisor.json").read_text())
        assert info["restarts"] == 4 and info["last_exit"]["code"] == 1
        # After a healthy minute, a death restarts at once
        self.now += 120
        self.spawned[-1][0].code = 1
        sup.tick(self.LOCAL)
        assert len(self.spawned) == 6
        sup.stop()
        assert self.stopped == [self.spawned[-1][0].pid]

    def test_config_change_restarts_and_off_stops(self, tmp_path):
        sup = self.make(tmp_path)
        sup.tick(self.LOCAL)
        sup.tick({**self.LOCAL, "port": 2})
        assert self.stopped == [self.spawned[0][0].pid] and len(self.spawned) == 2
        sup.tick(None)
        assert self.stopped[-1] == self.spawned[1][0].pid and sup.proc is None
        sup.tick({**self.LOCAL, "mode": "remote"})
        assert len(self.spawned) == 2

    def test_leaves_a_hand_run_gateway_alone_and_adopts_setups(self, tmp_path):
        sup = self.make(tmp_path)
        state_dir = tmp_path / "gw"
        fd = _hold_serve_lock(state_dir)
        try:
            (state_dir / "serve.json").write_text(json.dumps({"pid": os.getpid(),
                                                              "supervised": False}))
            sup.tick(self.LOCAL)
            assert not self.spawned and sup.adopted is None
            (state_dir / "serve.json").write_text(json.dumps({
                "pid": os.getpid(), "supervised": True,
                "fingerprint": config_fingerprint(self.LOCAL)}))
            sup.tick(self.LOCAL)
            assert sup.adopted == os.getpid() and not self.spawned
            sup.tick({**self.LOCAL, "port": 5})  # settings moved: the adopted one goes
            assert self.stopped == [os.getpid()] and sup.adopted is None
        finally:
            os.close(fd)
        sup.tick({**self.LOCAL, "port": 5})
        assert len(self.spawned) == 1

    def test_already_served_exit_is_not_a_failure(self, tmp_path):
        sup = self.make(tmp_path)
        sup.tick(self.LOCAL)
        self.spawned[0][0].code = EXIT_ALREADY_SERVED
        sup.tick(self.LOCAL)
        assert sup.failures == 0 and sup.last_exit is None and len(self.spawned) == 2

    def test_the_daemon_wires_it(self, tmp_path):
        from overcode.daemon_housekeeping import Housekeeping
        hk = Housekeeping.__new__(Housekeeping)
        hk.log = Log()
        hk.gateway_supervisor = None
        _config("billing:\n  codes: [a]\n")
        hk.maybe_supervise_gateway()
        assert hk.gateway_supervisor is None  # no gateway: nothing made
        _config("billing:\n  gateway: local\n")
        with patch("overcode.gateway_supervisor.GatewaySupervisor.tick") as tick:
            hk.maybe_supervise_gateway()
        assert tick.call_args[0][0]["mode"] == "local"
        with patch.object(hk.gateway_supervisor, "stop") as stop:
            hk.stop_gateway()
        stop.assert_called_once()


# ── setup / status ──────────────────────────────────────────────────────


class TestSetup:
    BASE = "# mine\nweb:\n  port: 9999   # keep\nbilling:\n  codes: [a, b]\n  default_code: ops\n"

    def test_never_clobbers_other_keys(self):
        _config(self.BASE)
        result = runner.invoke(app, ["gateway", "setup", "--upstream-url", "https://aigw.example",
                                     "--auth", "none", "--port", "9100", "--no-start"])
        assert result.exit_code == 0, result.output
        text = config.CONFIG_PATH.read_text()
        assert text.startswith("# mine\nweb:\n  port: 9999   # keep\n")
        data = config.load_config()
        assert data["billing"]["codes"] == ["a", "b"] and data["billing"]["default_code"] == "ops"
        assert data["billing"]["gateway"] == {"mode": "local", "port": 9100, "upstream": {
            "url": "https://aigw.example", "auth": "none"}}
        assert secrets_store.read(secrets_store.GATEWAY_ADMIN)

    def test_default_is_the_one_liner(self, monkeypatch):
        _config("billing:\n  codes: [a]\n")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-synthetic-home")
        with patch("overcode.cli.gateway._port_free", return_value=True):
            result = runner.invoke(app, ["gateway", "setup", "--key-from-env", "OPENAI_API_KEY",
                                         "--no-start"])
        assert result.exit_code == 0, result.output
        assert config.load_config()["billing"]["gateway"] == "local"
        assert secrets_store.read(secrets_store.GATEWAY_UPSTREAM) == "sk-synthetic-home"
        assert "sk-synthetic-home" not in result.output

    def test_key_file_and_legacy_keys(self, tmp_path):
        _config("billing:\n  gateway:\n    url: http://127.0.0.1:8787\n"
                "    admin_key_env: OVERCODE_GATEWAY_KEY\n    sync_seconds: 5\n")
        mounted = tmp_path / "aigw"
        mounted.write_text("sk-synthetic-mounted\n")
        result = runner.invoke(app, ["gateway", "setup", "--key-file", str(mounted), "--auth",
                                     "header", "--header-name", "X-Corp-Key", "--header",
                                     "X-Team=research", "--port", "9101", "--bind", "0.0.0.0",
                                     "--advertise-url", "http://host.docker.internal:9101",
                                     "--no-start"])
        assert result.exit_code == 0, result.output
        gw = config.load_config()["billing"]["gateway"]
        assert "url" not in gw and "admin_key_env" not in gw and gw["sync_seconds"] == 5
        assert gw["upstream"] == {"auth": "header", "header_name": "X-Corp-Key",
                                  "key_file": str(mounted), "headers": {"X-Team": "research"}}
        assert gw["advertise_url"] == "http://host.docker.internal:9101"
        assert "sk-synthetic-mounted" not in result.output
        assert not secrets_store.read(secrets_store.GATEWAY_UPSTREAM)  # a file is never copied

    def test_refuses_bearer_without_a_key(self):
        _config("")
        result = runner.invoke(app, ["gateway", "setup", "--no-start"])
        assert result.exit_code == 1 and "needs a key" in result.output
        assert not config.CONFIG_PATH.read_text().strip()

    def test_starts_and_checks(self, monkeypatch):
        _config("")
        with patch("overcode.cli.gateway.restart_gateway", return_value=None) as restart, \
             patch("overcode.gateway_server.wait_ready", return_value=True), \
             patch("overcode.cli.gateway._http_json", side_effect=[
                 {"ok": True, "agents": 0, "events": 0, "pid": 123},
                 {"ok": True, "status": 200}]):
            result = runner.invoke(app, ["gateway", "setup", "--auth", "none", "--port", "9102",
                                         "--json"])
        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        assert out["started"] and out["upstream_check"]["status"] == 200
        restart.assert_called_once()

    def test_status_down_and_unconfigured(self):
        _config("")
        assert runner.invoke(app, ["gateway", "status"]).exit_code == 1
        _config("billing:\n  gateway:\n    port: 9\n    upstream: {auth: none}\n")
        result = runner.invoke(app, ["gateway", "status", "--json"])
        data = json.loads(result.output)
        assert result.exit_code == 1 and data["configured"] and not data["up"]
        assert data["upstream"]["key_source"] == "-"

    def test_doctor_findings(self):
        from overcode.doctor import gateway_findings
        _config("billing:\n  gateway: local\n")
        secrets_store.write("x", "y")
        os.chmod(secrets_store.path_of("x"), 0o644)
        findings = gateway_findings()
        assert any("should be 600" in f for f in findings)
        assert any("has no key" in f for f in findings)
        assert any("gateway is down" in f for f in findings)


# ── spend run ───────────────────────────────────────────────────────────


class TestSpendRun:
    @pytest.fixture
    def agent(self):
        from overcode.session_manager import SessionManager
        sm = SessionManager(skip_git_detection=True)
        session = sm.create_session(name="evals", tmux_session="agents", tmux_window="w1",
                                    command=["claude"], start_directory="/tmp")
        return sm, session

    def _run(self, args, env=None):
        captured = {}

        def fake_exec(file, argv, environ):
            captured.update(file=file, argv=argv, env=environ)
            raise SystemExit(0)

        with patch("os.execvpe", fake_exec), patch.dict(os.environ, env or {}):
            result = runner.invoke(app, ["spend", "run", *args])
        return result, captured

    def test_sets_the_openai_family_and_execs(self, agent):
        sm, session = agent
        _config("billing:\n  gateway:\n    port: 9200\n    upstream: {auth: none}\n")
        result, got = self._run(["--agent", "evals", "--", "python", "eval.py", "--n", "3"])
        assert result.exit_code == 0, result.output
        assert got["argv"] == ["python", "eval.py", "--n", "3"]
        from overcode.gateway import token_for
        token = token_for(sm.ledger.dir, session.id)
        assert got["env"]["OPENAI_API_KEY"] == token == got["env"]["OVERCODE_GATEWAY_TOKEN"]
        assert got["env"]["OPENAI_BASE_URL"] == "http://127.0.0.1:9200/v1"

    def test_env_token_and_sub(self, agent):
        sm, session = agent
        _config("billing:\n  gateway:\n    port: 9200\n    upstream: {auth: none}\n")
        from overcode.gateway import token_for
        own = token_for(sm.ledger.dir, session.id)
        result, got = self._run(["--", "true"], env={"OVERCODE_GATEWAY_TOKEN": own})
        assert got["env"]["OPENAI_API_KEY"] == own
        with patch("overcode.cli.spend._push_now"):
            result, got = self._run(["--sub", "sweep", "--", "true"],
                                    env={"OVERCODE_GATEWAY_TOKEN": own})
        assert result.exit_code == 0, result.output
        assert got["env"]["OPENAI_API_KEY"] == token_for(sm.ledger.dir, session.id, "sweep")
        assert got["env"]["OVERCODE_GATEWAY_TOKEN"] == got["env"]["OPENAI_API_KEY"]

    def test_refuses_a_foreign_token_and_no_gateway(self, agent):
        _config("billing:\n  gateway:\n    upstream: {auth: none}\n")
        result, got = self._run(["--token", "ocg_x.0123456789abcdef0123456789abcdef", "--", "true"])
        assert result.exit_code == 1 and "does not verify" in result.output and not got
        _config("")
        result, got = self._run(["--agent", "evals", "--", "true"])
        assert result.exit_code == 1 and "gateway setup" in result.output and not got
