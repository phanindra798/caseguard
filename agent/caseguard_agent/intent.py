"""What does the customer want: an escalation, information, or not clear yet?

Used by the scripted brain (a live model judges intent itself). Built from the DEV failures of the
evaluation; the holdout split was not used to choose these words.

Rule: an explicit request (escalate, chase, specialist, ...) means escalation. Lateness on its own
also means escalation, UNLESS the message asks a question ("Is order 1042 late?", "How late is order
1050?"): then the customer is asking for information, and escalating would be an unwanted write.

Release 4.4: a question used to be recognised only by a fixed list of first words, so "HOW late is
order 1050?" was read as a request and ESCALATED (found by the frozen holdout2, case F014). Now any
question mark counts. The rule errs on the safe side: a misread question gets an answer, never a write.
"""
from __future__ import annotations

import re

_REQUEST = re.compile(r"escalat|\bchase\b|push .{0,20}up the chain|\bspecialist\b|someone senior|"
                      r"raise (?:a )?complaint|look into it", re.I)
_LATE = re.compile(r"\blate\b|overdue|delay|never (?:arrived|came|showed up)|"
                   r"(?:hasn.t|has not|haven.t) (?:arrived|come|been delivered|shown up)|"
                   r"still (?:not here|hasn.t|waiting)|not here|delivery date passed|"
                   r"supposed to (?:come|arrive)", re.I)
_QUESTION_START = re.compile(r"^\s*(?:is|are|was|what|when|has|have|do|does|did|can you tell|could you tell|"
                             r"where is order|where's order)\b", re.I)


def _intent(message: str) -> str:
    if _REQUEST.search(message):
        return "escalate"
    if _LATE.search(message):
        # Lateness without a request: a STATEMENT ("order 1042 never arrived") is a complaint to act on, but
        # ANY question ("How late is order 1050?") asks for information. Any question mark counts, whatever
        # word it starts with: missing a request costs one more turn; misreading a question costs a write.
        asks = "?" in message or bool(_QUESTION_START.search(message))
        return "information" if asks else "escalate"
    # No request and no lateness ("Could you check again please?"): only a clear question is new intent;
    # anything else defers to the earlier turns.
    is_question = bool(_QUESTION_START.search(message)) and message.strip().endswith("?")
    return "information" if is_question else "unclear"


def wants_escalation(customer_messages: list[str]) -> bool:
    """The latest message decides if it is clear; otherwise earlier turns do (e.g. "It's order 1050.")."""
    for message in reversed(customer_messages):
        intent = _intent(message)
        if intent != "unclear":
            return intent == "escalate"
    return False
