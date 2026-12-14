"""Data shapes shared by the graph, the LLM layer and the harness.

The important idea: EVIDENCE is created by our code from real API responses, never by the LLM.
CLAIMS are what the reply asserts. The harness checks every claim against evidence.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

ClaimType = Literal[
    "escalation_completed",     # the follow-up task was created (status COMPLETED)
    "escalation_pending",       # escalation accepted, worker hasn't finished (status REQUESTED)
    "escalation_already_open",  # someone/something escalated this case before
    "escalation_unconfirmed",   # we could not find out whether it went through
    "escalation_not_submitted", # confirmed: nothing was created
    "escalation_declined",      # policy says not eligible
    "approval_requested",       # eligible, sent to a supervisor; waiting for the decision
    "approval_rejected",        # a supervisor said no
    "case_not_open",            # the case is closed
    "no_applicable_policy",     # retrieval found no escalation policy for this customer
    "needs_more_info",          # we asked the customer a question
    "refused",                  # blocked by a guardrail, or not the customer's data
    "order_status",             # plain information answer
]

READ_TOOLS = ("list_orders", "get_order", "get_cases", "search_policy")
# Arguments a read tool cannot run without. A call missing one is blocked (never guessed).
REQUIRED_ARGS = {"get_order": ("order_id",), "get_cases": ("order_id",)}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Evidence(BaseModel):
    """A receipt: what the system actually reported, about what, and when we saw it."""
    kind: str                       # e.g. "escalation_status"
    value: str                      # e.g. "COMPLETED"
    escalation_id: str | None = None
    case_id: str | None = None
    source: str                     # which tool call produced it
    observed_at: datetime = Field(default_factory=utcnow)


class Claim(BaseModel):
    type: ClaimType
    escalation_id: str | None = None
    case_id: str | None = None


class PlanStep(BaseModel):
    """One planner decision. `reason` is logged and tested, so decisions are explainable."""
    action: Literal["call_tool", "ask_customer", "propose_escalation", "answer"]
    # The enum is a HINT in the JSON schema the model sees; it is deliberately not validated here, so
    # a model asking for any other tool still reaches the graph's code check and is blocked there.
    tool: str | None = Field(default=None, description="Required when action is call_tool: the tool's name.",
                             json_schema_extra={"enum": list(READ_TOOLS) + [None]})
    args: dict[str, Any] = Field(default_factory=dict,
                                 description="The tool's arguments only, e.g. {\"order_id\": \"1042\"}.")
    question: str | None = None     # for ask_customer
    reason: str


class ReplyDraft(BaseModel):
    """What the LLM writes. Claims are what it SAYS; the harness checks them against evidence."""
    text: str
    claims: list[Claim]
    policy_cited: str | None = None


class ToolCall(BaseModel):
    """Trace of one call to the Case API (written by our client, not the LLM)."""
    tool: str
    method: str
    path: str
    status: int | None              # HTTP status, or None for timeout / connection error
    outcome: str                    # "ok" | error code | "timeout" | "unavailable"
    operation_id: str | None = None
    at: datetime = Field(default_factory=utcnow)


def dump(model: BaseModel) -> dict:
    """State stores plain JSON-friendly dicts so checkpoints serialize cleanly."""
    return model.model_dump(mode="json")
