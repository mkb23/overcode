"""``overcode gateway serve``: a local spend gateway (OpenAI-compatible).

The reference implementation of the gateway contract in
``docs/design/experiment-billing.md`` §2, for a single box: it sits in front
of a real OpenAI key and meters every eval's calls by the overcode token
they carry.

* **Proxy.** ``/v1/*`` goes to the upstream (``Upstream``: default
  ``https://api.openai.com``; a corp AI gateway when chained), with the
  caller's token always stripped and the upstream's own auth put in its
  place: none, ``Authorization: Bearer <key>`` or ``<header_name>: <key>``,
  plus any static extra headers. A ``ca_bundle`` (or ``SSL_CERT_FILE`` /
  ``REQUESTS_CA_BUNDLE``) is trusted on top of the system's roots, and
  ``HTTPS_PROXY`` / ``NO_PROXY`` are honoured. The key and tokens' MACs are
  never logged.
* **Auth.** The caller's token (``Authorization: Bearer ocg_…``, or
  ``x-api-key: ocg_…``) must be a token of the last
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

import hashlib
import hmac
import json
import logging
import os
import signal
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_UPSTREAM = "https://api.openai.com"
DEFAULT_UPSTREAM_KEY_ENV = "OPENAI_API_KEY"
DEFAULT_PORT = 8787
# The API formats this gateway meters (Anthropic and Bedrock come later)
FORMATS = ("openai",)
SERVE_LOCK = "serve.lock"
SERVE_INFO = "serve.json"
MAX_BODY = 32 * 1024 * 1024
MAX_ADMIN_BODY = 8 * 1024 * 1024
USAGE_PAGE_MAX = 1000
USAGE_NAME = "usage.jsonl"
ALLOWANCES_NAME = "allowances.json"
TASK_HEADER = "X-Overcode-Task"
# Not passed on either way
_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
        "trailers", "transfer-encoding", "upgrade", "host", "content-length",
        "authorization", "x-api-key", "api-key", "accept-encoding", TASK_HEADER.lower()}


class UpstreamError(RuntimeError):
    """The upstream is misconfigured (no key for its auth, an unreadable CA bundle)."""


@dataclass
class Upstream:
    """The next hop: where metered traffic goes and how it authenticates there.

    ``auth``: ``none`` (send no credential: a corp AI gateway that adds its
    own), ``bearer`` (``Authorization: Bearer <key>``) or ``header``
    (``<header_name>: <key>``). The caller's own token never goes upstream.
    """

    url: str = DEFAULT_UPSTREAM
    auth: str = "bearer"
    key: str = ""
    header_name: Optional[str] = None
    headers: Dict[str, str] = field(default_factory=dict)
    ca_bundle: Optional[str] = None
    timeout: float = 600.0
    _opener: object = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        self.url = self.url.rstrip("/")
        if self.auth not in ("none", "bearer", "header"):
            raise UpstreamError(f"unknown upstream auth {self.auth!r}")
        if self.auth != "none" and not self.key:
            raise UpstreamError(f"upstream auth '{self.auth}' needs a key")
        if self.auth == "header" and not self.header_name:
            self.header_name = "X-Api-Key"

    def target(self, path: str) -> str:
        """The upstream URL of a request path (``/v1/...``).

        The path goes after ``url`` as it is; a ``url`` that already ends in
        ``/v1`` (phase A's ``https://api.openai.com/v1``) is not doubled.
        """
        base = self.url
        if base.endswith("/v1") and (path == "/v1" or path.startswith("/v1/")):
            base = base[:-3]
        return base + path

    def ssl_context(self) -> ssl.SSLContext:
        """The system's roots, plus ``ca_bundle`` (or ``SSL_CERT_FILE`` /
        ``REQUESTS_CA_BUNDLE``): a corp CA is trusted on top, never instead."""
        context = ssl.create_default_context()
        bundle = (self.ca_bundle or os.environ.get("SSL_CERT_FILE")
                  or os.environ.get("REQUESTS_CA_BUNDLE"))
        if bundle:
            try:
                context.load_verify_locations(cafile=os.path.expanduser(bundle))
            except (OSError, ssl.SSLError) as e:
                raise UpstreamError(f"cannot load CA bundle {bundle}: {e}") from None
        return context

    def opener(self):
        """A urllib opener: the TLS context above, proxies from the environment
        (``HTTPS_PROXY``/``HTTP_PROXY``, ``NO_PROXY``: urllib's ProxyHandler)."""
        if self._opener is None:
            self._opener = urllib.request.build_opener(
                urllib.request.ProxyHandler(),
                urllib.request.HTTPSHandler(context=self.ssl_context()))
        return self._opener

    def authorize(self, request: urllib.request.Request) -> None:
        for name, value in self.headers.items():
            request.add_header(name, value)
        if self.auth == "bearer":
            request.add_header("Authorization", f"Bearer {self.key}")
        elif self.auth == "header":
            request.add_header(self.header_name, self.key)

    def open(self, request: urllib.request.Request):
        return self.opener().open(request, timeout=self.timeout)

    def describe(self) -> dict:
        """What ``gateway status`` shows (never the key)."""
        return {"url": self.url, "auth": self.auth,
                **({"header_name": self.header_name} if self.auth == "header" else {}),
                "headers": sorted(self.headers), "ca_bundle": self.ca_bundle,
                "formats": list(FORMATS)}


def resolve_upstream_key(ucfg: Mapping) -> Tuple[Optional[str], str]:
    """The upstream credential and where it came from (never printed).

    ``key_file`` (a mounted secret) first, then the secrets store's
    ``gateway-upstream`` (``gateway setup --key-from-env`` put it there),
    then ``$key_env``.
    """
    from . import secrets_store

    if ucfg.get("key_file"):
        return secrets_store.read_file(ucfg["key_file"]), f"file:{ucfg['key_file']}"
    stored = secrets_store.read(secrets_store.GATEWAY_UPSTREAM)
    if stored:
        return stored, f"store:{secrets_store.GATEWAY_UPSTREAM}"
    name = ucfg.get("key_env")
    if name and (os.environ.get(name) or "").strip():
        return os.environ[name].strip(), f"env:{name}"
    return None, "none"


def upstream_from_config(ucfg: Mapping) -> Upstream:
    """``billing.gateway.upstream`` (parsed by ``config``) as an ``Upstream``.

    Raises UpstreamError (or SecretError) when its auth has no key.
    """
    auth = ucfg.get("auth") or "bearer"
    key = ""
    if auth != "none":
        key, _ = resolve_upstream_key(ucfg)
        if not key:
            raise UpstreamError(
                f"upstream auth '{auth}' has no key: run `overcode gateway setup --key-file <path>` "
                f"or `--key-from-env {ucfg.get('key_env') or DEFAULT_UPSTREAM_KEY_ENV}`, or set "
                f"billing.gateway.upstream.auth: none")
    return Upstream(url=ucfg.get("url") or DEFAULT_UPSTREAM, auth=auth, key=key,
                    header_name=ucfg.get("header_name"), headers=dict(ucfg.get("headers") or {}),
                    ca_bundle=ucfg.get("ca_bundle"),
                    timeout=float(ucfg.get("timeout_seconds") or 600.0))


def config_fingerprint(cfg: Optional[Mapping]) -> str:
    """A short hash of the gateway settings a running gateway was started with."""
    if not cfg:
        return ""
    data = {k: v for k, v in cfg.items() if k != "warnings"}
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:12]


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
        self.allowances_at: Optional[str] = None  # when overcode last pushed them
        self.last_error: Optional[dict] = None  # the upstream's last failure (status)
        self._load()

    # -- persistence ----------------------------------------------------

    def _load(self) -> None:
        try:
            data = json.loads((self.dir / ALLOWANCES_NAME).read_text())
            self._set_allowances(data.get("agents") or [])
            self.allowances_at = data.get("t") if isinstance(data.get("t"), str) else None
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
            self.allowances_at = _now_stamp()
            tmp = self.dir / f".{ALLOWANCES_NAME}.{os.getpid()}.tmp"
            tmp.write_text(json.dumps({"agents": agents, "t": self.allowances_at}))
            os.replace(tmp, self.dir / ALLOWANCES_NAME)
            return len(self.agents)

    def note_error(self, status: Optional[int], message: str) -> None:
        """Remember the upstream's last failure for ``gateway status`` (no secrets in it)."""
        self.last_error = {"t": _now_stamp(), "status": status, "message": message[:300]}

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
    upstream: Upstream
    admin_key: str
    info: dict

    def log_message(self, fmt, *args):  # never log headers (tokens, keys)
        logger.info("%s %s", self.address_string(), fmt % args)

    # -- helpers --------------------------------------------------------

    def _bearer(self) -> Optional[str]:
        value = self.headers.get("Authorization") or ""
        return value[7:].strip() if value[:7].lower() == "bearer " else None

    def _token(self) -> Optional[str]:
        """The caller's overcode token: a bearer token, or ``x-api-key`` (Anthropic SDKs)."""
        return self._bearer() or (self.headers.get("x-api-key") or "").strip() or None

    def _is_admin(self) -> bool:
        token = self._bearer() or ""
        return bool(self.admin_key) and hmac.compare_digest(token.encode(), self.admin_key.encode())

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
        if not self._is_admin():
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
            body = {"ok": True, "agents": len(self.state.agents),
                    "events": len(self.state.offsets)}
            if self._is_admin():  # the details: for `overcode gateway status`
                body.update({"pid": os.getpid(), "formats": list(FORMATS),
                             "upstream": self.upstream.describe(),
                             "allowances_at": self.state.allowances_at,
                             "last_error": self.state.last_error, **self.info})
            self._send_json(200, body)
            return
        if path.rstrip("/") == "/overcode/check":
            if self._admin():
                self._send_json(200, self._check_upstream())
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
        token = self._token()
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
        request = urllib.request.Request(self.upstream.target(path), data=body, method=method)
        for name, value in self.headers.items():
            if name.lower() not in _HOP:
                request.add_header(name, value)
        self.upstream.authorize(request)
        request.add_header("Accept-Encoding", "identity")
        task = (self.headers.get(TASK_HEADER) or "").strip()[:200] or None
        try:
            response = self.upstream.open(request)
        except urllib.error.HTTPError as e:
            response = e  # an upstream error: passed on as it is, nothing metered
            self.state.note_error(e.code, f"{method} {endpoint}: HTTP {e.code} from upstream")
        except (urllib.error.URLError, socket.timeout, OSError, UpstreamError) as e:
            reason = getattr(e, "reason", None) or e
            message = f"gateway: upstream {self.upstream.url} failed: {type(reason).__name__}: {reason}"
            self.state.note_error(None, message)
            self._send_json(502, {"error": {"type": "upstream_unreachable", "message": message}})
            return
        with response:
            status = getattr(response, "status", None) or response.getcode()
            ctype = response.headers.get("Content-Type") or ""
            if "text/event-stream" in ctype:
                self._stream(response, status, token, model, task, endpoint, client_wants_usage)
            else:
                self._whole(response, status, token, model, task, endpoint)

    def _check_upstream(self) -> dict:
        """Probe the upstream with its auth (``GET /v1/models``): setup's health check."""
        request = urllib.request.Request(self.upstream.target("/v1/models"), method="GET")
        self.upstream.authorize(request)
        try:
            with self.upstream.open(request) as response:
                return {"ok": True, "status": response.status, "url": self.upstream.url}
        except urllib.error.HTTPError as e:
            return {"ok": False, "status": e.code, "url": self.upstream.url,
                    "message": f"HTTP {e.code} from upstream"}
        except (urllib.error.URLError, socket.timeout, OSError, UpstreamError) as e:
            reason = getattr(e, "reason", None) or e
            return {"ok": False, "status": None, "url": self.upstream.url,
                    "message": f"{type(reason).__name__}: {reason}"}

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
                upstream=DEFAULT_UPSTREAM, upstream_key: str = "", admin_key: str = "",
                timeout: float = 600.0, info: Optional[dict] = None) -> ThreadingHTTPServer:
    """A gateway HTTP server (not started: ``serve_forever``).

    ``upstream`` is an ``Upstream``, or a URL called with ``upstream_key`` as
    a bearer token.
    """
    if not isinstance(upstream, Upstream):
        upstream = Upstream(url=upstream, auth="bearer" if upstream_key else "none",
                            key=upstream_key, timeout=timeout)
    handler = type("GatewayHandler", (_Handler,), {
        "state": state, "upstream": upstream, "admin_key": admin_key, "info": dict(info or {})})
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    server_cls = type("GatewayHTTPServer", (ThreadingHTTPServer,), {"address_family": family})
    server = server_cls((host, port), handler)
    server.daemon_threads = True
    return server


class ServeLockHeld(RuntimeError):
    """Another gateway already serves this state dir."""


def _hold_serve_lock(state_dir: Path):
    """An open fd holding ``serve.lock`` exclusively (released at exit)."""
    import fcntl

    path = Path(state_dir) / SERVE_LOCK
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        info = read_serve_info(state_dir) or {}
        raise ServeLockHeld(f"another gateway serves {state_dir} (pid {info.get('pid', '?')})")
    return fd


def serve_lock_held(state_dir: Path) -> bool:
    """Whether a gateway process holds ``serve.lock`` right now."""
    import fcntl

    path = Path(state_dir) / SERVE_LOCK
    if not path.exists():
        return False
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def read_serve_info(state_dir: Path) -> Optional[dict]:
    try:
        data = json.loads((Path(state_dir) / SERVE_INFO).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def run(server: ThreadingHTTPServer, state_dir: Path, info: dict,
        parent_pid: Optional[int] = None) -> int:
    """Serve until SIGTERM/SIGINT, or until ``parent_pid`` (the supervising
    daemon) is gone. Holds ``serve.lock`` and writes ``serve.json`` (pid, URL,
    upstream, config fingerprint) for ``gateway status`` and the supervisor.

    Raises ServeLockHeld when another gateway serves ``state_dir``.
    """
    lock_fd = _hold_serve_lock(state_dir)
    stop = threading.Event()
    info = {**info, "pid": os.getpid(), "started": _now_stamp()}
    info_path = Path(state_dir) / SERVE_INFO
    tmp = info_path.with_name(f".{SERVE_INFO}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(info, sort_keys=True))
    os.replace(tmp, info_path)

    def on_signal(signum, frame):
        stop.set()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
    thread = threading.Thread(target=server.serve_forever, args=(0.2,), name="gateway-serve",
                              daemon=True)
    thread.start()
    try:
        while not stop.wait(1.0):
            if parent_pid and os.getppid() != parent_pid:
                logger.info("supervising daemon (pid %s) is gone: stopping", parent_pid)
                break
            if not thread.is_alive():
                break
    finally:
        server.shutdown()
        server.server_close()
        try:
            if (read_serve_info(state_dir) or {}).get("pid") == os.getpid():
                info_path.unlink()
        except OSError:
            pass
        os.close(lock_fd)
    return 0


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


# Exit status of a gateway that found another one already serving its state
# dir: the supervisor adopts that one instead of counting a failure
EXIT_ALREADY_SERVED = 3
EXIT_CONFIG = 2


def serve_from_config(*, port: Optional[int] = None, host: Optional[str] = None,
                      upstream_url: Optional[str] = None, upstream_key_env: Optional[str] = None,
                      admin_key_env: Optional[str] = None, state_dir: Optional[str] = None,
                      timeout: Optional[float] = None, supervised: bool = False,
                      parent_pid: Optional[int] = None, out=None) -> int:
    """Run the gateway with ``billing.gateway``'s settings (arguments override them).

    What ``overcode gateway serve`` and the daemon's supervisor
    (``python -m overcode.gateway_server``) both run. Returns the exit status;
    messages go to ``out`` (stderr) and never hold a secret.
    """
    import sys

    from .config import get_gateway_config
    from .gateway import admin_key
    from .secrets_store import SecretError

    out = out or sys.stderr
    cfg = get_gateway_config() or {}
    for warning in cfg.get("warnings") or []:
        print(f"config: {warning}", file=out)
    ucfg = dict(cfg.get("upstream") or {})
    if not ucfg:
        from .config import _gateway_upstream
        ucfg = _gateway_upstream(None, [])
    if upstream_url:
        ucfg["url"] = upstream_url
    if upstream_key_env:
        ucfg.update(auth="bearer" if ucfg.get("auth") == "none" else ucfg.get("auth"),
                    key_env=upstream_key_env)
    try:
        if admin_key_env:
            key = os.environ.get(admin_key_env) or ""
            if not key:
                print(f"error: ${admin_key_env} is not set", file=out)
                return EXIT_CONFIG
        else:
            key = admin_key(cfg) or ""
        if timeout:
            ucfg["timeout_seconds"] = timeout
        upstream = upstream_from_config(ucfg)
        upstream.ssl_context()  # a bad CA bundle fails here, not on the first call
    except (UpstreamError, SecretError) as e:
        print(f"error: {e}", file=out)
        return EXIT_CONFIG
    port = port or cfg.get("port") or DEFAULT_PORT
    host = host or cfg.get("bind") or "127.0.0.1"
    directory = Path(state_dir) if state_dir else default_state_dir()
    if serve_lock_held(directory):
        info = read_serve_info(directory) or {}
        print(f"a gateway already serves {directory} (pid {info.get('pid', '?')})", file=out)
        return EXIT_ALREADY_SERVED
    state = GatewayState(directory)
    if cfg.get("mode") == "local" and host == cfg.get("bind") and port == cfg.get("port"):
        url = cfg["url"]
    else:
        reach = "127.0.0.1" if host in ("0.0.0.0", "::", "*") else host
        url = f"http://{'[' + reach + ']' if ':' in reach else reach}:{port}"
    info = {"url": url, "port": port, "bind": host, "advertise_url": cfg.get("advertise_url") or url,
            "fingerprint": config_fingerprint(cfg), "supervised": supervised,
            "upstream": upstream.describe()}
    try:
        server = make_server(state, host=host, port=port, upstream=upstream, admin_key=key,
                             info=info)
    except OSError as e:
        print(f"error: cannot listen on {host}:{port}: {e.strerror or e}", file=out)
        return EXIT_CONFIG
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    print(f"overcode gateway on {url} (proxy /v1 -> {upstream.url}, auth {upstream.auth}; "
          f"usage log {state.usage_path}; {len(state.agents)} agents, {len(state.offsets)} events)",
          file=out, flush=True)
    try:
        return run(server, directory, info, parent_pid=parent_pid)
    except ServeLockHeld as e:
        server.server_close()
        print(str(e), file=out)
        return EXIT_ALREADY_SERVED


def main(argv=None) -> int:
    """``python -m overcode.gateway_server``: the gateway as the daemon runs it."""
    import argparse

    from .paths import mark_entry_point

    mark_entry_point()
    parser = argparse.ArgumentParser(description="overcode spend gateway (supervised)")
    parser.add_argument("--supervised", action="store_true")
    parser.add_argument("--parent-pid", type=int, default=None)
    parser.add_argument("--state-dir", default=None)
    args = parser.parse_args(argv)
    return serve_from_config(supervised=args.supervised, parent_pid=args.parent_pid,
                             state_dir=args.state_dir)


if __name__ == "__main__":
    raise SystemExit(main())
