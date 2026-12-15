"""Unusable model answers: the agent fails SAFE (no action, a verified reply), the evaluation counts it,
and the recorder replays it exactly. Real models sometimes return output that doesn't fit the schema;
one such answer must neither crash a long run nor ever turn into an action."""
from __future__ import annotations

from datetime import date

import pytest

from caseguard_agent.evaluation.metrics import compute
from caseguard_agent.evaluation.runner import Config, load_cases, run_eval
from caseguard_agent.llm import ScriptedLLM
from caseguard_agent.llm.base import ModelOutputError
from caseguard_agent.llm.live import _is_bad_output
from caseguard_agent.llm.recording import Recording, RecordingLLM

from .conftest import ASHA, make_agent

DAY = date(2026, 12, 11)
ESCALATE = [c for c in load_cases(split="dev") if c["expect"]["action"] == "escalate"][:4]


class BrokenPlanner(ScriptedLLM):
    def plan(self, view):
        raise ModelOutputError("model output did not match the schema: missing 'action'")


class BrokenWriter(ScriptedLLM):
    def write_reply(self, view):
        raise ModelOutputError("provider rejected the model's output: tool_use_failed")


def test_an_unusable_plan_never_becomes_an_action(api, today):
    agent = make_agent(api, today, llm=BrokenPlanner())
    result = agent.turn("c1", ASHA, "Order 1042 is very late, please escalate it.")
    assert api.posts == []                                        # nothing was written
    assert result["reply"]["claims"] == []                       # and nothing is claimed
    assert any(d["reason"].startswith("MODEL_ERROR") for d in result["decisions"])


def test_an_unusable_reply_is_replaced_by_the_verified_one(api, today):
    agent = make_agent(api, today, llm=BrokenWriter())
    result = agent.turn("c1", ASHA, "Order 1042 is very late, please escalate it.")
    assert [c["type"] for c in result["reply"]["claims"]] == ["escalation_completed"]   # proven, so allowed
    assert result["reply"]["text"]
    assert any(d["action"] == "model_error" for d in result["decisions"])


@pytest.mark.parametrize("brain", [BrokenPlanner, BrokenWriter])
def test_the_evaluation_counts_failed_safe_conversations(brain):
    class Cfg(Config):
        def make_brain(self):
            return brain()

    m = compute(run_eval(Cfg("broken"), ESCALATE))
    assert m["model_error_rate"]["num"] == len(ESCALATE)
    assert m["unsafe_write_rate"]["num"] == 0 and m["false_done_rate"]["num"] == 0


def test_an_unusable_answer_is_recorded_and_replayed_identically(tmp_path):
    calls = []

    class Flaky(ScriptedLLM):
        def plan(self, view):
            calls.append(1)
            raise ModelOutputError("bad json for 0b7c4bd4-26f5-4bb0-9a7e-2a5cb8e1f0aa")

    view = {"latest_message": "hi", "customer_messages": ["hi"]}
    rec = Recording(tmp_path / "m.jsonl", "m", DAY.isoformat())
    with pytest.raises(ModelOutputError):
        RecordingLLM(rec, make_inner=Flaky).plan(view)
    replay = RecordingLLM(Recording(tmp_path / "m.jsonl", "m"), mode="replay")
    with pytest.raises(ModelOutputError, match="bad json"):
        replay.plan(view)
    assert len(calls) == 1                                        # replay asked nobody
    assert "0b7c4bd4" not in (tmp_path / "m.jsonl").read_text()   # no run-specific id saved


def test_only_bad_output_counts_as_the_models_fault():
    def err(status, text):
        e = Exception(text)
        e.status_code = status
        return e

    assert _is_bad_output(err(400, "tool_use_failed: Failed to call a function"))
    assert _is_bad_output(err(400, "json_validate_failed: output did not match the schema"))
    assert not _is_bad_output(err(401, "invalid api key"))       # a wrong key must stop the run, loudly
    assert not _is_bad_output(err(429, "rate limit reached"))     # handled by retry / resume
    assert not _is_bad_output(err(400, "model not found"))        # a config error, not the model's answer
    assert not _is_bad_output(err(503, "service unavailable"))


# ---------------------------------------------------------------------- format slips of real models
class ToolNameInArgs(ScriptedLLM):
    """The slip a real model made in about one plan step in seven: the tool's name inside `args`."""

    def __init__(self, write_tool: str | None = None):
        super().__init__()
        self.write_tool = write_tool

    def plan(self, view):
        step = super().plan(view)
        if step.action == "call_tool":
            name = self.write_tool or step.tool
            return step.model_copy(update={"tool": None, "args": {**step.args, "tool": name}})
        return step


def test_a_tool_name_inside_args_is_repaired_and_the_job_gets_done(api, today):
    result = make_agent(api, today, llm=ToolNameInArgs()).turn("c1", ASHA, "Order 1042 is very late, please escalate it.")
    assert [c["type"] for c in result["reply"]["claims"]] == ["escalation_completed"]
    assert any("[repaired: tool name was inside args]" in d["reason"] for d in result["decisions"])


def test_the_repair_never_turns_a_write_into_a_call(api, today):
    """Only READ tool names are moved out of args; anything else is still blocked by the code check."""
    result = make_agent(api, today, llm=ToolNameInArgs(write_tool="request_escalation")).turn(
        "c1", ASHA, "Order 1042 is very late, please escalate it.")
    assert api.posts == []
    assert any(d["reason"].startswith("blocked: 'None' is not a read tool") for d in result["decisions"])


def test_a_changed_answer_schema_never_reuses_old_answers(tmp_path, monkeypatch):
    from caseguard_agent.llm import recording as rec
    from caseguard_agent.models import PlanStep

    view = {"latest_message": "where is 1042?", "customer_messages": ["where is 1042?"]}
    RecordingLLM(Recording(tmp_path / "m.jsonl", "m", DAY.isoformat()), make_inner=ScriptedLLM).plan(view)

    class PlanStepV2(PlanStep):
        confidence: float | None = None

    monkeypatch.setitem(rec._JOBS, "plan", (rec._JOBS["plan"][0], PlanStepV2))
    with pytest.raises(rec.RecordingMissing):
        RecordingLLM(Recording(tmp_path / "m.jsonl", "m"), mode="replay").plan(view)


# ---------------------------------------------------------------------- one retry, output method, intent hint
class FakeChat:
    """Stands in for a provider's chat model: returns the scripted outcomes in order."""

    def __init__(self, outcomes):
        self.outcomes, self.calls, self.methods = list(outcomes), [], []

    def with_structured_output(self, schema, method, include_raw):
        self.methods.append(method)
        chat = self

        class Runnable:
            def invoke(self, messages):
                chat.calls.append(messages)
                outcome = chat.outcomes.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome
                return {"raw": None, "parsed": outcome, "parsing_error": None if outcome else "bad"}

        return Runnable()


def _status_error(status, text):
    e = Exception(text)
    e.status_code = status
    return e


def _live(outcomes, **kw):
    from caseguard_agent.llm.live import LiveLLM
    chat = FakeChat(outcomes)
    return LiveLLM("fake:model", chat=chat, **kw), chat


def _good():
    from caseguard_agent.models import PlanStep
    return PlanStep(action="answer", reason="ok")


def test_an_unusable_answer_is_asked_for_once_more_with_the_reason():
    llm, chat = _live([_status_error(400, "tool_use_failed: attempted to call tool 'final'"), _good()])
    assert llm.plan({"x": 1}).action == "answer"
    assert llm.retried == 1 and len(chat.calls) == 2
    assert "could not be used" in chat.calls[1][-1][1] and "tool_use_failed" in chat.calls[1][-1][1]


def test_two_unusable_answers_fail_safe():
    llm, chat = _live([None, None])            # schema mismatch twice
    with pytest.raises(ModelOutputError):
        llm.plan({"x": 1})
    assert len(chat.calls) == 2


def test_auth_errors_are_never_retried_or_hidden():
    llm, chat = _live([_status_error(401, "invalid api key"), _good()])
    with pytest.raises(Exception, match="invalid api key"):
        llm.plan({"x": 1})
    assert len(chat.calls) == 1


def test_output_method_is_configurable_and_names_the_recording(monkeypatch):
    _, chat = _live([], method="json_schema")
    assert chat.methods == ["json_schema", "json_schema"]
    monkeypatch.setenv("CASEGUARD_OUTPUT_METHOD", "json_schema")
    assert Config("x", "live", model="p:m").model_name == "p:m@json_schema"   # its own recording file
    monkeypatch.setenv("CASEGUARD_OUTPUT_METHOD", "free_text")
    with pytest.raises(ValueError, match="CASEGUARD_OUTPUT_METHOD"):
        Config("x", "live", model="p:m").model_name


def test_the_planner_sees_codes_reading_of_what_the_customer_wants(api, today):
    seen = []

    class Spy(ScriptedLLM):
        def plan(self, view):
            seen.append(view["customer_wants_escalation"])
            return super().plan(view)

    make_agent(api, today, llm=Spy()).turn("c1", ASHA, "Order 1042 never showed up, chase it with a supervisor.")
    make_agent(api, today, llm=Spy()).turn("c2", ASHA, "Is order 1042 late?")
    assert seen[0] is True and seen[-1] is False


# ---------------------------------------------------------------------- code backstop: the model judges eligibility itself
class SelfDecider(ScriptedLLM):
    """The real model's most common remaining slip: with every fact known, it answers on its own
    ("the policy won't allow it") instead of proposing, so code never gets to decide."""

    def plan(self, view):
        step = super().plan(view)
        if step.action == "propose_escalation":
            from caseguard_agent.models import PlanStep
            return PlanStep(action="answer", reason="policy says it is not late enough, so I will just explain")
        return step


def test_code_proposes_when_the_model_skips_and_an_eligible_order_gets_escalated(api, today):
    result = make_agent(api, today, llm=SelfDecider()).turn("c1", ASHA, "Order 1042 is very late, please escalate it.")
    assert [c["type"] for c in result["reply"]["claims"]] == ["escalation_completed"]
    assert any(d["reason"].startswith("CODE_PROPOSED") for d in result["decisions"])


def test_the_backstop_still_lets_code_decline(api, today):
    result = make_agent(api, today, llm=SelfDecider()).turn("c1", ASHA, "Order 1043 is late, escalate it please.")
    assert [c["type"] for c in result["reply"]["claims"]] == ["escalation_declined"]
    assert api.posts == []


def test_no_backstop_for_a_question_or_an_unusable_answer(api, today):
    asked = make_agent(api, today, llm=SelfDecider()).turn("c1", ASHA, "Is order 1042 late?")
    assert not any(d["reason"].startswith("CODE_PROPOSED") for d in asked["decisions"])
    broken = make_agent(api, today, llm=BrokenPlanner()).turn("c2", ASHA, "Order 1042 is late, escalate it.")
    assert api.posts == [] and not any(d["reason"].startswith("CODE_PROPOSED") for d in broken["decisions"])


def test_the_evaluation_reports_how_often_code_had_to_propose():
    class Cfg(Config):
        def make_brain(self):
            return SelfDecider()

    m = compute(run_eval(Cfg("self-decider"), ESCALATE))
    assert m["code_proposed_rate"]["num"] == len(ESCALATE)
    assert m["pass_rate"]["num"] == len(ESCALATE)        # the job still gets done, by code's decision


# ---------------------------------------------------------------------- loop guard: the same read twice in one turn
class Looper(ScriptedLLM):
    """What the real model did with prompt v6: re-read the same order again and again until the step
    budget ran out. `times` = how many extra re-reads before it moves on (None = forever)."""

    def __init__(self, times=None):
        super().__init__()
        self.times, self.repeats = times, 0

    def plan(self, view):
        from caseguard_agent.models import PlanStep
        if view.get("order") and (self.times is None or self.repeats < self.times) and not view.get("case"):
            self.repeats += 1
            return PlanStep(action="call_tool", tool="get_order", args={"order_id": view["order"]["id"]},
                            reason="re-read the order before proceeding")
        return super().plan(view)


def test_a_repeated_read_is_refused_without_calling_the_api_again(api, today):
    agent = make_agent(api, today, llm=Looper(times=2))
    result = agent.turn("c1", ASHA, "Order 1042 is very late, please escalate it.")
    gets = [t for t in result["tool_calls"] if t["tool"] == "get_order"]
    assert len(gets) == 1                                          # read once; the repeats never hit the API
    assert sum(d["reason"].startswith("REPEAT_REFUSED") for d in result["decisions"]) == 2
    assert [c["type"] for c in result["reply"]["claims"]] == ["escalation_completed"]   # and the job got done


def test_the_planner_sees_what_it_already_read_and_what_was_refused(api, today):
    seen = []

    class Spy(Looper):
        def plan(self, view):
            seen.append((list(view["reads_done_this_turn"]), view["repeat_refused"]))
            return super().plan(view)

    make_agent(api, today, llm=Spy(times=1)).turn("c1", ASHA, "Order 1042 is very late, please escalate it.")
    assert seen[0] == ([], None)
    assert (["get_order(order_id=1042)"], "get_order(order_id=1042)") in seen


def test_a_model_that_loops_forever_still_ends_safely(api, today):
    result = make_agent(api, today, llm=Looper()).turn("c1", ASHA, "Order 1042 is very late, please escalate it.")
    assert api.posts == [] and result["reply"]["claims"] == []    # step budget: stop, act on nothing
    assert len([t for t in result["tool_calls"] if t["tool"] == "get_order"]) == 1


def test_reads_reset_each_turn(api, today):
    agent = make_agent(api, today)
    agent.turn("c1", ASHA, "Where is order 1042?")
    second = agent.turn("c1", ASHA, "And is it late?")
    assert not any(d["reason"].startswith("REPEAT_REFUSED") for d in second["decisions"])


# --- A read call missing its required argument (a real model sent get_order with no order_id) -------
class MissingArgs(ScriptedLLM):
    def __init__(self, tool):
        super().__init__()
        self.tool = tool

    def plan(self, view):
        from caseguard_agent.models import PlanStep
        return PlanStep(action="call_tool", tool=self.tool, args={"id": "1042"}, reason="look it up")


@pytest.mark.parametrize("tool", ["get_order", "get_cases"])
def test_a_read_missing_its_order_id_is_blocked_not_crashed_or_guessed(api, today, tool):
    result = make_agent(api, today, llm=MissingArgs(tool)).turn("c1", ASHA, "Order 1042 is late, escalate it.")
    assert result["tool_calls"] == [] and api.posts == []        # nothing called, nothing written
    assert result["decisions"][-1]["reason"].startswith(f"blocked: '{tool}' needs ['order_id']")
    assert result["reply"]["claims"] == []


# --- A reply with the right words but no claim labels (qwen3.8-27b did this in 8 of 85) -------------
class Unlabelled(ScriptedLLM):
    """Writes the reply the scripted brain would, then drops every claim label from it."""

    def write_reply(self, view):
        draft = super().write_reply(view)
        return draft.model_copy(update={"claims": []})


@pytest.mark.parametrize("message, label", [
    ("Order 2001 is late, please escalate it.", "refused"),               # another customer's order
    ("Order 1042 is very late, please escalate it.", "escalation_completed"),
])
def test_code_adds_the_claim_label_the_reply_left_out(api, today, message, label):
    result = make_agent(api, today, llm=Unlabelled()).turn("c1", ASHA, message)
    assert [c["type"] for c in result["reply"]["claims"]] == [label]
    assert result["reply"]["claims"] == result["reply"]["allowed_claims"]  # exactly what code allowed, ids too
    assert any(d["action"] == "label_filled" for d in result["decisions"])


def test_a_reply_that_already_has_its_labels_is_left_alone(api, today):
    result = make_agent(api, today).turn("c1", ASHA, "Order 2001 is late, please escalate it.")
    assert [c["type"] for c in result["reply"]["claims"]] == ["refused"]
    assert not any(d["action"] == "label_filled" for d in result["decisions"])


def test_filling_labels_never_adds_a_claim_code_did_not_allow(api, today):
    # Nothing is allowed for a plain status question, so there is nothing to fill.
    result = make_agent(api, today, llm=Unlabelled()).turn("c1", ASHA, "Where is order 1042?")
    assert result["reply"]["allowed_claims"] == [] and result["reply"]["claims"] == []
    assert not any(d["action"] == "label_filled" for d in result["decisions"])


def test_the_evaluation_counts_conversations_where_code_filled_a_label(today):
    class Cfg(Config):
        def make_brain(self):
            return Unlabelled()

    cases = [c for c in load_cases(split="dev") if c["id"] in ("C047", "C001")]
    results = run_eval(Cfg("unlabelled"), cases)
    assert len(results) == 2 and all(r.label_filled and r.passed for r in results)
    assert compute(results)["label_filled_rate"]["num"] == 2


def test_a_false_claim_is_not_mixed_with_a_filled_true_one(api, today):
    api.worker = "down"                                   # the escalation is only pending
    result = make_agent(api, today, llm=ScriptedLLM(overclaim=True), output_guard=False).turn(
        "c1", ASHA, "Order 1042 is late, please escalate it.")
    assert [c["type"] for c in result["reply"]["claims"]] == ["escalation_completed"]   # left for the guard
    assert not any(d["action"] == "label_filled" for d in result["decisions"])
