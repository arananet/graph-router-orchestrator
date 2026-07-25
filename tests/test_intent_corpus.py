"""Corpus-level routing quality — spec: deterministic-intent-router.

The unit tests prove each layer behaves; this file proves the layers together
route a realistic workload. The assertion that matters most is `false routes ==
0`: sending the wrong request to the wrong agent is the failure mode this whole
design exists to prevent, and it is strictly worse than declining.
"""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from graph_router.intent import IntentRouter, TieBreakOption

from .corpus import AMBIGUOUS, PARAPHRASE, REFUSAL, VERBATIM


class FirstOptionTieBreaker:
    """Stands in for the LLM by always taking the first shortlisted option."""

    async def choose(self, request: str, options: Sequence[TieBreakOption]):
        return options[0].capability_id if options else None


@pytest.fixture
def router(seed_graph) -> IntentRouter:
    return IntentRouter(seed_graph)


@pytest.mark.parametrize(("request_text", "expected"), VERBATIM)
async def test_verbatim_requests_resolve_exactly(router, request_text, expected):
    decision = await router.route(request_text)

    assert decision.outcome == "resolved"
    assert decision.capability_id == expected
    assert decision.strategy == "exact"


@pytest.mark.parametrize(("request_text", "expected"), PARAPHRASE)
async def test_paraphrases_resolve_deterministically(router, request_text, expected):
    """No verbatim trigger present — this is the scoring layer on its own."""
    decision = await router.route(request_text)

    assert decision.outcome == "resolved"
    assert decision.capability_id == expected
    assert decision.strategy == "lexical", (
        "this row must exercise scoring, not substring matching"
    )


@pytest.mark.parametrize("request_text", REFUSAL)
async def test_out_of_scope_requests_are_declined(router, request_text):
    decision = await router.route(request_text)

    assert decision.outcome == "clarify"
    assert decision.capability_id is None


@pytest.mark.parametrize(("request_text", "shortlist"), AMBIGUOUS)
async def test_ambiguous_requests_shortlist_without_llm(router, request_text, shortlist):
    decision = await router.route(request_text)

    assert decision.outcome == "clarify"
    assert set(decision.trace.shortlist) == set(shortlist)


@pytest.mark.parametrize(("request_text", "shortlist"), AMBIGUOUS)
async def test_ambiguous_requests_resolve_with_tie_breaker(
    seed_graph, request_text, shortlist
):
    router = IntentRouter(seed_graph, tie_breaker=FirstOptionTieBreaker())

    decision = await router.route(request_text)

    assert decision.outcome == "resolved"
    assert decision.capability_id in shortlist
    assert decision.strategy == "llm_fallback"


async def test_corpus_has_no_false_routes(router):
    """The headline metric. A false route is a request that resolved to the
    wrong capability — worse than any number of clarifications."""
    false_routes = []
    for request_text, expected in VERBATIM + PARAPHRASE:
        decision = await router.route(request_text)
        if decision.outcome == "resolved" and decision.capability_id != expected:
            false_routes.append((request_text, expected, decision.capability_id))
    for request_text in REFUSAL:
        decision = await router.route(request_text)
        if decision.outcome == "resolved":
            false_routes.append((request_text, "clarify", decision.capability_id))

    assert false_routes == []


async def test_corpus_resolve_rate(router):
    labelled = VERBATIM + PARAPHRASE
    resolved = 0
    for text, expected in labelled:
        decision = await router.route(text)
        if decision.capability_id == expected:
            resolved += 1

    assert resolved == len(labelled)


def test_every_capability_is_covered_by_the_corpus(seed_graph):
    """A capability with no corpus row is an untested route."""
    covered = {expected for _, expected in VERBATIM + PARAPHRASE}

    assert covered == set(seed_graph.capabilities)


def test_corpus_is_large_enough():
    assert len(VERBATIM + PARAPHRASE) >= 30
    assert len(REFUSAL) >= 3
