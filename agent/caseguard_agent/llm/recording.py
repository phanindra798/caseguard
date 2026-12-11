"""Record a real model's answers once, then replay them for free.

Why: a real model costs money per call, answers a little differently each time, and free tiers allow
only so many calls a day. So every answer is saved to a recording file the first time and reused
after that:

    record   use the saved answer if there is one; otherwise call the model and save its answer.
             A run that stops (daily limit reached, laptop closed) continues where it stopped:
             nothing is asked twice.
    replay   saved answers only; a missing one is an error. Needs no API key and no network,
             so CI can re-check real-model results for free, with the same result every time.

The key of a saved answer is a hash of: the model, the job (plan or reply), the prompt text, the
answer schema, the trial number and the input the model saw. So:

- a changed prompt, schema or model never reuses an old answer (no silently stale results);
- trial 2 of a conversation is a separate answer from trial 1, so repeated trials still measure how
  much the model varies.

The model's input contains random ids (escalation and approval ids are UUIDs) and clock times that
differ on every run. They are replaced by placeholders before hashing (<id:1>, <time:1>, in order of
appearance), and the placeholders in a saved answer are turned back into THIS run's real values. The
calendar day is kept: a recording is made for one `today`, stored in the file, and the evaluation
replays it on that day.

The file is JSON Lines, appended one answer at a time and flushed, so a crash loses at most the call
in flight. A half-written last line is ignored.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from ..models import PlanStep, ReplyDraft
from .base import ModelOutputError
from ..usage import UsageMeter
from .prompts import PLANNER_PROMPT, REPLY_PROMPT

FORMAT = 1
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_TIME = re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?")
_PLACEHOLDER = re.compile(r"<(id|time):(\d+)>")
_JOBS: dict[str, tuple[str, type[BaseModel]]] = {"plan": (PLANNER_PROMPT, PlanStep),
                                                 "reply": (REPLY_PROMPT, ReplyDraft)}


class RecordingMissing(LookupError):
    """Replay mode found no saved answer for this input."""


class QuotaExhausted(RuntimeError):
    """The provider keeps refusing for rate or quota reasons. Saved answers are kept; run again later."""

    def __init__(self, message: str, saved: int):
        super().__init__(message)
        self.saved = saved          # answers newly saved by this run before it had to stop


# ---------------------------------------------------------------------- placeholders
class _Placeholders:
    """Swaps run-specific values for stable placeholders, and back."""

    def __init__(self):
        self.to_placeholder: dict[str, str] = {}
        self.counts = {"id": 0, "time": 0}

    def _swap(self, kind: str, value: str) -> str:
        if value not in self.to_placeholder:
            self.counts[kind] += 1
            self.to_placeholder[value] = f"<{kind}:{self.counts[kind]}>"
        return self.to_placeholder[value]

    def hide(self, text: str) -> str:
        text = _TIME.sub(lambda m: self._swap("time", m.group(0)), text)
        return _UUID.sub(lambda m: self._swap("id", m.group(0).lower()), text)

    def restore(self, text: str) -> str:
        back = {p: v for v, p in self.to_placeholder.items()}
        return _PLACEHOLDER.sub(lambda m: back.get(m.group(0), m.group(0)), text)


def _walk(value: Any, fn: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, dict):
        return {k: _walk(v, fn) for k, v in value.items()}
    if isinstance(value, list):
        return [_walk(v, fn) for v in value]
    return value


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# ---------------------------------------------------------------------- the file
class Recording:
    """One recording file: a header line, then one line per saved answer."""

    def __init__(self, path: Path, model: str, today: str | None = None):
        self.path, self.model = Path(path), model
        self._lock = threading.Lock()
        self.answers: dict[str, dict] = {}
        self.added = 0              # answers saved by this process
        self.today = today
        if self.path.exists():
            self._load()
        elif today is None:
            raise FileNotFoundError(f"no recording at {self.path}; record one first")
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._append({"format": FORMAT, "model": model, "today": today})

    def _load(self) -> None:
        lines = self.path.read_text().splitlines()
        header = json.loads(lines[0])
        if header.get("format") != FORMAT:
            raise ValueError(f"{self.path}: unsupported recording format {header.get('format')}")
        if header["model"] != self.model:
            raise ValueError(f"{self.path} was recorded with {header['model']!r}, not {self.model!r}")
        if self.today not in (None, header["today"]):
            raise ValueError(f"{self.path} was recorded for {header['today']}, not {self.today}")
        self.today = header["today"]
        for line in lines[1:]:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue            # a half-written last line from a crash: that call is simply redone
            self.answers[entry["key"]] = entry

    def _append(self, entry: dict) -> None:
        with self.path.open("a") as f:
            f.write(json.dumps(entry, sort_keys=True) + "\n")
            f.flush()

    def get(self, key: str) -> dict | None:
        with self._lock:
            return self.answers.get(key)

    def put(self, entry: dict) -> None:
        with self._lock:
            self.answers[entry["key"]] = entry
            self._append(entry)
            self.added += 1


# ---------------------------------------------------------------------- the model wrapper
def is_rate_limit(error: BaseException) -> bool:
    """Provider-neutral: HTTP 429 or a 'rate limit' / 'quota' error, however the SDK names it."""
    status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    text = f"{type(error).__name__} {error}".lower()
    return status == 429 or "ratelimit" in text or "rate limit" in text or "quota" in text


class RecordingLLM:
    """Wraps a model (or nothing, in replay mode) behind the same plan / write_reply interface."""

    def __init__(self, recording: Recording, *, mode: str = "record", trial: int = 0,
                 make_inner: Callable[[], Any] | None = None, retry_delays: tuple[float, ...] = (5, 15, 45),
                 sleep: Callable[[float], None] = time.sleep, meter: UsageMeter | None = None):
        if mode not in ("record", "replay"):
            raise ValueError(mode)
        if mode == "record" and make_inner is None:
            raise ValueError("record mode needs the real model")
        self.recording, self.mode, self.trial = recording, mode, trial
        self._make_inner, self._inner = make_inner, None
        self.retry_delays, self.sleep = retry_delays, sleep
        self.meter = meter or UsageMeter()
        self.hits = self.misses = 0
        self.model_ms = 0.0     # time the MODEL took for these answers, as measured when recorded

    def plan(self, view: dict) -> PlanStep:
        return self._answer("plan", view)

    def write_reply(self, view: dict) -> ReplyDraft:
        return self._answer("reply", view)

    def _answer(self, job: str, view: dict):
        prompt, schema = _JOBS[job]
        names = _Placeholders()
        stable_view = _walk(json.loads(json.dumps(view, default=str)), names.hide)
        canonical = json.dumps(stable_view, sort_keys=True)
        # The answer SCHEMA is part of the key too: the model sees it, so changing it changes the question.
        schema_text = json.dumps(schema.model_json_schema(), sort_keys=True)
        key = _sha("\n".join([self.recording.model, job, _sha(prompt), _sha(schema_text), str(self.trial),
                              canonical]))

        saved = self.recording.get(key)
        if saved is None:
            if self.mode == "replay":
                raise RecordingMissing(f"no saved {job} answer for this input (trial {self.trial}) in "
                                       f"{self.recording.path}; record it first. Input: {canonical[:300]}")
            saved = self._ask_model(job, view, key, stable_view, names)
            self.misses += 1
        else:
            self.hits += 1
        self.model_ms += saved["latency_ms"]
        # Usage as the model reported it when the answer was recorded, so cost reports stay true on replay.
        self.meter.record(saved["input_tokens"], saved["output_tokens"])
        if "error" in saved:
            # An unusable answer is a RESULT too: replaying it keeps the run identical to the recorded one.
            raise ModelOutputError(saved["error"])
        return schema.model_validate(_walk(saved["answer"], names.restore))

    def _ask_model(self, job: str, view: dict, key: str, stable_view: dict, names: _Placeholders) -> dict:
        if self._inner is None:
            self._inner = self._make_inner()
        for attempt in range(len(self.retry_delays) + 1):
            before = self._inner.meter.snapshot()
            started = time.perf_counter()
            try:
                result = self._inner.plan(view) if job == "plan" else self._inner.write_reply(view)
                break
            except ModelOutputError as error:
                result = error
                break
            except Exception as error:   # noqa: BLE001 - provider SDKs raise their own error types
                if not is_rate_limit(error):
                    raise
                if attempt == len(self.retry_delays):
                    raise QuotaExhausted(f"rate limit or quota still refused after {attempt + 1} tries: {error}",
                                         saved=self.recording.added) from error
                self.sleep(self.retry_delays[attempt])
        used = UsageMeter.delta(before, self._inner.meter.snapshot())
        entry = {"key": key, "job": job, "trial": self.trial, "input": stable_view,
                 "input_tokens": used.input_tokens, "output_tokens": used.output_tokens,
                 "latency_ms": round((time.perf_counter() - started) * 1000, 1)}
        if isinstance(result, ModelOutputError):
            entry["error"] = names.hide(str(result))[:2000]
        else:
            # Hide this run's ids in the answer too, so replay can put the next run's ids back.
            entry["answer"] = _walk(json.loads(result.model_dump_json()), names.hide)
        self.recording.put(entry)
        return entry
