"""``overcode gateway serve``: proxying, metering (streamed too), 401/429, the usage log.

A fake upstream on localhost stands in for OpenAI; tokens and keys are synthetic.
"""

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from overcode.gateway import GatewayClient
from overcode.gateway_server import GatewayState, make_server, usage_of

UPSTREAM_KEY = "sk-test-upstream"
ADMIN = "admin-test-key"
TOKEN = "ocg_agent-1.0123456789abcdef0123456789abcdef"
SUB = "ocg_agent-1.helper.fedcba9876543210fedcba9876543210"


class Upstream(BaseHTTPRequestHandler):
    """A fake OpenAI: chat (plain and SSE), responses (SSE), embeddings."""
    protocol_version = "HTTP/1.0"
    seen: list = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append({"path": self.path, "auth": self.headers.get("Authorization"),
                                "task": self.headers.get("X-Overcode-Task"), "body": body})
        if self.path.endswith("/fail"):
            self._json(400, {"error": {"message": "bad"}})
        elif self.path.endswith("/embeddings"):
            self._json(200, {"model": "text-embedding-3-small",
                             "usage": {"prompt_tokens": 8, "total_tokens": 8}, "data": []})
        elif self.path.endswith("/responses") and body.get("stream"):
            self._sse([{"type": "response.output_text.delta", "delta": "hi"},
                       {"type": "response.completed", "response": {
                           "model": "gpt-4o-mini", "usage": {"input_tokens": 12, "output_tokens": 3,
                                                             "input_tokens_details": {"cached_tokens": 4}}}}],
                      done=False)
        elif body.get("stream"):
            chunks = [{"model": "gpt-4o-mini", "choices": [{"delta": {"content": "h"}}]},
                      {"model": "gpt-4o-mini", "choices": [{"delta": {"content": "i"}}]}]
            if (body.get("stream_options") or {}).get("include_usage"):
                chunks.append({"model": "gpt-4o-mini", "choices": [],
                               "usage": {"prompt_tokens": 20, "completion_tokens": 2}})
            self._sse(chunks)
        else:
            self._json(200, {"model": "gpt-4o-mini-2024-07-18", "choices": [{"message": {"content": "hi"}}],
                             "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                                       "prompt_tokens_details": {"cached_tokens": 2}}})

    def _json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _sse(self, chunks, done=True):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for c in chunks:
            self.wfile.write(f"data: {json.dumps(c)}\n\n".encode())
        if done:
            self.wfile.write(b"data: [DONE]\n\n")


def _serve(server):
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    return server


@pytest.fixture
def upstream():
    Upstream.seen = []
    server = _serve(ThreadingHTTPServer(("127.0.0.1", 0), Upstream))
    yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    server.shutdown()
    server.server_close()


def _flat_price(model, fields):
    return (fields["input_tokens"] + fields["output_tokens"] + fields["cache_read_input_tokens"]) * 0.001


class Gateway:
    def __init__(self, state_dir, upstream):
        self.state_dir, self.upstream = state_dir, upstream
        self.start()

    def start(self):
        self.state = GatewayState(self.state_dir, pricer=_flat_price)
        self.server = _serve(make_server(self.state, port=0, upstream=self.upstream,
                                         upstream_key=UPSTREAM_KEY, admin_key=ADMIN, timeout=5))
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def admin(self):
        return GatewayClient(self.url, ADMIN, timeout=5)

    def call(self, path, body, token=TOKEN, headers=None):
        request = urllib.request.Request(self.url + "/v1" + path, data=json.dumps(body).encode(),
                                         method="POST")
        request.add_header("Content-Type", "application/json")
        request.add_header("Authorization", f"Bearer {token}")
        for k, v in (headers or {}).items():
            request.add_header(k, v)
        try:
            with urllib.request.urlopen(request, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()


@pytest.fixture
def gw(tmp_path, upstream):
    g = Gateway(tmp_path / "gw", upstream)
    g.admin().put_allowances([{"token": TOKEN, "agent_id": "agent-1", "agent_name": "lead",
                               "limit_usd": None, "metered_usd": 0.0,
                               "subs": [{"sub": "helper", "token": SUB}]}])
    yield g
    g.stop()


class TestUsageShapes:
    def test_chat_responses_and_embeddings(self):
        assert usage_of({"prompt_tokens": 10, "completion_tokens": 5,
                         "prompt_tokens_details": {"cached_tokens": 2}}) == {
            "input_tokens": 8, "output_tokens": 5, "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 2}
        assert usage_of({"input_tokens": 12, "output_tokens": 3,
                         "input_tokens_details": {"cached_tokens": 4}})["cache_read_input_tokens"] == 4
        assert usage_of({"prompt_tokens": 8, "total_tokens": 8})["input_tokens"] == 8
        assert usage_of({"weird": 1}) is None
        assert usage_of(None) is None


class TestProxy:
    def test_a_call_goes_upstream_with_the_real_key_and_is_metered(self, gw):
        status, body = gw.call("/chat/completions", {"model": "gpt-4o-mini", "messages": []},
                               headers={"X-Overcode-Task": "wft-42"})
        assert status == 200 and json.loads(body)["choices"]
        seen = Upstream.seen[-1]
        assert seen["auth"] == f"Bearer {UPSTREAM_KEY}"  # never the caller's token
        assert seen["task"] is None  # overcode's header stays here
        page = gw.admin().usage()
        (event,) = page["events"]
        assert event["token"] == TOKEN and event["provider"] == "openai"
        assert event["model"] == "gpt-4o-mini-2024-07-18"
        assert (event["input_tokens"], event["output_tokens"], event["cache_read_input_tokens"]) == (8, 5, 2)
        assert event["task"] == "wft-42"
        assert "cost_usd" not in event and "_px" not in event  # overcode prices it
        assert page["next"] == 1 and page["more"] is False

    def test_streamed_chat_gets_usage_and_hides_the_extra_chunk(self, gw):
        status, body = gw.call("/chat/completions", {"model": "gpt-4o-mini", "stream": True})
        assert status == 200
        assert Upstream.seen[-1]["body"]["stream_options"] == {"include_usage": True}
        assert '"usage"' not in body and "[DONE]" in body  # the client did not ask for it
        (event,) = gw.admin().usage()["events"]
        assert (event["input_tokens"], event["output_tokens"]) == (20, 2)

    def test_streamed_chat_keeps_the_usage_chunk_when_asked(self, gw):
        status, body = gw.call("/chat/completions", {"model": "gpt-4o-mini", "stream": True,
                                                     "stream_options": {"include_usage": True}})
        assert '"usage"' in body
        assert len(gw.admin().usage()["events"]) == 1

    def test_streamed_responses_metered_from_the_final_event(self, gw):
        status, body = gw.call("/responses", {"model": "gpt-4o-mini", "stream": True})
        assert status == 200 and "response.completed" in body
        (event,) = gw.admin().usage()["events"]
        assert (event["input_tokens"], event["output_tokens"], event["cache_read_input_tokens"]) == (8, 3, 4)

    def test_embeddings_metered(self, gw):
        gw.call("/embeddings", {"model": "text-embedding-3-small", "input": "x"})
        (event,) = gw.admin().usage()["events"]
        assert event["input_tokens"] == 8 and event["model"] == "text-embedding-3-small"

    def test_an_upstream_error_is_passed_on_unmetered(self, gw):
        status, _ = gw.call("/fail", {"model": "m"})
        assert status == 400
        assert gw.admin().usage()["events"] == []

    def test_a_sub_token_is_accepted_and_logged_as_itself(self, gw):
        assert gw.call("/chat/completions", {"model": "gpt-4o-mini"}, token=SUB)[0] == 200
        (event,) = gw.admin().usage()["events"]
        assert event["token"] == SUB and event["agent_id"] == "agent-1"


class TestRefusals:
    def test_unknown_token_401(self, gw):
        status, body = gw.call("/chat/completions", {"model": "m"}, token="ocg_nobody.00")
        assert status == 401
        assert json.loads(body)["error"]["type"] == "overcode_unknown_token"
        assert Upstream.seen == []

    def test_no_token_401(self, gw):
        assert gw.call("/chat/completions", {"model": "m"}, token="")[0] == 401

    def test_over_the_limit_429_counting_all_the_agents_tokens(self, gw):
        gw.admin().put_allowances([{"token": TOKEN, "agent_id": "agent-1", "agent_name": "lead",
                                    "limit_usd": 0.02, "metered_usd": 0.0,
                                    "subs": [{"sub": "helper", "token": SUB}]}])
        # 8 + 5 + 2 tokens at $0.001: $0.015, under the limit
        assert gw.call("/chat/completions", {"model": "gpt-4o-mini"}, token=SUB)[0] == 200
        assert gw.call("/chat/completions", {"model": "gpt-4o-mini"})[0] == 200  # $0.03 now
        status, body = gw.call("/chat/completions", {"model": "gpt-4o-mini"}, token=SUB)
        assert status == 429
        error = json.loads(body)["error"]
        assert error["type"] == "overcode_budget_exceeded"
        assert error["agent_name"] == "lead" and error["limit_usd"] == 0.02
        assert "lead" in error["message"]

    def test_overcodes_view_counts_when_it_is_higher(self, gw):
        gw.admin().put_allowances([{"token": TOKEN, "agent_id": "agent-1", "limit_usd": 1.0,
                                    "metered_usd": 1.0}])
        assert gw.call("/chat/completions", {"model": "m"})[0] == 429

    def test_a_token_dropped_from_the_push_is_revoked(self, gw):
        gw.admin().put_allowances([])
        assert gw.call("/chat/completions", {"model": "m"})[0] == 401

    def test_admin_endpoints_need_the_admin_key(self, gw):
        from overcode.gateway import GatewayError
        with pytest.raises(GatewayError):
            GatewayClient(gw.url, "wrong", timeout=5).usage()
        with pytest.raises(GatewayError):
            GatewayClient(gw.url, TOKEN, timeout=5).put_allowances([])

    def test_a_body_too_large_is_refused(self, gw, monkeypatch):
        import overcode.gateway_server as gs
        monkeypatch.setattr(gs, "MAX_BODY", 10)
        assert gw.call("/chat/completions", {"model": "gpt-4o-mini", "pad": "x" * 50})[0] == 413


class TestRestart:
    def test_the_log_cursor_and_allowances_survive_a_restart(self, gw):
        for _ in range(3):
            gw.call("/chat/completions", {"model": "gpt-4o-mini"})
        first = gw.admin().usage(limit=2)
        assert [e["id"] for e in first["events"]] == [1, 2] and first["more"]
        gw.stop()
        gw.start()
        # the allowance push is remembered: the token still works
        assert gw.call("/chat/completions", {"model": "gpt-4o-mini"})[0] == 200
        rest = gw.admin().usage(after=first["next"])
        assert [e["id"] for e in rest["events"]] == [3, 4] and not rest["more"]
        # and the running total too
        assert gw.state.spent[TOKEN] == pytest.approx(4 * 0.015)

    def test_a_torn_last_line_is_cut(self, gw):
        gw.call("/chat/completions", {"model": "gpt-4o-mini"})
        gw.stop()
        with open(gw.state.usage_path, "ab") as f:
            f.write(b'{"id": 2, "tok')
        gw.start()
        gw.call("/chat/completions", {"model": "gpt-4o-mini"})
        assert [e["id"] for e in gw.admin().usage()["events"]] == [1, 2]
