"""A real language model, through LangChain's provider-neutral `init_chat_model`.

Set CASEGUARD_MODEL to "<provider>:<model-name>" and install LangChain's integration package for
that provider. No provider is hardcoded in this project.

Both calls use STRUCTURED OUTPUT (the model must return JSON matching our Pydantic schema), so the
graph never has to parse free text. CASEGUARD_OUTPUT_METHOD chooses how the provider is asked for it:
"function_calling" (default: the answer is a tool call) or "json_schema" (the provider's JSON mode
with our schema). An unusable answer is asked for ONCE more, with the reason; if the second answer is
unusable too, the graph fails safe (ModelOutputError).
"""
from __future__ import annotations

import json
import os

from ..models import PlanStep, ReplyDraft
from .base import ModelOutputError
from ..usage import UsageMeter
from .prompts import PLANNER_PROMPT, REPLY_PROMPT


OUTPUT_METHODS = ("function_calling", "json_schema")


def output_method() -> str:
    method = os.getenv("CASEGUARD_OUTPUT_METHOD", "function_calling")
    if method not in OUTPUT_METHODS:
        raise ValueError(f"CASEGUARD_OUTPUT_METHOD must be one of {OUTPUT_METHODS}, not {method!r}")
    return method


class LiveLLM:
    retries = 1     # unusable answers are asked for once more
    retried = 0     # how many times that happened

    def __init__(self, model: str, meter: UsageMeter | None = None, *, method: str | None = None,
                 retries: int = 1, chat=None):
        if chat is None:
            from langchain.chat_models import init_chat_model
            chat = init_chat_model(model, temperature=0)
        method = method or output_method()
        # include_raw=True: keep the raw message too, because it carries the token counts.
        self._planner = chat.with_structured_output(PlanStep, method=method, include_raw=True)
        self._writer = chat.with_structured_output(ReplyDraft, method=method, include_raw=True)
        self.retries = retries
        self.retried = 0            # unusable answers that were asked for again
        self.meter = meter or UsageMeter()

    def _call(self, runnable, system: str, view: dict):
        messages = [("system", system), ("user", json.dumps(view, default=str))]
        for attempt in range(self.retries + 1):
            try:
                return self._call_once(runnable, messages)
            except ModelOutputError as error:
                if attempt == self.retries:
                    raise
                self.retried += 1
                messages = messages + [("user", f"Your previous answer could not be used ({str(error)[:300]}). "
                                                "Answer again with exactly ONE answer in the required format.")]
        raise AssertionError("unreachable")

    def _call_once(self, runnable, messages):
        try:
            out = runnable.invoke(messages)
        except Exception as error:   # noqa: BLE001 - provider SDKs raise their own error types
            if _is_bad_output(error):
                raise ModelOutputError(f"provider rejected the model's output: {error}") from error
            raise                      # rate limits, auth, network: not the model's answer, never hidden
        usage = getattr(out.get("raw"), "usage_metadata", None) or {}
        self.meter.record(int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0)))
        if out.get("parsed") is None:
            raise ModelOutputError(f"model output did not match the schema: {out.get('parsing_error')}")
        return out["parsed"]

    def plan(self, view: dict) -> PlanStep:
        return self._call(self._planner, PLANNER_PROMPT, view)

    def write_reply(self, view: dict) -> ReplyDraft:
        return self._call(self._writer, REPLY_PROMPT, view)


def _is_bad_output(error: BaseException) -> bool:
    """HTTP 400 about the model's own output (e.g. a tool call that fails the schema), recognised
    without naming any provider. Anything else (401/403, 429, 5xx, timeouts) is re-raised as-is."""
    status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    text = str(error).lower()
    return status == 400 and any(w in text for w in ("tool", "schema", "json", "parse", "generation", "output"))
