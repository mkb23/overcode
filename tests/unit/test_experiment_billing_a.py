"""Experiment billing phase A: sub-tokens, tree allowances, skip_backends, and
miscellaneous spend from the CLI (rates, periods, idempotency, token attribution).

``docs/design/experiment-billing.md``. Synthetic records only.
"""

import json
import os
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from overcode import gateway
from overcode.cli import app
from overcode.external_spend import (RecordError, parse_duration, parse_period, parse_rate,
                                     period_key, rate_cost)
from overcode.gateway import (allowances, issue_sub, issued_subs, parse_token, sub_label,
                              token_for, tree_remaining, worker_env)
from overcode.launcher import AgentLauncher
from overcode.session_manager import SessionManager
from overcode.tmux_manager import TmuxManager
from tests.tmux_doubles import MockTmux

runner = CliRunner()
CFG = {"url": "http://gw.invalid/overcode", "admin_key_env": "OVERCODE_GATEWAY_KEY",
       "env": {"OPENAI_BASE_URL": "http://127.0.0.1:1/v1", "OPENAI_API_KEY": "{token}"},
       "sync_seconds": 30.0, "timeout_seconds": 5.0, "skip_backends": None, "warnings": []}


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("OVERCODE_") and key not in ("OVERCODE_DIR", "OVERCODE_TMUX_SOCKET"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OVERCODE_STATE_DIR", str(tmp_path / "sessions"))
    with patch("overcode.launcher.require_tmux"), \
         patch("overcode.launcher.require_agent_cli"), \
         patch("overcode.launcher.time.sleep"):
        yield


@pytest.fixture
def sm():
    return SessionManager(skip_git_detection=True)


@pytest.fixture
def launcher(sm):
    return AgentLauncher("agents", TmuxManager("agents", tmux=MockTmux()), sm)


def _child(launcher, parent, **kw):
    with patch.dict(os.environ, {"OVERCODE_SESSION_NAME": parent}):
        return launcher.launch(**kw)


class TestSubTokens:
    def test_issue_verify_and_list(self, sm):
        token = issue_sub(sm.ledger.dir, "agent-1", "Grid Search #2")
        assert token.startswith("ocg_agent-1.grid-search-2.")
        assert parse_token(sm.ledger.dir, token) == ("agent-1", "grid-search-2")
        assert parse_token(sm.ledger.dir, token_for(sm.ledger.dir, "agent-1")) == ("agent-1", None)
        assert list(issued_subs(sm.ledger.dir)["agent-1"]) == ["grid-search-2"]
        # The same label again: the same token, listed once
        assert issue_sub(sm.ledger.dir, "agent-1", "grid-search-2") == token
        assert len(issued_subs(sm.ledger.dir)["agent-1"]) == 1

    def test_a_sub_token_cannot_be_forged_or_moved(self, sm):
        token = token_for(sm.ledger.dir, "agent-1", "helper")
        mac = token.rsplit(".", 1)[1]
        assert parse_token(sm.ledger.dir, f"ocg_agent-1.other.{mac}") is None
        assert parse_token(sm.ledger.dir, f"ocg_agent-2.helper.{mac}") is None
        # The agent's own MAC does not make a sub-token
        own = token_for(sm.ledger.dir, "agent-1").rsplit(".", 1)[1]
        assert parse_token(sm.ledger.dir, f"ocg_agent-1.helper.{own}") is None
        assert parse_token(sm.ledger.dir, "ocg_agent-1.BAD LABEL." + mac) is None

    def test_labels(self):
        assert sub_label("  Eval Runner ") == "eval-runner"
        assert len(sub_label("")) == 8
        assert len(sub_label("x" * 100)) == 40

    def test_a_token_is_found_in_a_prompt(self, sm):
        token = token_for(sm.ledger.dir, "6f1c-ab", "sweep")
        text = f"Run the sweep. Use OPENAI_API_KEY={token} for evals."
        assert gateway.TOKEN_IN_TEXT.findall(text) == [token]
        own = token_for(sm.ledger.dir, "6f1c-ab")
        assert gateway.TOKEN_IN_TEXT.findall(f"key: {own}.") == [own]

    def test_allowances_list_an_agents_sub_tokens_under_it(self, launcher, sm):
        lead = launcher.launch(name="lead")
        token = issue_sub(sm.ledger.dir, lead.id, "helper")
        (entry,) = allowances(sm)
        assert entry["subs"] == [{"sub": "helper", "token": token}]

    def test_the_cli_issues_one(self, launcher, sm):
        lead = launcher.launch(name="lead")
        result = runner.invoke(app, ["spend", "token", "--sub", "helper", "--agent", "lead"])
        assert result.exit_code == 0, result.output
        assert parse_token(sm.ledger.dir, result.output.strip()) == (lead.id, "helper")


class TestTreeAllowance:
    def test_a_leaf_gets_its_budget_less_its_charged_spend(self, launcher, sm):
        lead = launcher.launch(name="lead", budget_usd=5.0)
        sm.update_stats(lead.id, estimated_cost_usd=1.0, external_cost_usd=0.5,
                        external_gateway_usd=0.5)
        (entry,) = allowances(sm)
        # cumulative as the gateway counts: metered so far + room
        assert entry["limit_usd"] == pytest.approx(0.5 + 3.5)

    def test_recorded_spend_shrinks_the_room_not_the_gateways_count(self, launcher, sm):
        """A rental is charged (less room) but was never metered by the
        gateway: it must not be added to the limit the gateway compares
        its own metering with (the demo caught this)."""
        lead = launcher.launch(name="lead", budget_usd=1.0)
        sm.update_stats(lead.id, external_cost_usd=1.2, external_gateway_usd=0.2)
        (entry,) = allowances(sm)
        assert entry["limit_usd"] == pytest.approx(0.2)  # = what it metered: refused
        assert entry["metered_usd"] == pytest.approx(0.2)

    def test_no_budget_anywhere_is_no_limit(self, launcher, sm):
        launcher.launch(name="lead")
        assert allowances(sm)[0]["limit_usd"] is None

    def test_an_ancestors_budget_caps_an_unbudgeted_child(self, launcher, sm):
        lead = launcher.launch(name="lead", budget_usd=2.0)
        kid = _child(launcher, "lead", name="kid")
        sm.update_stats(lead.id, estimated_cost_usd=1.5)
        room = tree_remaining(sm.list_sessions())
        assert room[kid.id] == pytest.approx(0.5)
        sm.update_stats(kid.id, external_cost_usd=0.5, external_gateway_usd=0.5)
        room = tree_remaining(sm.list_sessions())
        assert room[kid.id] == pytest.approx(0.0) and room[lead.id] == pytest.approx(0.0)
        by_id = {a["agent_id"]: a for a in allowances(sm)}
        assert by_id[kid.id]["limit_usd"] == pytest.approx(0.5)  # = what it metered: refused

    def test_grants_are_counted_once(self, launcher, sm):
        lead = launcher.launch(name="lead", budget_usd=10.0)
        kid = _child(launcher, "lead", name="kid", budget_usd=4.0)
        assert sm.get_session(lead.id).cost_budget_usd == pytest.approx(6.0)
        sm.update_stats(kid.id, estimated_cost_usd=4.0)  # the kid spent its grant
        room = tree_remaining(sm.list_sessions())
        assert room[kid.id] == pytest.approx(0.0)
        assert room[lead.id] == pytest.approx(6.0)  # the tree had 10, spent 4

    def test_the_tightest_ancestor_wins(self, launcher, sm):
        root = launcher.launch(name="root", budget_usd=10.0)
        mid = _child(launcher, "root", name="mid", budget_usd=5.0)
        leaf = _child(launcher, "mid", name="leaf")
        # root's tree: its 5 + the 5 it granted mid; root itself spends 9.9 of it
        sm.update_stats(root.id, estimated_cost_usd=9.9)
        room = tree_remaining(sm.list_sessions())
        assert room[leaf.id] == pytest.approx(0.1)
        assert room[mid.id] == pytest.approx(0.1)
        sm.update_stats(root.id, estimated_cost_usd=0.0)
        sm.update_stats(leaf.id, external_cost_usd=4.0)
        room = tree_remaining(sm.list_sessions())
        assert room[leaf.id] == pytest.approx(1.0)  # mid's tree: 5 - 4

    def test_a_cycle_does_not_hang(self, launcher, sm):
        a = launcher.launch(name="a", budget_usd=1.0)
        b = launcher.launch(name="b", budget_usd=1.0)
        sm.update_session(a.id, parent_session_id=b.id)
        sm.update_session(b.id, parent_session_id=a.id)
        room = tree_remaining(sm.list_sessions())
        assert set(room) == {a.id, b.id}


class TestSkipBackends:
    def test_a_skipped_backend_gets_only_the_token_var(self, sm):
        env = worker_env(CFG, sm.ledger.dir, "a1", backend="codex")
        assert env == {"OVERCODE_GATEWAY_TOKEN": token_for(sm.ledger.dir, "a1")}
        for name in ("opencode", "opencode2", "hermes", "grok"):
            assert "OPENAI_API_KEY" not in worker_env(CFG, sm.ledger.dir, "a1", backend=name)

    def test_claude_gets_the_full_env(self, sm):
        env = worker_env(CFG, sm.ledger.dir, "a1", backend="claude-code")
        assert env["OPENAI_API_KEY"] == token_for(sm.ledger.dir, "a1")

    def test_the_list_is_configurable(self, sm):
        cfg = dict(CFG, skip_backends=["claude-code"])
        assert "OPENAI_API_KEY" not in worker_env(cfg, sm.ledger.dir, "a1", backend="claude-code")
        assert "OPENAI_API_KEY" in worker_env(cfg, sm.ledger.dir, "a1", backend="codex")

    def test_config_parses_and_warns(self, monkeypatch):
        from overcode import config
        monkeypatch.setattr(config, "_get_config_value", lambda key, default=None: {
            "url": "http://x", "skip_backends": ["codex", "nonsense"]})
        cfg = config.get_gateway_config()
        assert cfg["skip_backends"] == ["codex", "nonsense"]
        assert any("nonsense" in w for w in cfg["warnings"])
        monkeypatch.setattr(config, "_get_config_value", lambda key, default=None: {
            "url": "http://x", "skip_backends": 7})
        assert config.get_gateway_config()["skip_backends"] is None

    def test_a_codex_launch_line_has_only_the_token_var(self, launcher, sm):
        with patch("overcode.config.get_gateway_config", return_value=CFG), \
             patch("overcode.launcher.require_agent_cli"), \
             patch.object(launcher.tmux, "send_keys", wraps=launcher.tmux.send_keys) as send:
            agent = launcher.launch(name="cx", backend="codex")
        typed = " ".join(str(a) for call in send.call_args_list for a in call.args)
        assert f"OVERCODE_GATEWAY_TOKEN={token_for(sm.ledger.dir, agent.id)}" in typed
        assert "OPENAI_API_KEY=" not in typed and "OPENAI_BASE_URL=" not in typed


class TestRatesAndPeriods:
    def test_rates(self):
        assert parse_rate("2.40/h") == pytest.approx(2.40 / 3600)
        assert parse_rate("$0.05/min") == pytest.approx(0.05 / 60)
        assert parse_rate("48/day") == pytest.approx(2 / 3600)
        assert parse_rate("3") == pytest.approx(3 / 3600)  # bare: per hour
        for bad in ("x/h", "1/fortnight", "-1/h"):
            with pytest.raises(RecordError):
                parse_rate(bad)

    def test_durations(self):
        assert parse_duration("1h") == 3600
        assert parse_duration("1h30m") == 5400
        assert parse_duration("PT1H30M") == 5400
        assert parse_duration("1d") == 86400
        for bad in ("", "soon", "1h junk", "0m"):
            with pytest.raises(RecordError):
                parse_duration(bad)

    def test_periods_and_their_key(self):
        start, seconds = parse_period("2026-12-02T18:00:00Z/1h")
        assert seconds == 3600 and start == datetime(2026, 12, 2, 18, tzinfo=timezone.utc)
        start2, seconds2 = parse_period("2026-12-02T19:00+01:00/2026-12-02T20:00+01:00")
        assert period_key(start, seconds) == period_key(start2, seconds2) == "2026-12-02T18:00:00Z/3600s"
        with pytest.raises(RecordError):
            parse_period("2026-12-02T18:00/2026-12-02T17:00")
        with pytest.raises(RecordError):
            parse_period("tomorrow")

    def test_rate_times_period(self):
        _, seconds = parse_period("2026-12-02T18:00Z/90m")
        assert rate_cost(parse_rate("2.40/h"), seconds) == pytest.approx(3.60)


def _record(*args, env=None):
    with patch.dict(os.environ, env or {}):
        return runner.invoke(app, ["spend", "record", *args, "--json"])


RENT = ["--resource", "gpu-test", "--rate", "2.40/h", "--period", "2026-12-02T18:00Z/1h",
        "--category", "compute"]


class TestMiscSpend:
    def test_a_rental_tick_twice_lands_once(self, launcher, sm):
        lead = launcher.launch(name="lead", billing_code="exp1")
        first = _record(*RENT, "--agent", "lead")
        assert first.exit_code == 0, first.output
        out = json.loads(first.output)
        assert out["cost"] == pytest.approx(2.40) and out["category"] == "compute"
        again = _record(*RENT, "--agent", "lead")
        assert again.exit_code == 0
        assert json.loads(again.output)["duplicate"] is True
        # the same period written another way is the same key
        third = _record("--resource", "gpu-test", "--rate", "2.40/h", "--period",
                        "2026-12-02T19:00+01:00/60m", "--category", "compute", "--agent", "lead")
        assert json.loads(third.output)["duplicate"] is True
        stats = sm.get_session(lead.id).stats
        assert stats.external_cost_usd == pytest.approx(2.40)
        assert stats.external_by_category == {"compute": pytest.approx(2.40)}
        totals = sm.ledger.named(sm.ledger.totals())["exp1"]
        assert totals["ext_by"] == {"compute": pytest.approx(2.40)}
        # the next hour is a new record, on the same run
        nxt = _record("--resource", "gpu-test", "--rate", "2.40/h", "--period",
                      "2026-12-02T19:00Z/1h", "--category", "compute", "--agent", "lead")
        assert json.loads(nxt.output)["run_cost"] == pytest.approx(4.80)

    def test_an_explicit_id_is_the_key(self, launcher, sm):
        launcher.launch(name="lead")
        assert _record("--usd", "1", "--id", "inv-7", "--agent", "lead").exit_code == 0
        assert json.loads(_record("--usd", "1", "--id", "inv-7", "--agent", "lead").output)["duplicate"]

    def test_keys_survive_the_run_state_being_forgotten(self, launcher, sm):
        launcher.launch(name="lead")
        _record("--usd", "1", "--id", "inv-8", "--agent", "lead")
        (sm.ledger.dir / "external.json").unlink()
        assert json.loads(_record("--usd", "1", "--id", "inv-8", "--agent", "lead").output)["duplicate"]

    def test_default_categories(self, launcher, sm):
        lead = launcher.launch(name="lead")
        _record("--usd", "1", "--agent", "lead")
        _record("--model", "gpt-4o-mini", "--in", "1000", "--agent", "lead")
        _record("--usd", "0.5", "--category", "Datasets", "--agent", "lead")  # free word
        by = sm.get_session(lead.id).stats.external_by_category
        assert set(by) == {"other", "llm", "datasets"}

    def test_attribution_by_token_sub_token_agent_and_code(self, launcher, sm):
        lead = launcher.launch(name="lead", billing_code="exp1")
        token = token_for(sm.ledger.dir, lead.id)
        out = json.loads(_record("--usd", "1", env={"OVERCODE_GATEWAY_TOKEN": token}).output)
        assert out["agent"] == lead.id
        sub = issue_sub(sm.ledger.dir, lead.id, "helper")
        out = json.loads(_record("--usd", "2", "--token", sub).output)
        assert out["agent"] == lead.id
        assert sm.get_session(lead.id).stats.external_by_sub == {"helper": {"other": pytest.approx(2.0)}}
        out = json.loads(_record("--usd", "1", "--code", "misc").output)
        assert out["agent"] is None and out["code_name"] == "misc"
        # an explicit agent wins over the env token
        other = launcher.launch(name="other")
        out = json.loads(_record("--usd", "1", "--agent", "other",
                                 env={"OVERCODE_GATEWAY_TOKEN": token}).output)
        assert out["agent"] == other.id

    def test_a_bad_token_records_nothing(self, launcher, sm):
        launcher.launch(name="lead")
        result = _record("--usd", "1", "--token", "ocg_x.0123456789abcdef0123456789abcdef")
        assert result.exit_code == 1 and "does not verify" in result.output
        assert not [r for r in sm.ledger.iter_rows() if r.get("external")]

    def test_an_archived_agent_bills_the_code_it_ended_on(self, launcher, sm):
        lead = launcher.launch(name="lead", billing_code="exp1")
        token = token_for(sm.ledger.dir, lead.id)
        sm.delete_session(lead.id)
        result = _record(*RENT, "--token", token)
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["code_name"] == "exp1"
        assert sm.ledger.named(sm.ledger.totals())["exp1"]["ext_by"]["compute"] == pytest.approx(2.4)

    def test_over_budget_lands_and_exits_non_zero(self, launcher, sm):
        lead = launcher.launch(name="lead", budget_usd=3.0)
        kid = _child(launcher, "lead", name="kid")
        ok = _record("--usd", "1", "--agent", "kid")
        assert ok.exit_code == 0
        over = _record(*RENT, "--agent", "kid")  # $2.40 more: the tree's $3 is spent
        assert over.exit_code == 3
        assert sm.get_session(kid.id).stats.external_cost_usd == pytest.approx(3.4)
        plain = runner.invoke(app, ["spend", "record", "--usd", "0.1", "--agent", "kid"])
        assert plain.exit_code == 3 and "over its budget" in plain.output
        assert sm.get_session(lead.id).cost_budget_usd == pytest.approx(3.0)

    def test_rate_needs_a_period_and_not_usd(self, launcher, sm):
        launcher.launch(name="lead")
        assert _record("--rate", "1/h", "--agent", "lead").exit_code == 1
        assert _record("--rate", "1/h", "--usd", "1", "--period", "2026-12-02T18:00Z/1h",
                       "--agent", "lead").exit_code == 1


class TestSyncAttribution:
    def test_sub_token_and_direct_events(self, launcher, sm):
        from overcode.gateway import sync
        from tests.unit.test_gateway import FakeGateway
        lead = launcher.launch(name="lead", billing_code="exp1", budget_usd=10.0)
        sub = issue_sub(sm.ledger.dir, lead.id, "helper")
        gw = FakeGateway()
        gw.emit(sub, model="gpt-4o-mini", cost_usd=0.5, input_tokens=10,
                t="2026-12-02T18:00:30Z", task="wft-1")
        gw.emit(token_for(sm.ledger.dir, lead.id), model="gpt-4o-mini", cost_usd=0.25,
                input_tokens=10, t="2026-12-02T18:01:10Z")
        sync(sm, gw)
        stats = sm.get_session(lead.id).stats
        assert stats.external_cost_usd == pytest.approx(0.75)
        assert stats.external_by_sub == {"helper": {"llm": pytest.approx(0.5)}}
        assert stats.external_direct_usd == pytest.approx(0.25)
        minute = datetime(2026, 12, 2, 18, 1, tzinfo=timezone.utc).timestamp()
        assert stats.external_direct_times == [[minute, pytest.approx(0.25)]]
        assert stats.external_by_category == {"llm": pytest.approx(0.75)}
        runs = {r["sid"] for r in sm.ledger.iter_rows() if r.get("external")}
        assert runs == {f"ext:gw-{lead.id}.helper", f"ext:gw-{lead.id}"}
        task_rows = [r for r in sm.ledger.iter_rows() if (r.get("source") or {}).get("task")]
        assert task_rows and task_rows[0]["source"]["task"] == "wft-1"
        # the push lists the sub-token under its agent
        (entry,) = gw.pushed
        assert entry["subs"] == [{"sub": "helper", "token": sub}]
