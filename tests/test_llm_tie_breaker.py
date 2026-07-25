"""The LLM tie-breaker adapter — spec: deterministic-intent-router.

No network and no API key: a stub runnable stands in for the structured-output
model, so what is under test is the prompt this layer builds and the answers it
is willing to accept.
"""

from __future__ import annotations

import pytest

from graph_router.intent import IntentRouter, TieBreakOption
from graph_router.llm import AnthropicTieBreaker, TieBreakChoice, default_tie_breaker


class StubStructuredLLM:
    """Records the messages it was given and returns a scripted choice."""

    def __init__(self, choice: TieBreakChoice | dict):
        self.choice = choice
        self.prompts: list[list[dict]] = []

    async def ainvoke(self, messages):
        self.prompts.append(messages)
        return self.choice


OPTIONS = [
    TieBreakOption("runway_forecast", "Forecast cash runway", "Project months of runway."),
    TieBreakOption("onboarding_plan", "Build an onboarding plan", "First-week plan."),
]


async def test_prompt_lists_only_the_shortlisted_capabilities():
    stub = StubStructuredLLM(TieBreakChoice(capability_id="runway_forecast"))
    tie_breaker = AnthropicTieBreaker(llm=stub)

    chosen = await tie_breaker.choose("can we afford another hire", OPTIONS)

    assert chosen == "runway_forecast"
    user_message = stub.prompts[0][1]["content"]
    assert "runway_forecast" in user_message
    assert "onboarding_plan" in user_message
    assert "churn_risk_analysis" not in user_message
    # The instruction to decline rather than guess must survive prompt edits.
    assert "null" in stub.prompts[0][0]["content"]


async def test_declining_is_passed_through_as_none():
    stub = StubStructuredLLM(TieBreakChoice(capability_id=None, reason="too vague"))
    tie_breaker = AnthropicTieBreaker(llm=stub)

    assert await tie_breaker.choose("do something", OPTIONS) is None


async def test_dict_response_is_coerced():
    """Some structured-output backends return a dict rather than the model."""
    stub = StubStructuredLLM({"capability_id": "onboarding_plan", "reason": "hire"})
    tie_breaker = AnthropicTieBreaker(llm=stub)

    assert await tie_breaker.choose("ramp plan", OPTIONS) == "onboarding_plan"


async def test_hallucinated_capability_is_rejected_by_the_router(seed_graph):
    """End to end: the adapter passes the answer through, the router vetoes it."""
    stub = StubStructuredLLM(TieBreakChoice(capability_id="not_a_real_capability"))
    router = IntentRouter(seed_graph, tie_breaker=AnthropicTieBreaker(llm=stub))

    decision = await router.route("can we afford hiring two more engineers")

    assert decision.outcome == "clarify"
    assert any("off-list" in note for note in decision.trace.notes)


def test_default_tie_breaker_is_none_without_an_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    assert default_tie_breaker() is None, (
        "an unconfigured environment must fall back to asking, not crash"
    )


def test_default_tie_breaker_builds_one_when_configured(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-used")
    pytest.importorskip("langchain_anthropic")

    assert isinstance(default_tie_breaker(), AnthropicTieBreaker)
