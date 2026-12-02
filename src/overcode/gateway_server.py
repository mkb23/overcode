"""``overcode gateway serve``: a local spend gateway (OpenAI-compatible).

The reference implementation of the gateway contract in
``docs/design/experiment-billing.md`` §2, for a single box: it sits in front
of a real OpenAI key and meters every eval's calls by the overcode token
they carry.

* **Proxy.** ``/v1/*`` goes to ``upstream`` (default
  ``https://api.openai.com/v1``) with the upstream key (read from an env var,
  default ``OPENAI_API_KEY``) in place of the caller's token. The key and
  tokens' MACs are never logged.
* **Auth.** ``Authorization: Bearer ocg_…`` must be a token of the last
  ``PUT /allowances`` (an agent's own, or a sub-token listed under it):
  else 401. An agent whose metered spend (all its tokens, the gateway's own
  running total, at least what overcode last said it metered) has reached
  its ``limit_usd`` gets 429 ``overcode_budget_exceeded``.
* **Metering** from each response's ``usage``: chat completions, responses
  and embeddings, streamed or not. A streamed chat completion gets
  ``stream_options.include_usage`` set; the extra usage chunk is passed on
  only when the client asked for it. A client that goes away mid-stream
  does not stop the meter: the rest of the stream is read (bounded by the
  timeout) for its usage, since the provider bills it.
* **Usage log.** ``usage.jsonl`` in the state dir, append-only, one record
  per metered call with a monotonic ``id``; ``GET /usage?after=&limit=``
  pages it. It and ``allowances.json`` survive restarts. Records carry no
  ``cost_usd``: overcode prices them (``pricing.py``). The gateway prices
  them too, for enforcement only.
* **Admin** endpoints (``/allowances``, ``/usage``) take the admin key
  (``billing.gateway.admin_key_env``) as a bearer token.

Stdlib only (``http.server`` with a thread per request).
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_UPSTREAM = "https://api.openai.com/v1"
DEFAULT_UPSTREAM_KEY_ENV = "OPENAI_API_KEY"
DEFAULT_PORT = 8787
MAX_BODY = 32 * 1024 * 1024
MAX_ADMIN_BODY = 8 * 1024 * 1024
USAGE_PAGE_MAX = 1000
USAGE_NAME = "usage.jsonl"
ALLOWANCES_NAME = "allowances.json"
TASK_HEADER = "X-Overcode-Task"
# Not passed on either way
_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
        "trailers", "transfer-encoding", "upgrade", "host", "content-length",
        "authorization", "accept-encoding", TASK_HEADER.lower()}


def _now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _usd(value: float) -> str:
    """Dollars to the cent, or to the micro-dollar under a cent (a few eval calls)."""
    return f"{value:.2f}" if value >= 0.01 else f"{value:.6f}"


def usage_of(usage: dict) -> Optional[dict]:
    """A response's ``usage`` (chat, responses or embeddings) as overcode's token fields."""
    if not isinstance(usage, dict):
        return None

    def n(value) -> int:
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

    if "input_tokens" in usage or "output_tokens" in usage:  # the Responses API
        prompt, out = n(usage.get("input_tokens")), n(usage.get("output_tokens"))
        cached = n((usage.get("input_tokens_details") or {}).get("cached_tokens"))
    elif "prompt_tokens" in usage:  # chat completions, embeddings
        prompt, out = n(usage.get("prompt_tokens")), n(usage.get("completion_tokens"))
        cached = n((usage.get("prompt_tokens_details") or {}).get("cached_tokens"))
    else:
        return None
    cached = min(cached, prompt)
    return {"input_tokens": prompt - cached, "output_tokens": out,
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": cached}


def price_usage(model: str, fields: dict) -> float:
    """What a usage record costs at ``pricing.py``'s rates (for enforcement)."""
    from .ledger import price
    from .settings import get_model_pricing, get_user_config

    try:
        mp = get_model_pricing(model, get_user_config(), provider="openai")
    except Exception:  # never fail a request over pricing
        from .pricing import lookup_pricing
        mp = lookup_pricing(model or "unknown")
    px = [float(mp.input), float(mp.output), float(mp.cache_write), float(mp.cache_read)]
    return price(px, {"in": fields["input_tokens"], "out": fields["output_tokens"],
                      "cw": fields["cache_creation_input_tokens"],
                      "cr": fields["cache_read_input_tokens"]})


class GatewayState:
    """Allowances, the usage log and running totals; thread-safe, persisted in ``state_dir``."""

    def __init__(self, state_dir: Path, pricer=price_usage):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.pricer = pricer
        self.usage_path = self.dir / USAGE_NAME
        self.offsets: list = []          # byte offset of record id i+1
        self.spent: Dict[str, float] = {}  # token -> what the gateway metered for it
        self.tokens: Dict[str, dict] = {}  # token -> its agent's allowance entry
        self.agents: Dict[str, dict] = {}  # agent id -> allowance entry
        self._load()

    # -- persistence ----------------------------------------------------

    def _load(self) -> None:
        try:
            data = json.loads((self.dir / ALLOWANCES_NAME).read_text())
            self._set_allowances(data.get("agents") or [])
        except (OSError, ValueError, AttributeError):
            pass
        try:
            f = open(self.usage_path, "rb")
        except OSError:
            return
        with f:
            offset = 0
            for line in f:
                try:
                    record = json.loads(line)
                except ValueError:
                    break  # a torn last line: cut at the last whole record
                self.offsets.append(offset)
                offset += len(line)
                token = record.get("token")
                if isinstance(token, str):
                    self.spent[token] = self.spent.get(token, 0.0) + float(record.get("_px") or 0.0)
        try:
            if offset < self.usage_path.stat().st_size:
                with open(self.usage_path, "r+b") as f:
                    f.truncate(offset)
        except OSError:
            pass

    def _set_allowances(self, agents) -> None:
        tokens, by_agent = {}, {}
        for entry in agents:
            if not isinstance(entry, dict) or not isinstance(entry.get("token"), str):
                continue
            agent_id = entry.get("agent_id") or entry["token"]
            by_agent[agent_id] = entry
            tokens[entry["token"]] = entry
            for sub in entry.get("subs") or []:
                if isinstance(sub, dict) and isinstance(sub.get("token"), str):
                    tokens[sub["token"]] = entry
        self.tokens, self.agents = tokens, by_agent

    def put_allowances(self, agents) -> int:
        with self.lock:
            self._set_allowances(agents)
            tmp = self.dir / f".{ALLOWANCES_NAME}.{os.getpid()}.tmp"
            tmp.write_text(json.dumps({"agents": agents, "t": _now_stamp()}))
            os.replace(tmp, self.dir / ALLOWANCES_NAME)
            return len(self.agents)

    # -- auth and enforcement -------------------------------------------

    def agent_spent(self, entry: dict) -> float:
        """The gateway's own total for an agent's tokens (at least overcode's view)."""
        own = self.spent.get(entry["token"], 0.0) + sum(
            self.spent.get(s.get("token"), 0.0) for s in entry.get("subs") or []
            if isinstance(s, dict))
        metered = entry.get("metered_usd")
        metered = float(metered) if isinstance(metered, (int, float)) else 0.0
        return max(own, metered)

    def check(self, token: Optional[str]) -> Tuple[int, Optional[dict]]:
        """(HTTP status, error body or None) for a request with ``token``."""
        with self.lock:
            entry = self.tokens.get(token or "")
            if entry is None:
                return 401, {"error": {"type": "overcode_unknown_token", "code": "invalid_api_key",
                                       "message": "Not a live overcode gateway token. Inside an "
                                                  "agent use $OVERCODE_GATEWAY_TOKEN; elsewhere "
                                                  "get one with `overcode spend env <agent>`."}}
            limit = entry.get("limit_usd")
            if isinstance(limit, (int, float)) and not isinstance(limit, bool):
                spent = self.agent_spent(entry)
                if spent >= float(limit):
                    name = entry.get("agent_name") or entry.get("agent_id")
                    return 429, {"error": {
                        "type": "overcode_budget_exceeded", "code": "overcode_budget_exceeded",
                        "agent_id": entry.get("agent_id"), "agent_name": name,
                        "limit_usd": float(limit), "metered_usd": round(spent, 6),
                        "message": f"overcode: agent '{name}' is out of budget "
                                   f"(${_usd(spent)} of ${_usd(float(limit))} through the gateway, "
                                   f"budgets up its tree counted). Stop, or ask for more budget."}}
            return 200, None

    # -- the usage log --------------------------------------------------

    def record(self, token: str, model: str, fields: dict, task: Optional[str],
               endpoint: str) -> dict:
        px = self.pricer(model, fields)
        with self.lock:
            record = {"id": len(self.offsets) + 1, "t": _now_stamp(), "token": token,
                      "model": model, "provider": "openai", **fields,
                      "endpoint": endpoint, "_px": round(px, 8)}
            if task:
                record["task"] = task
            entry = self.tokens.get(token)
            if entry is not None:
                record["agent_id"] = entry.get("agent_id")
            line = (json.dumps(record, sort_keys=True) + "\n").encode()
            with open(self.usage_path, "ab") as f:
                offset = f.tell()
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            self.offsets.append(offset)
            self.spent[token] = self.spent.get(token, 0.0) + px
            return record

    def usage(self, after: int, limit: int) -> dict:
        with self.lock:
            last = len(self.offsets)
            start = max(0, after)
            end = min(last, start + limit)
            offsets = self.offsets[start:end]
        events = []
        if offsets:
            with open(self.usage_path, "rb") as f:
                for offset in offsets:
                    f.seek(offset)
                    record = json.loads(f.readline())
                    record.pop("_px", None)  # the gateway's own estimate: overcode prices
                    events.append(record)
        return {"events": events, "next": end if events else start, "more": end < last}


class _Handler(BaseHTTPRequestHandler):
    server_version = "overcode-gateway"
    protocol_version = "HTTP/1.0"  # a stream ends when the connection closes

    # set on the subclass by make_server
    state: GatewayState
    upstream: str
    upstream_key: str
    admin_key: str
    timeout_s: float

    def log_message(self, fmt, *args):  # never log headers (tokens, keys)
        logger.info("%s %s", self.address_string(), fmt % args)

    # -- helpers --------------------------------------------------------

    def _bearer(self) -> Optional[str]:
        value = self.headers.get("Authorization") or ""
        return value[7:].strip() if value[:7].lower() == "bearer " else None

    def _send_json(self, status: int, body) -> None:
        data = json.dumps(body).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_body(self, limit: int) -> Optional[bytes]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > limit:
            self._send_json(413, {"error": {"type": "too_large", "message": "request body too large"}})
            return None
        return self.rfile.read(length) if length else b""

    def _admin(self) -> bool:
        token = self._bearer() or ""
        if not self.admin_key or not hmac.compare_digest(token.encode(), self.admin_key.encode()):
            self._send_json(401, {"error": {"type": "unauthorized", "message": "admin key required"}})
            return False
        return True

    # -- routes ---------------------------------------------------------

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path.rstrip("/") in ("/usage", "/overcode/usage"):
            if not self._admin():
                return
            q = urllib.parse.parse_qs(query)
            try:
                after = int((q.get("after") or ["0"])[0] or 0)
                limit = max(1, min(USAGE_PAGE_MAX, int((q.get("limit") or [USAGE_PAGE_MAX])[0])))
            except ValueError:
                self._send_json(400, {"error": {"type": "bad_request", "message": "after/limit"}})
                return
            self._send_json(200, self.state.usage(after, limit))
            return
        if path.rstrip("/") in ("/health", "/overcode/health"):
            self._send_json(200, {"ok": True, "agents": len(self.state.agents),
                                  "events": len(self.state.offsets)})
            return
        self._proxy("GET", None)

    def do_PUT(self):
        path = self.path.partition("?")[0].rstrip("/")
        if path in ("/allowances", "/overcode/allowances"):
            if not self._admin():
                return
            body = self._read_body(MAX_ADMIN_BODY)
            if body is None:
                return
            try:
                agents = json.loads(body or b"{}").get("agents")
                if not isinstance(agents, list):
                    raise ValueError
            except (ValueError, AttributeError):
                self._send_json(400, {"error": {"type": "bad_request",
                                                "message": "expected {\"agents\": [...]}"}})
                return
            self._send_json(200, {"agents": self.state.put_allowances(agents)})
            return
        self._proxy("PUT", self._read_body(MAX_BODY))

    def do_POST(self):
        body = self._read_body(MAX_BODY)
        if body is not None:
            self._proxy("POST", body)

    def do_DELETE(self):
        self._proxy("DELETE", None)

    # -- the proxy ------------------------------------------------------

    def _proxy(self, method: str, body: Optional[bytes]) -> None:
        path = self.path
        if not path.startswith("/v1/") and path != "/v1":
            self._send_json(404, {"error": {"type": "not_found", "message": "only /v1/* is proxied"}})
            return
        if body is None and method in ("POST", "PUT"):
            return  # refused while reading
        token = self._bearer()
        status, error = self.state.check(token)
        if error is not None:
            self._send_json(status, error)
            return
        endpoint = path[3:].partition("?")[0]
        payload = None
        client_wants_usage = True
        model = None
        if body and (self.headers.get("Content-Type") or "").startswith("application/json"):
            try:
                payload = json.loads(body)
            except ValueError:
                payload = None
        if isinstance(payload, dict):
            model = payload.get("model") if isinstance(payload.get("model"), str) else None
            if payload.get("stream") is True and endpoint.endswith("/chat/completions"):
                options = payload.get("stream_options")
                options = dict(options) if isinstance(options, dict) else {}
                client_wants_usage = options.get("include_usage") is True
                options["include_usage"] = True
                payload["stream_options"] = options
                body = json.dumps(payload).encode()
        request = urllib.request.Request(self.upstream + path[3:], data=body, method=method)
        for name, value in self.headers.items():
            if name.lower() not in _HOP:
                request.add_header(name, value)
        request.add_header("Authorization", f"Bearer {self.upstream_key}")
        request.add_header("Accept-Encoding", "identity")
        task = (self.headers.get(TASK_HEADER) or "").strip()[:200] or None
        try:
            response = urllib.request.urlopen(request, timeout=self.timeout_s)
        except urllib.error.HTTPError as e:
            response = e  # an upstream error: passed on as it is, nothing metered
        except (urllib.error.URLError, socket.timeout, OSError) as e:
            self._send_json(502, {"error": {"type": "upstream_unreachable",
                                            "message": f"gateway: upstream failed: {type(e).__name__}"}})
            return
        with response:
            status = getattr(response, "status", None) or response.getcode()
            ctype = response.headers.get("Content-Type") or ""
            if "text/event-stream" in ctype:
                self._stream(response, status, token, model, task, endpoint, client_wants_usage)
            else:
                self._whole(response, status, token, model, task, endpoint)

    def _start(self, status: int, headers, length: Optional[int]) -> None:
        self.send_response(status)
        for name, value in headers.items():
            if name.lower() not in _HOP:
                self.send_header(name, value)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def _meter(self, token, model, usage, task, endpoint) -> None:
        fields = usage_of(usage)
        if fields is not None and any(fields.values()):
            self.state.record(token, model or "unknown", fields, task, endpoint)

    def _whole(self, response, status, token, model, task, endpoint) -> None:
        data = response.read(MAX_BODY + 1)
        if 200 <= status < 300:
            try:
                parsed = json.loads(data)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                self._meter(token, parsed.get("model") or model, parsed.get("usage"), task, endpoint)
        try:
            self._start(status, response.headers, len(data))
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _stream(self, response, status, token, model, task, endpoint, client_wants_usage) -> None:
        client_gone = False
        try:
            self._start(status, response.headers, None)
        except (BrokenPipeError, ConnectionResetError):
            client_gone = True
        usage = None
        pending = b""  # the current SSE event's lines
        while True:
            try:
                line = response.readline(1 << 20)
            except (socket.timeout, OSError):
                break
            if not line:
                break
            pending += line
            if line not in (b"\n", b"\r\n"):
                continue
            event, pending = pending, b""
            forward = True
            for raw in event.splitlines():
                if not raw.startswith(b"data:"):
                    continue
                data = raw[5:].strip()
                if data == b"[DONE]":
                    continue
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if isinstance(chunk.get("usage"), dict):  # chat: the usage chunk
                    usage, model = chunk["usage"], chunk.get("model") or model
                    if not client_wants_usage and not chunk.get("choices"):
                        forward = False
                inner = chunk.get("response")
                if isinstance(inner, dict) and isinstance(inner.get("usage"), dict):
                    usage, model = inner["usage"], inner.get("model") or model  # responses
            if forward and not client_gone:
                try:
                    self.wfile.write(event)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    client_gone = True  # keep reading: the provider bills the rest
        if pending and not client_gone:
            try:
                self.wfile.write(pending)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
        if 200 <= status < 300:
            self._meter(token, model, usage, task, endpoint)


def make_server(state: GatewayState, *, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
                upstream: str = DEFAULT_UPSTREAM, upstream_key: str = "", admin_key: str = "",
                timeout: float = 600.0) -> ThreadingHTTPServer:
    """A gateway HTTP server (not started: ``serve_forever``)."""
    handler = type("GatewayHandler", (_Handler,), {
        "state": state, "upstream": upstream.rstrip("/"), "upstream_key": upstream_key,
        "admin_key": admin_key, "timeout_s": timeout})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def default_state_dir() -> Path:
    from .paths import overcode_dir
    return Path(overcode_dir()) / "gateway"


def wait_ready(url: str, deadline_s: float = 10.0) -> bool:
    """Whether ``{url}/health`` answers within ``deadline_s`` (scripts, tests)."""
    end = time.time() + deadline_s
    while time.time() < end:
        try:
            with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=1):
                return True
        except Exception:
            time.sleep(0.1)
    return False
