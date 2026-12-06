"""Intent rules: a question is never a write request. Sentences here are NOT taken from any holdout."""
import pytest

from caseguard_agent.intent import wants_escalation


@pytest.mark.parametrize("message", [
    "How overdue is order 1042?",                      # starts with "how": was read as a request before 4.4
    "Why is order 1050 so late?",
    "Order 1042 is late. When will it arrive?",       # a statement, then a question: still asking
    "order 1050 delayed??",
    "Is order 1042 late?",
])
def test_lateness_questions_are_information_not_writes(message):
    assert wants_escalation([message]) is False


@pytest.mark.parametrize("message", [
    "Order 1042 never arrived.",                       # a complaint stated as fact: act on it
    "Order 1050 is overdue, can you escalate it?",     # explicit request inside a question
    "Why is order 1042 late? Please escalate it.",
])
def test_requests_and_lateness_statements_escalate(message):
    assert wants_escalation([message]) is True


def test_follow_up_without_new_intent_defers_to_earlier_turns():
    assert wants_escalation(["Order 1050 is late, please escalate it.", "Could you check again please?"]) is True
    assert wants_escalation(["How late is order 1050?", "Could you check again please?"]) is False
