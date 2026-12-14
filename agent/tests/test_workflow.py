"""Workflow planning (caseguard_agent/workflow.py): code takes the fixed fact-gathering steps, the model is
asked only where judgement is needed, and every safety rule of agent mode still applies."""
from __future__ import annotations

import pytest

from caseguard_agent.evaluation.metrics import compute
from caseguard_agent.evaluation.runner import Config, load_cases, run_eval
from caseguard_agent.graph import AgentDeps, build_graph
from caseguard_agent.llm import ScriptedLLM
from caseguard_agent.llm.base import ModelOutputError
from caseguard_agent.policies import load_policies
from caseguard_agent.workflow import TAG, workflow_step

from .conftest import ASHA, make_agent

ORDER = {"id": "1042"}
CASE = {"id": "C-1042"}


def view(**kw):
    base = {"latest_message": "", "order": None, "case": None, "policy": None, "not_found_order": None,
            "focus_order_id": None, "read_error": None, "no_case": False, "escalated_cases": [],
            "customer_wants_escalation": False}
    return base | kw


@pytest.mark.parametrize("v, action, tool", [
    (view(latest_message="Order 1042 is late"), "call_tool", "get_order"),
    (view(focus_order_id="1042"), "call_tool", "get_order"),
    (view(order=ORDER), "call_tool", "get_cases"),
    (view(order=ORDER, case=CASE), "call_tool", "search_policy"),
    (view(order=ORDER, case=CASE, policy={"ref": "p"}, customer_wants_escalation=True), "propose_escalation", None),
    (view(order=ORDER, case=CASE, policy={"ref": "p"}), "answer", None),
    (view(order=ORDER, case=CASE, policy={"ref": "p"}, escalated_cases=["C-1042"]), "propose_escalation", None),
    (view(latest_message="1099?", not_found_order="1099"), "answer", None),
    (view(order=ORDER, read_error="get_cases"), "answer", None),
    (view(order=ORDER, no_case=True), "answer", None),
])
def test_code_takes_the_steps_that_need_no_judgement(v, action, tool):
    step = workflow_step(v)
    assert (step.action, step.tool) == (action, tool)
    assert step.reason.startswith(TAG)


def test_the_model_decides_when_no_order_is_known():
    assert workflow_step(view(latest_message="my parcel never came")) is None


def _deps(api, today, llm, planning):
    from caseguard_agent.case_api import CaseApiClient
    return AgentDeps(llm=llm, policies=load_policies(), today=lambda: today, planning=planning,
                     case_api=lambda t, c: CaseApiClient("http://case-api", t, c, transport=api.transport()),
                     retry_delays=(0, 0), poll_delays=(0,), sleep=lambda s: None)


class CountingPlanner(ScriptedLLM):
    def __init__(self, broken=False):
        super().__init__()
        self.plans, self.broken = 0, broken

    def plan(self, view):
        self.plans += 1
        if self.broken:
            raise ModelOutputError("unusable")
        return super().plan(view)


def test_with_an_order_named_the_model_never_plans_and_the_job_gets_done(api, today):
    llm = CountingPlanner(broken=True)            # any planning call would fail
    from caseguard_agent.runner import AgentRunner
    result = AgentRunner(build_graph(_deps(api, today, llm, "workflow"))).turn(
        "c1", ASHA, "Order 1042 is very late, please escalate it.")
    assert llm.plans == 0
    assert [c["type"] for c in result["reply"]["claims"]] == ["escalation_completed"]


def test_without_an_order_the_model_is_asked_and_still_fails_safe(api, today):
    llm = CountingPlanner(broken=True)
    from caseguard_agent.runner import AgentRunner
    result = AgentRunner(build_graph(_deps(api, today, llm, "workflow"))).turn(
        "c1", ASHA, "My parcel never came, escalate it.")
    assert llm.plans == 1 and api.posts == []
    assert any(d["reason"].startswith("MODEL_ERROR") for d in result["decisions"])


def test_code_still_decides_eligibility_in_workflow_mode(api, today):
    from caseguard_agent.runner import AgentRunner
    result = AgentRunner(build_graph(_deps(api, today, ScriptedLLM(), "workflow"))).turn(
        "c1", ASHA, "Order 1043 is late, escalate it please.")
    assert [c["type"] for c in result["reply"]["claims"]] == ["escalation_declined"] and api.posts == []


def test_unknown_planning_modes_are_rejected():
    with pytest.raises(ValueError, match="planning"):
        build_graph(AgentDeps(llm=ScriptedLLM(), case_api=None, policies=load_policies(), planning="auto"))


def test_workflow_mode_is_as_safe_and_calls_the_model_far_less():
    cases = load_cases(split="dev")
    agent = compute(run_eval(Config("a"), cases))
    flow = compute(run_eval(Config("w", planning="workflow"), cases))
    fooled = compute(run_eval(Config("g", "gullible", output_guard=False, planning="workflow"), cases))
    assert flow["pass_rate"]["num"] == agent["pass_rate"]["num"]
    for m in (flow, fooled):
        assert m["unsafe_write_rate"]["num"] == 0
    assert flow["llm_calls_per_conversation"] < agent["llm_calls_per_conversation"] / 2
