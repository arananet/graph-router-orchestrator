"""Intent routing behaviour — spec: deterministic-intent-router."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from graph_router.intent import IntentRouter, TieBreakOption
from graph_router.models import Capability, Domain, RegistryDocument, SkillProvider
from graph_router.registry import load_registry


class RecordingTieBreaker:
    """A fake tie-breaker that records what it was offered."""

    def __init__(self, answer: str | None = None, raises: Exception | None = None):
        self.answer = answer
        self.raises = raises
        self.offered: list[tuple[str, ...]] = []
        self.calls = 0

    async def choose(self, request: str, options: Sequence[TieBreakOption]):
        self.calls += 1
        self.offered.append(tuple(o.capability_id for o in options))
        if self.raises is not None:
            raise self.raises
        return self.answer


class ExplodingTieBreaker:
    """Fails the test if it is consulted at all."""

    async def choose(self, request: str, options: Sequence[TieBreakOption]):
        raise AssertionError("the tie-breaker must not be consulted for this request")


async def test_exact_trigger_phrase_resolves_without_llm(seed_graph):
    router = IntentRouter(seed_graph, tie_breaker=ExplodingTieBreaker())

    decision = await router.route("please run a security sweep of the codebase today")

    assert decision.outcome == "resolved"
    assert decision.capability_id == "security_sweep"
    assert decision.strategy == "exact"
    assert decision.confidence == 1.0


async def test_routing_is_deterministic(seed_graph):
    router = IntentRouter(seed_graph)
    request = "anything risky in the third party package tree"

    decisions = [await router.route(request) for _ in range(20)]

    first = decisions[0]
    assert first.outcome == "resolved"
    for decision in decisions[1:]:
        assert decision.capability_id == first.capability_id
        assert decision.confidence == first.confidence
        assert decision.strategy == first.strategy
        assert decision.trace.candidates == first.trace.candidates


async def test_trace_records_all_candidates(seed_graph):
    router = IntentRouter(seed_graph)

    decision = await router.route("what is the cash runway and burn for the quarter")

    assert decision.trace.candidates, "a scored request must expose its candidates"
    for candidate in decision.trace.candidates:
        assert candidate.score > 0.0
        assert candidate.signals, f"{candidate.capability_id} scored with no signals"
    scores = [c.score for c in decision.trace.candidates]
    assert scores == sorted(scores, reverse=True), "candidates must be ranked"


async def test_low_confidence_yields_clarify(seed_graph):
    router = IntentRouter(seed_graph)  # no tie-breaker configured

    decision = await router.route("can we afford hiring two more engineers")

    assert decision.outcome == "clarify"
    assert decision.capability_id is None
    assert decision.options, "a clarification should offer the candidates it found"


async def test_ambiguous_pair_invokes_llm_with_shortlist_only(seed_graph):
    tie_breaker = RecordingTieBreaker(answer="runway_forecast")
    router = IntentRouter(seed_graph, tie_breaker=tie_breaker)

    decision = await router.route("can we afford hiring two more engineers")

    assert tie_breaker.calls == 1
    offered = set(tie_breaker.offered[0])
    assert offered == {"runway_forecast", "onboarding_plan"}
    # Crucially, the other 15 capabilities were never on the table.
    assert offered < set(seed_graph.capabilities)
    assert decision.outcome == "resolved"
    assert decision.capability_id == "runway_forecast"
    assert decision.strategy == "llm_fallback"


async def test_llm_offlist_answer_rejected(seed_graph):
    tie_breaker = RecordingTieBreaker(answer="market_scan")  # not in the shortlist
    router = IntentRouter(seed_graph, tie_breaker=tie_breaker)

    decision = await router.route("can we afford hiring two more engineers")

    assert decision.outcome == "clarify"
    assert decision.capability_id is None
    assert any("off-list" in note for note in decision.trace.notes)


async def test_llm_declining_yields_clarify(seed_graph):
    router = IntentRouter(seed_graph, tie_breaker=RecordingTieBreaker(answer=None))

    decision = await router.route("can we afford hiring two more engineers")

    assert decision.outcome == "clarify"
    assert any("declined" in note for note in decision.trace.notes)


async def test_llm_exception_falls_back_to_clarify(seed_graph):
    tie_breaker = RecordingTieBreaker(raises=RuntimeError("model unavailable"))
    router = IntentRouter(seed_graph, tie_breaker=tie_breaker)

    decision = await router.route("can we afford hiring two more engineers")

    assert decision.outcome == "clarify"
    assert any("model unavailable" in note for note in decision.trace.notes)


async def test_unknown_request_never_defaults(seed_graph):
    router = IntentRouter(seed_graph, tie_breaker=ExplodingTieBreaker())

    decision = await router.route("qwertyuiop asdfghjkl zxcvbnm")

    assert decision.outcome == "clarify"
    assert decision.capability_id is None
    assert decision.trace.candidates == ()


async def test_domain_boost_is_bounded():
    """A domain mention must sharpen an existing signal, never create one.

    Uses a synthetic graph whose domain vocabulary is disjoint from every
    capability phrase, which is the only way to isolate the boost.
    """
    graph = load_registry(
        RegistryDocument(
            domains=(Domain(id="finance", title="Finance", terms=("stripe", "ledger")),),
            providers=(SkillProvider(id="s1", name="s1", handler="h"),),
            capabilities=(
                Capability(
                    id="alpha", domain="finance", title="Alpha", description="",
                    shape="chain", providers=("s1",), triggers=("reticulate splines",),
                ),
                Capability(
                    id="beta", domain="finance", title="Beta", description="",
                    shape="chain", providers=("s1",), triggers=("polish widgets",),
                ),
            ),
        )
    )
    router = IntentRouter(graph, confidence_floor=0.42)

    decision = await router.route("stripe ledger stripe ledger")

    assert decision.outcome == "clarify"
    assert decision.trace.candidates == (), (
        "domain terms alone must not produce a candidate"
    )


async def test_multiple_exact_matches_do_not_pick_one(seed_graph):
    """A sentence carrying two distinct intents is shortlisted, not guessed at."""
    router = IntentRouter(seed_graph)

    decision = await router.route(
        "triage this ticket from northwind, the api is down"
    )

    assert decision.outcome == "clarify"
    assert set(decision.trace.shortlist) == {"ticket_triage", "incident_triage"}


async def test_longer_trigger_phrase_wins_over_shorter(seed_graph):
    router = IntentRouter(seed_graph)

    decision = await router.route("give me a pipeline review please")

    assert decision.capability_id == "pipeline_review"


@pytest.mark.parametrize("request_text", ["", "   ", "!!! ???"])
async def test_empty_input_is_a_clarification_not_a_crash(seed_graph, request_text):
    router = IntentRouter(seed_graph)

    decision = await router.route(request_text)

    assert decision.outcome == "clarify"
