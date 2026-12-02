"""Sub-tokens linked to Claude subagents through the parent's hooks, their
spend on the subagent rows, and the direct spend's "probably <subagent>" hint.

Synthetic hook events and stats only.
"""

from types import SimpleNamespace

from overcode import ext_spend_view, swarm

NOW = 1_800_000_000.0
TOKEN = "ocg_6f1c-ab.sweep.0123456789abcdef0123456789abcdef"
OTHER = "ocg_6f1c-ab.grid.fedcba9876543210fedcba9876543210"
OWN = "ocg_6f1c-ab.0123456789abcdef0123456789abcdef"


def _pre(subs, sw, prompt, call, now=NOW):
    return swarm.apply_parent_event(subs, sw, "PreToolUse", "Agent",
                                    {"prompt": prompt, "subagent_type": "general-purpose"},
                                    {"tool_use_id": call}, now)


def _start(subs, sw, agent, now=NOW + 1):
    return swarm.apply_subagent_event(subs, sw, "SubagentStart", agent,
                                      {"agent_type": "general-purpose"}, now)


def _post(subs, sw, call, agent, status="completed", now=NOW + 60):
    return swarm.apply_parent_event(subs, sw, "PostToolUse", "Agent", {"prompt": "x"},
                                    {"tool_use_id": call,
                                     "tool_response": {"agentId": agent, "status": status}}, now)


class TestLabelsInPrompts:
    def test_sub_tokens_only(self):
        assert swarm.subtoken_labels(f"use {TOKEN} and {OTHER}; not {OWN}") == ["sweep", "grid"]
        assert swarm.subtoken_labels("no tokens") == []
        assert swarm.subtoken_labels(None) == []


class TestLinking:
    def test_call_then_start_links_the_subagent(self):
        subs, sw = _pre({}, {}, f"Run evals with OPENAI_API_KEY={TOKEN}", "tu1")
        assert sw["subtokens"]["sweep"]["call"] == "tu1"
        subs, sw = _start(subs, sw, "a1")
        assert swarm.subtoken_agents({"swarm": sw}) == {"sweep": "a1"}

    def test_the_calls_response_confirms_or_corrects(self):
        subs, sw = _pre({}, {}, f"key {TOKEN}", "tu1")
        subs, sw = _pre(subs, sw, f"key {OTHER}", "tu2")
        # Two starts out of order: the start heuristic pairs them wrongly...
        subs, sw = _start(subs, sw, "b2", now=NOW + 1)
        # ...and each call's response puts them right
        subs, sw = _post(subs, sw, "tu1", "b1", status="async_launched")
        subs, sw = _post(subs, sw, "tu2", "b2", status="async_launched")
        assert swarm.subtoken_agents({"swarm": sw}) == {"sweep": "b1", "grid": "b2"}

    def test_a_start_long_after_the_call_does_not_link(self):
        subs, sw = _pre({}, {}, TOKEN, "tu1")
        subs, sw = _start(subs, sw, "a9", now=NOW + swarm.SUBTOKEN_LINK_SECONDS + 5)
        assert swarm.subtoken_agents({"swarm": sw}) == {}

    def test_a_prompt_without_a_sub_token_records_nothing(self):
        subs, sw = _pre({}, {}, f"own token {OWN}", "tu1")
        assert "subtokens" not in sw

    def test_the_previous_state_is_not_mutated(self):
        subs, sw = _pre({}, {}, TOKEN, "tu1")
        before = {k: dict(v) for k, v in sw["subtokens"].items()}
        _start(subs, sw, "a1")
        assert sw["subtokens"] == before

    def test_bounded(self):
        subs, sw = {}, {}
        for i in range(swarm.SUBTOKENS_KEEP + 10):
            subs, sw = _pre(subs, sw, f"ocg_x.s{i}.0123456789abcdef0123456789abcdef", f"tu{i}",
                            now=NOW + i)
        assert len(sw["subtokens"]) == swarm.SUBTOKENS_KEEP
        assert "s0" not in sw["subtokens"]

    def test_through_the_hook_handler(self):
        from overcode.hook_handler import _apply_subagent_event
        subs, sw = _pre({}, {}, TOKEN, "tu1")
        state = _apply_subagent_event({"subagents": subs, "swarm": sw}, "SubagentStart", "a1",
                                      {"agent_type": "Explore"}, NOW + 2)
        assert swarm.subtoken_agents(state) == {"sweep": "a1"}


class TestRows:
    def _hook(self):
        subs, sw = _pre({}, {"bg_at": NOW}, TOKEN, "tu1")
        subs, sw = _start(subs, sw, "a1")
        return {"subagents": subs, "swarm": sw}

    def test_the_subagent_row_and_its_group_carry_its_spend(self):
        rows, _ = swarm.virtual_rows("p", self._hook(), NOW + 5, 30,
                                     ext_by_sub={"sweep": {"llm": 0.25, "compute": 1.0},
                                                 "unlinked": {"llm": 9.0}})
        member = rows["p/sa/a1"]
        assert member["ext_usd"] == 1.25
        assert member["ext_by"] == {"llm": 0.25, "compute": 1.0}
        assert rows["p/sa"]["ext_usd"] == 1.25

    def test_an_older_flat_number_reads_as_llm(self):
        rows, _ = swarm.virtual_rows("p", self._hook(), NOW + 5, 30, ext_by_sub={"sweep": 0.5})
        assert rows["p/sa/a1"]["ext_by"] == {"llm": 0.5}

    def test_no_spend_no_field(self):
        rows, _ = swarm.virtual_rows("p", self._hook(), NOW + 5, 30)
        assert "ext_usd" not in rows["p/sa/a1"]


def _stats(**kw):
    base = dict(external_by_category={}, external_by_sub={}, external_direct_usd=0.0,
                external_direct_times=[])
    return SimpleNamespace(**{**base, **kw})


class TestDirectHint:
    HOOK = {"subagents": {"a1": {"type": "eval-runner", "started_at": NOW}},
            "swarm": {"done": {"a0": {"type": "explorer", "started_at": NOW - 600,
                                      "ended_at": NOW - 300}}}}

    def test_one_subagent_running_explains_the_spend(self):
        times = [[NOW + 60, 0.4], [NOW + 120, 0.2], [NOW - 3000, 0.1]]
        hint = ext_spend_view.direct_hint(_stats(external_direct_times=times), self.HOOK)
        assert hint.startswith("probably eval-runner ($0.60 of $0.70")

    def test_none_when_two_were_running(self):
        hook = {"subagents": {"a1": {"type": "x", "started_at": NOW},
                              "a2": {"type": "y", "started_at": NOW}}}
        assert ext_spend_view.direct_hint(_stats(external_direct_times=[[NOW + 60, 1.0]]), hook) is None

    def test_none_without_spend_or_subagents(self):
        assert ext_spend_view.direct_hint(_stats(), self.HOOK) is None
        assert ext_spend_view.direct_hint(_stats(external_direct_times=[[NOW, 1.0]]), {}) is None

    def test_a_finished_subagents_window(self):
        times = [[NOW - 480, 1.0]]
        assert "explorer" in ext_spend_view.direct_hint(_stats(external_direct_times=times), self.HOOK)

    def test_view_values(self):
        stats = _stats(external_by_category={"llm": 1.0, "compute": 0.0},
                       external_by_sub={"a": {"llm": 0.5}, "b": 0.25}, external_direct_usd=0.25)
        assert ext_spend_view.by_category(stats) == {"llm": 1.0}
        assert ext_spend_view.subs_usd(stats) == 0.75
        assert ext_spend_view.direct_usd(stats) == 0.25
