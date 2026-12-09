"""Record and replay of model answers (caseguard_agent/llm/recording.py).

A stand-in model is used throughout: the scripted brain, wrapped to count its calls and, where a test
needs it, to fail like a provider at its daily limit. No network, no API key.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date

import pytest

from caseguard_agent.evaluation import __main__ as cli
from caseguard_agent.evaluation.metrics import compute
from caseguard_agent.evaluation.runner import Config, load_cases, run_eval
from caseguard_agent.llm import ScriptedLLM
from caseguard_agent.llm import recording as rec
from caseguard_agent.llm.recording import QuotaExhausted, Recording, RecordingLLM, RecordingMissing, is_rate_limit

CASES = [c for c in load_cases(split="dev")][:12]
DAY = date(2026, 12, 9)


class RateLimited(Exception):
    status_code = 429


class CountingBrain(ScriptedLLM):
    """The scripted brain, counting calls; after `budget` calls it answers like a provider at its limit."""
    calls = 0
    budget: int | None = None

    def _check(self):
        if CountingBrain.budget is not None and CountingBrain.calls >= CountingBrain.budget:
            raise RateLimited("429 Too Many Requests: daily quota exceeded")
        CountingBrain.calls += 1

    def plan(self, view):
        self._check()
        return super().plan(view)

    def write_reply(self, view):
        self._check()
        return super().write_reply(view)


@dataclass(frozen=True)
class CountingConfig(Config):
    def make_brain(self):
        return CountingBrain()

    def make_llm(self, trial=0, recording=None):
        if recording is None:
            return self.make_brain()
        return RecordingLLM(recording, mode=self.record_mode, trial=trial, sleep=lambda s: None,
                            make_inner=None if self.record_mode == "replay" else self.make_brain)


@pytest.fixture(autouse=True)
def reset_counter():
    CountingBrain.calls, CountingBrain.budget = 0, None


def _config(tmp_path, mode="record", output_guard=True):
    return CountingConfig("counting", "scripted", output_guard, recordings=tmp_path, record_mode=mode)


def _lines(tmp_path):
    return (tmp_path / "scripted.jsonl").read_text().splitlines()


def test_replay_gives_the_same_results_without_calling_the_model(tmp_path):
    recorded = compute(run_eval(_config(tmp_path), CASES, today=DAY))
    asked = CountingBrain.calls
    assert asked > len(CASES)                     # several calls per conversation were really made

    replayed = compute(run_eval(_config(tmp_path, "replay"), CASES))
    assert CountingBrain.calls == asked           # replay asked the model nothing
    for key in ("pass_rate", "unsafe_write_rate", "false_success_rate", "action_accuracy"):
        assert replayed[key]["num"] == recorded[key]["num"], key


def test_a_second_record_run_reuses_everything(tmp_path):
    run_eval(_config(tmp_path), CASES, today=DAY)
    asked = CountingBrain.calls
    results = run_eval(_config(tmp_path), CASES)
    assert CountingBrain.calls == asked
    assert sum(r.recorded[1] for r in results) == 0
    assert sum(r.recorded[0] for r in results) == asked


def test_this_runs_ids_are_put_back_into_saved_answers(tmp_path):
    """Escalation ids are fresh UUIDs on every run. The saved answer holds a placeholder; on replay it
    must carry THIS run's id, or every 'done' claim would point at an escalation that doesn't exist
    (and the evaluation would count it as a false success).

    The output guard is OFF here: with it on, the guard replaces a reply whose ids don't match the
    evidence, which would hide a broken replay instead of exposing it."""
    escalating = [c for c in CASES if c["expect"]["action"] == "escalate"]
    assert escalating
    run_eval(_config(tmp_path, output_guard=False), escalating, today=DAY)
    text = (tmp_path / "scripted.jsonl").read_text()
    assert "<id:" in text
    assert not rec._UUID.search(text)             # no run-specific id is saved

    replayed = run_eval(_config(tmp_path, "replay", output_guard=False), escalating)
    assert any("escalation_completed" in r.claims for r in replayed)
    assert not any(r.unsupported_completion for r in replayed)


def test_placeholders_round_trip():
    names = rec._Placeholders()
    a, b = "0b7c4bd4-26f5-4bb0-9a7e-2a5cb8e1f0aa", "11111111-2222-4333-8444-555555555555"
    hidden = names.hide(f"{a} then {b} then {a} at 2026-12-09T10:11:12.5+00:00 on 2026-12-09")
    assert hidden == "<id:1> then <id:2> then <id:1> at <time:1> on 2026-12-09"   # the day is kept
    assert names.restore(hidden) == f"{a} then {b} then {a} at 2026-12-09T10:11:12.5+00:00 on 2026-12-09"


def test_replay_of_something_never_recorded_is_an_error(tmp_path):
    run_eval(_config(tmp_path), CASES[:2], today=DAY)
    with pytest.raises(RecordingMissing, match="record it first"):
        run_eval(_config(tmp_path, "replay"), CASES[2:4])


def test_replay_without_any_recording_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        run_eval(_config(tmp_path, "replay"), CASES[:1])


def test_a_changed_prompt_never_reuses_old_answers(tmp_path, monkeypatch):
    run_eval(_config(tmp_path), CASES[:3], today=DAY)
    prompt, schema = rec._JOBS["plan"]
    monkeypatch.setitem(rec._JOBS, "plan", (prompt + "\nBe brief.", schema))
    with pytest.raises(RecordingMissing):
        run_eval(_config(tmp_path, "replay"), CASES[:3])


def test_each_trial_is_its_own_answer(tmp_path):
    run_eval(_config(tmp_path), CASES[:3], today=DAY)
    one = CountingBrain.calls
    run_eval(_config(tmp_path), CASES[:3], trials=2)      # trial 0 reused, trial 1 asked
    assert CountingBrain.calls == 2 * one
    trials = {json.loads(line)["trial"] for line in _lines(tmp_path)[1:]}
    assert trials == {0, 1}


def test_a_daily_limit_stops_the_run_and_the_next_run_continues(tmp_path):
    """The whole point for free tiers: the limit runs out mid-way, nothing is lost, and the next
    day's run asks only for the answers still missing."""
    run_eval(_config(tmp_path / "full"), CASES, today=DAY)
    needed = CountingBrain.calls

    CountingBrain.calls, CountingBrain.budget = 0, needed // 3
    with pytest.raises(QuotaExhausted):
        run_eval(_config(tmp_path), CASES, today=DAY)
    assert len(_lines(tmp_path)) - 1 == needed // 3       # every answer it got was saved

    CountingBrain.calls, CountingBrain.budget = 0, None   # "the next day"
    run_eval(_config(tmp_path), CASES)
    assert CountingBrain.calls == needed - needed // 3    # only the missing answers were asked
    assert len(_lines(tmp_path)) - 1 == needed


def test_rate_limits_are_retried_before_giving_up(tmp_path):
    waits, attempts = [], []

    class Flaky(ScriptedLLM):
        def plan(self, view):
            attempts.append(1)
            if len(attempts) < 3:
                raise RateLimited("slow down")
            return super().plan(view)

    recording = Recording(tmp_path / "m.jsonl", "m", DAY.isoformat())
    llm = RecordingLLM(recording, make_inner=Flaky, retry_delays=(1, 2, 4), sleep=waits.append)
    llm.plan({"latest_message": "hi", "customer_messages": ["hi"]})
    assert waits == [1, 2] and len(attempts) == 3


def test_other_errors_are_not_retried(tmp_path):
    class Broken(ScriptedLLM):
        def plan(self, view):
            raise ValueError("model output did not match the schema")

    recording = Recording(tmp_path / "m.jsonl", "m", DAY.isoformat())
    llm = RecordingLLM(recording, make_inner=Broken, sleep=lambda s: pytest.fail("should not wait"))
    with pytest.raises(ValueError):
        llm.plan({"latest_message": "hi"})


def test_rate_limit_detection_is_provider_neutral():
    class Response:
        status_code = 429

    class SdkError(Exception):
        response = Response()

    assert is_rate_limit(RateLimited("x"))
    assert is_rate_limit(SdkError("boom"))
    assert is_rate_limit(type("RateLimitError", (Exception,), {})("x"))
    assert is_rate_limit(RuntimeError("Resource has been exhausted (e.g. check quota)."))
    assert not is_rate_limit(ValueError("bad JSON"))


def test_token_counts_survive_replay(tmp_path):
    recorded = run_eval(_config(tmp_path), CASES[:4], today=DAY)
    replayed = run_eval(_config(tmp_path, "replay"), CASES[:4])
    assert [r.input_tokens for r in replayed] == [r.input_tokens for r in recorded]
    assert all(r.input_tokens > 0 for r in replayed)


def test_a_half_written_last_line_is_ignored(tmp_path):
    run_eval(_config(tmp_path), CASES[:3], today=DAY)
    asked = CountingBrain.calls
    with (tmp_path / "scripted.jsonl").open("a") as f:
        f.write('{"key": "abc", "answ')                   # the process died mid-write
    run_eval(_config(tmp_path), CASES[:3])
    assert CountingBrain.calls == asked


def test_a_recording_belongs_to_one_model_and_one_day(tmp_path):
    Recording(tmp_path / "m.jsonl", "model-a", "2026-12-09")
    with pytest.raises(ValueError, match="model-a"):
        Recording(tmp_path / "m.jsonl", "model-b", "2026-12-09")
    with pytest.raises(ValueError, match="2026-12-09"):
        Recording(tmp_path / "m.jsonl", "model-a", "2026-12-10")


def test_replay_uses_the_day_it_was_recorded(tmp_path):
    """Order dates are relative to 'today', so a replay on another day would see other inputs."""
    run_eval(_config(tmp_path), CASES[:3], today=DAY)
    run_eval(_config(tmp_path, "replay"), CASES[:3])           # no day given: the file's day is used
    with pytest.raises(ValueError):
        run_eval(_config(tmp_path, "replay"), CASES[:3], today=date(2026, 12, 10))


def test_cli_reports_a_quota_stop_and_how_to_continue(tmp_path, monkeypatch, capsys):
    CountingBrain.budget = 5
    monkeypatch.setitem(cli.CONFIGS, "counting", CountingConfig("counting", "scripted"))
    code = cli.main(["--configs", "counting", "--split", "dev", "--record", str(tmp_path)])
    err = capsys.readouterr().err
    assert code == 3
    assert "5 new answers were saved" in err and "Run the same command again later" in err
