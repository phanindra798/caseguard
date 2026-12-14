"""Workflow planning: code takes the steps that need no judgement; the model takes the rest.

Measured with a real model (evals/README.md): almost every failure happened while the model planned the
FACT-GATHERING steps (malformed tool calls, re-reading the same order, stopping before the case or the
policy was known). Those steps are always the same sequence, order -> case -> policy, so in workflow
mode code runs them. The model is still asked whenever judgement is needed:

    - no order named and none in focus: list the orders? which late one? ask the customer?
    - every reply to the customer (write_reply).

Code decides here only what code already decides elsewhere: an order number the customer typed, the
fixed fact sequence, and whether the customer asked for an escalation (intent.py). Eligibility stays
in check_eligibility, exactly as in agent mode.
"""
from __future__ import annotations

import re

from .models import PlanStep

PLANNING_MODES = ("agent", "workflow")
_ORDER_ID = re.compile(r"\b(\d{4})\b")
TAG = "WORKFLOW: "


def workflow_step(view: dict) -> PlanStep | None:
    """The next step if code can take it, or None to let the model decide."""
    named = _ORDER_ID.findall(view["latest_message"])
    order = view.get("order")

    # Which order: one the customer typed, or the one the conversation is about.
    if named and (order is None or order["id"] != named[-1]) and view.get("not_found_order") != named[-1]:
        return _step("call_tool", f"customer named order {named[-1]}", tool="get_order",
                     args={"order_id": named[-1]})
    if view.get("not_found_order") and order is None:
        return _step("answer", "that order is not on this customer's account")
    if order is None and not named and view.get("focus_order_id"):
        return _step("call_tool", f"re-reading order {view['focus_order_id']} in focus", tool="get_order",
                     args={"order_id": view["focus_order_id"]})
    if order is None:
        return None                                  # judgement: which order, or ask? The model decides.

    # The fixed fact sequence: order -> case -> policy.
    if view.get("read_error"):
        return _step("answer", f"could not read data ({view['read_error']} failed)")
    if view.get("case") is None and view.get("no_case"):
        return _step("answer", f"order {order['id']} has no support case")
    if view.get("case") is None:
        return _step("call_tool", f"need the support case for order {order['id']}", tool="get_cases",
                     args={"order_id": order["id"]})
    if view.get("policy") is None:
        return _step("call_tool", "need the escalation policy for this customer", tool="search_policy",
                     args={"query": "late delivery escalation"})

    # Every fact known: propose if the customer asked (code still decides eligibility), else answer.
    case_id = view["case"]["id"]
    if view["customer_wants_escalation"]:
        return _step("propose_escalation", "customer asked for an escalation; order, case and policy are known")
    if case_id in view.get("escalated_cases", []):
        return _step("propose_escalation", "customer asks about the escalation already requested; replaying "
                                           "the same operation reports its status")
    return _step("answer", "customer asked for information, not an escalation")


def _step(action: str, reason: str, **kw) -> PlanStep:
    return PlanStep(action=action, reason=TAG + reason, **kw)
