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
