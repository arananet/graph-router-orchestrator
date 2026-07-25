"""Intent detection: which capability does this request belong to?

The design constraint is that routing must be *auditable and repeatable*, not
merely accurate. So the decision is made by deterministic layers over the
capability graph:

  1. exact    — a registered trigger phrase appears verbatim in the request
  2. lexical  — IDF-weighted token/bigram overlap against the graph's lexicon
  3. context  — a bounded multiplicative boost for the mentioned business domain

A capability is dispatched only when the top candidate clears an absolute score
floor *and* beats the runner-up by a margin. When those layers cannot separate
the field, an LLM tie-breaker is consulted — but only ever to pick from the
shortlist the graph already produced. It cannot invent a capability, and if it
is missing, errors, or answers off-list, the router asks the user to clarify.

Guessing is the one thing the router will not do.
"""

from __future__ import annotations

import math
from itertools import pairwise
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from .models import Candidate, RouteDecision, RouteTrace
from .registry import CapabilityGraph, normalize, tokenize

#: Words carrying no routing signal. Kept deliberately small — an over-eager
#: stoplist silently deletes evidence.
STOPWORDS = frozenset(
    ["a", "an", "and", "are", "as", "at", "be", "by", "can", "could", "do", "does", "for", "from", "get", "give", "had", "has", "have", "how", "i", "if", "in", "into", "is", "it", "its", "me", "my", "need", "of", "on", "or", "our", "please", "should", "show", "so", "tell", "that", "the", "their", "them", "then", "there", "these", "this", "to", "us", "was", "we", "were", "what", "when", "which", "who", "why", "will", "with", "would", "you", "your"]
)

#: Weight applied to tokens by where they came from. Trigger phrases are the
#: author's explicit routing intent; titles are weaker, incidental evidence.
_PHRASE_WEIGHT = 1.0
_TITLE_WEIGHT = 0.5
#: Credit for matching a two-word sequence, on top of the two unigram matches.
_BIGRAM_BONUS = 0.9
#: Denominator weight for query tokens absent from the whole graph. Low, so
#: unfamiliar nouns dilute confidence gently rather than destroying it.
_UNKNOWN_IDF = 1.0


def stem(token: str) -> str:
    """Collapse trivial English plurals so 'invoices' matches 'invoice'.

    Deliberately not a real stemmer. Aggressive stemming merges words that mean
    different things, and a misroute is far more expensive here than a missed
    match — an unmatched request just becomes a clarification.
    """
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 4 and token.endswith(("ses", "xes", "ches", "shes")):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


@dataclass(frozen=True)
class TieBreakOption:
    """One shortlisted capability, as offered to the LLM tie-breaker."""

    capability_id: str
    title: str
    description: str


class TieBreaker(Protocol):
    """Resolves an ambiguity the graph could not.

    Implementations must return a `capability_id` drawn from `options`, or
    `None` to decline. The router validates the answer against the shortlist
    regardless, so a non-conforming implementation cannot cause a misroute.
    """

    async def choose(
        self, request: str, options: Sequence[TieBreakOption]
    ) -> str | None: ...


class IntentRouter:
    """Routes a natural-language request to exactly one capability, or asks.

    Thresholds are constructor parameters rather than module constants because
    they are properties of a particular capability graph — the corpus test in
    `tests/test_intent_corpus.py` is what justifies the defaults.
    """

    def __init__(
        self,
        graph: CapabilityGraph,
        *,
        tie_breaker: TieBreaker | None = None,
        confidence_floor: float = 0.42,
        ambiguity_margin: float = 0.12,
        shortlist_floor: float = 0.16,
        shortlist_size: int = 3,
        domain_boost: float = 0.15,
    ) -> None:
        self._graph = graph
        self._tie_breaker = tie_breaker
        self._confidence_floor = confidence_floor
        self._ambiguity_margin = ambiguity_margin
        self._shortlist_floor = shortlist_floor
        self._shortlist_size = shortlist_size
        self._domain_boost = domain_boost
        self._index = _LexicalIndex(graph)

    async def route(self, request: str) -> RouteDecision:
        exact = self._exact_matches(request)
        candidates = self._score(request)

        # Layer 1 — an unambiguous verbatim trigger is the end of the story.
        if len(exact) == 1:
            capability_id = exact[0]
            return RouteDecision(
                outcome="resolved",
                strategy="exact",
                capability_id=capability_id,
                confidence=1.0,
                trace=RouteTrace(
                    candidates=candidates,
                    notes=(f"exact trigger match on {capability_id}",),
                ),
            )

        notes: list[str] = []
        if len(exact) > 1:
            # Two capabilities both claim a verbatim phrase in this request.
            # The graph forbids sharing a phrase, so this is a genuinely
            # multi-intent sentence — shortlist rather than pick.
            notes.append(f"multiple exact matches: {', '.join(exact)}")
            shortlist = [c for c in candidates if c.capability_id in exact] or [
                Candidate(capability_id=cid, score=0.0, signals=("exact",))
                for cid in exact
            ]
        else:
            shortlist = self._shortlist(candidates)

        # Layer 2/3 — deterministic resolution when the field is well separated.
        if not exact and candidates:
            top = candidates[0]
            runner_up = candidates[1].score if len(candidates) > 1 else 0.0
            if (
                top.score >= self._confidence_floor
                and (top.score - runner_up) >= self._ambiguity_margin
            ):
                return RouteDecision(
                    outcome="resolved",
                    strategy="lexical",
                    capability_id=top.capability_id,
                    confidence=round(top.score, 4),
                    trace=RouteTrace(candidates=candidates, notes=tuple(notes)),
                )
            notes.append(
                f"deterministic gate not met: top={top.score:.3f} "
                f"runner_up={runner_up:.3f} floor={self._confidence_floor} "
                f"margin={self._ambiguity_margin}"
            )
        elif not candidates:
            notes.append("no candidate matched any lexicon entry")

        # Fallback — the graph could not separate the field. Ask the LLM to
        # choose from what the graph already found, and verify its answer.
        if shortlist and self._tie_breaker is not None:
            decision = await self._break_tie(request, shortlist, candidates, notes)
            if decision is not None:
                return decision

        return self._clarify(candidates, shortlist, notes)

    # ── Internals ──────────────────────────────────────────────────────────

    def _exact_matches(self, request: str) -> list[str]:
        """Capabilities whose registered phrase appears verbatim in the request.

        Longer phrases are checked first so a specific trigger wins over a
        shorter one it contains.
        """
        haystack = f" {normalize(request)} "
        matched: list[str] = []
        for phrase, capability_id in self._index.phrases_by_length:
            if capability_id in matched:
                continue
            if f" {phrase} " in haystack:
                matched.append(capability_id)
        return matched

    def _score(self, request: str) -> tuple[Candidate, ...]:
        query = [stem(t) for t in tokenize(request) if t not in STOPWORDS]
        if not query:
            return ()

        unique = list(dict.fromkeys(query))
        bigrams = set(pairwise(query))
        denominator = sum(self._index.idf.get(t, _UNKNOWN_IDF) for t in unique) or 1.0
        domains_mentioned = self._index.domains_mentioned(unique)

        scored: list[Candidate] = []
        for capability_id, terms in self._index.terms.items():
            numerator = 0.0
            signals: list[str] = []
            for token in unique:
                weight = terms.get(token)
                if weight is not None:
                    numerator += self._index.idf[token] * weight
                    signals.append(f"token:{token}")
            for bigram in bigrams & self._index.bigrams[capability_id]:
                numerator += _BIGRAM_BONUS * (
                    self._index.idf.get(bigram[0], _UNKNOWN_IDF)
                    + self._index.idf.get(bigram[1], _UNKNOWN_IDF)
                ) / 2
                signals.append(f"bigram:{bigram[0]} {bigram[1]}")

            if numerator <= 0.0:
                continue

            score = numerator / denominator
            domain = self._graph.capability(capability_id).domain
            if domain in domains_mentioned:
                # Multiplicative, so context can sharpen an existing signal but
                # can never create one out of nothing.
                score *= 1.0 + self._domain_boost
                signals.append(f"domain:{domain}")
            scored.append(
                Candidate(
                    capability_id=capability_id,
                    score=round(min(score, 0.99), 4),
                    signals=tuple(signals),
                )
            )

        scored.sort(key=lambda c: (-c.score, c.capability_id))
        return tuple(scored)

    def _shortlist(self, candidates: Sequence[Candidate]) -> list[Candidate]:
        return [
            c for c in candidates if c.score >= self._shortlist_floor
        ][: self._shortlist_size]

    async def _break_tie(
        self,
        request: str,
        shortlist: Sequence[Candidate],
        candidates: tuple[Candidate, ...],
        notes: list[str],
    ) -> RouteDecision | None:
        options = [
            TieBreakOption(
                capability_id=c.capability_id,
                title=self._graph.capability(c.capability_id).title,
                description=self._graph.capability(c.capability_id).description,
            )
            for c in shortlist
        ]
        assert self._tie_breaker is not None
        try:
            chosen = await self._tie_breaker.choose(request, options)
        except Exception as exc:  # a tie-breaker outage must not fail the request
            notes.append(f"tie-breaker error: {type(exc).__name__}: {exc}")
            return None

        allowed = {c.capability_id for c in shortlist}
        if chosen is None:
            notes.append("tie-breaker declined to choose")
            return None
        if chosen not in allowed:
            notes.append(
                f"tie-breaker returned off-list capability {chosen!r}; discarded"
            )
            return None

        confidence = next(c.score for c in shortlist if c.capability_id == chosen)
        notes.append(f"tie-breaker selected {chosen} from {sorted(allowed)}")
        return RouteDecision(
            outcome="resolved",
            strategy="llm_fallback",
            capability_id=chosen,
            confidence=round(confidence, 4),
            trace=RouteTrace(
                candidates=candidates,
                notes=tuple(notes),
                shortlist=tuple(sorted(allowed)),
            ),
        )

    def _clarify(
        self,
        candidates: tuple[Candidate, ...],
        shortlist: Sequence[Candidate],
        notes: list[str],
    ) -> RouteDecision:
        options = tuple(
            self._graph.capability(c.capability_id).title for c in shortlist
        )
        question = (
            "Which of these did you mean?"
            if options
            else "I could not match that to anything I can do. Could you rephrase it?"
        )
        return RouteDecision(
            outcome="clarify",
            strategy="none",
            question=question,
            options=options,
            trace=RouteTrace(
                candidates=candidates,
                notes=tuple(notes),
                shortlist=tuple(c.capability_id for c in shortlist),
            ),
        )


class _LexicalIndex:
    """Precomputed term weights, bigrams and IDF for one capability graph."""

    def __init__(self, graph: CapabilityGraph) -> None:
        self.terms: dict[str, dict[str, float]] = {}
        self.bigrams: dict[str, set[tuple[str, str]]] = {}
        phrases: list[tuple[str, str]] = []

        for capability in graph.capabilities.values():
            weights: dict[str, float] = {}
            bigrams: set[tuple[str, str]] = set()
            sources = [(capability.triggers + capability.aliases, _PHRASE_WEIGHT)]
            sources.append(((capability.title,), _TITLE_WEIGHT))
            for texts, weight in sources:
                for text in texts:
                    tokens = [stem(t) for t in tokenize(text) if t not in STOPWORDS]
                    for token in tokens:
                        weights[token] = max(weights.get(token, 0.0), weight)
                    bigrams.update(pairwise(tokens))
            for phrase in capability.triggers + capability.aliases:
                phrases.append((normalize(phrase), capability.id))
            self.terms[capability.id] = weights
            self.bigrams[capability.id] = bigrams

        # Longest phrase first: "review the pipeline" must beat "pipeline".
        self.phrases_by_length = sorted(
            phrases, key=lambda item: (-len(item[0]), item[0])
        )

        total = max(len(self.terms), 1)
        document_frequency: dict[str, int] = {}
        for weights in self.terms.values():
            for token in weights:
                document_frequency[token] = document_frequency.get(token, 0) + 1
        self.idf = {
            token: math.log((total + 1) / (df + 1)) + 1.0
            for token, df in document_frequency.items()
        }

        self._domain_terms = {
            domain.id: {stem(t) for term in domain.terms for t in tokenize(term)}
            for domain in graph.domains.values()
        }

    def domains_mentioned(self, tokens: Sequence[str]) -> set[str]:
        present = set(tokens)
        return {
            domain_id
            for domain_id, terms in self._domain_terms.items()
            if present & terms
        }
