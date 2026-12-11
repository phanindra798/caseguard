"""A real language model, through LangChain's provider-neutral `init_chat_model`.

Set CASEGUARD_MODEL to "<provider>:<model-name>" and install LangChain's integration package for
that provider. No provider is hardcoded in this project.

Both calls use STRUCTURED OUTPUT (the model must return JSON matching our Pydantic schema), so the
graph never has to parse free text.
"""
from __future__ import annotations

import json

from ..models import PlanStep, ReplyDraft
from .base import ModelOutputError
from ..usage import UsageMeter
from .prompts import PLANNER_PROMPT, REPLY_PROMPT


class LiveLLM:
    def __init__(self, model: str, meter: UsageMeter | None = None):
        from langchain.chat_models import init_chat_model

        chat = init_chat_model(model, temperature=0)
        # include_raw=True: keep the raw message too, because it carries the token counts.
        self._planner = chat.with_structured_output(PlanStep, include_raw=True)
        self._writer = chat.with_structured_output(ReplyDraft, include_raw=True)
        self.meter = meter or UsageMeter()

    def _call(self, runnable, system: str, view: dict):
        try:
            out = runnable.invoke([("system", system), ("user", json.dumps(view, default=str))])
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
