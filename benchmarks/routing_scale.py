"""Where does flat lexical routing stop working?

Generates synthetic capability graphs of increasing size and measures what
happens to routing as the graph grows. Produces the numbers quoted in
`docs/adr/0001-graph-shapes-and-scalability.md`.

    python benchmarks/routing_scale.py

The workload is deliberately harsh: each query is a capability's own trigger
with the single discriminating token removed, so at 500 capabilities roughly
twenty of them are competing on identical evidence. Real graphs are kinder.
What matters is not the absolute accuracy but the three trends — latency grows
linearly, resolution collapses, and false routes stay at zero.
"""

from __future__ import annotations

import asyncio
import itertools
import random
import time

from graph_router.intent import IntentRouter
from graph_router.models import Capability, Domain, RegistryDocument, SkillProvider
from graph_router.registry import CapabilityGraph, load_registry

VERBS = [
    "review", "audit", "reconcile", "forecast", "triage", "screen", "scan",
    "summarize", "approve", "escalate", "export", "refresh", "validate",
    "compare", "draft", "archive",
]
NOUNS = [
    "invoice", "ledger", "runway", "pipeline", "deal", "ticket", "incident",
    "repo", "candidate", "policy", "churn", "usage", "payroll", "release",
    "market", "vendor", "contract", "renewal", "expense", "budget", "roadmap",
    "sprint", "backlog", "account",
]
QUALIFIERS = [
    "monthly", "quarterly", "enterprise", "inbound", "urgent", "regional",
    "annual", "internal", "external", "legacy", "pilot", "beta", "north",
    "south", "tier1", "tier2", "weekly", "daily",
]
DOMAINS = ["finance", "revenue", "support", "engineering", "people"]

SIZES = (20, 100, 500, 1000, 2000, 5000)
SAMPLE = 300


def capability_rows(count: int) -> list[tuple[str, str, str, str, str]]:
    combos = list(itertools.product(VERBS, NOUNS, QUALIFIERS))
    random.seed(11)
    random.shuffle(combos)
    return [
        (f"cap{i}", DOMAINS[i % len(DOMAINS)], verb, noun, qualifier)
        for i, (verb, noun, qualifier) in enumerate(combos[:count])
    ]


def build(rows, domains: list[str]) -> CapabilityGraph:
    return load_registry(
        RegistryDocument(
            domains=tuple(Domain(id=d, title=d, terms=(d,)) for d in domains),
            providers=(SkillProvider(id="s1", name="s1", handler="h"),),
            capabilities=tuple(
                Capability(
                    id=cid, domain=domain, title=f"{verb} {noun}", description="",
                    shape="chain", providers=("s1",),
                    triggers=(f"{verb} {noun} {qualifier}",),
                )
                for cid, domain, verb, noun, qualifier in rows
            ),
        )
    )


async def measure(router: IntentRouter, sample) -> tuple[float, float, list[float]]:
    correct = false = 0
    latencies: list[float] = []
    for cid, _domain, verb, noun, _qualifier in sample:
        query = f"{verb} the {noun} please"
        started = time.perf_counter()
        decision = await router.route(query)
        latencies.append((time.perf_counter() - started) * 1e6)
        if decision.outcome == "resolved":
            if decision.capability_id == cid:
                correct += 1
            else:
                false += 1
    total = len(sample)
    return 100 * correct / total, 100 * false / total, sorted(latencies)


async def main() -> None:
    print(
        f"{'caps':>6} {'correct%':>9} {'false%':>8} {'clarify%':>9} "
        f"{'p50_us':>8} {'p95_us':>8} {'partitioned%':>13}"
    )
    for size in SIZES:
        rows = capability_rows(size)
        random.seed(99)
        sample = random.sample(rows, min(SAMPLE, size))

        flat = IntentRouter(build(rows, DOMAINS))
        correct, false, latencies = await measure(flat, sample)

        # The same corpus, but with the router scoped to the true domain —
        # i.e. what a two-level (domain, then capability) router would see.
        per_domain = {
            domain: IntentRouter(build([r for r in rows if r[1] == domain], [domain]))
            for domain in DOMAINS
        }
        partitioned = 0
        for row in sample:
            decision = await per_domain[row[1]].route(f"{row[2]} the {row[3]} please")
            partitioned += decision.capability_id == row[0]

        print(
            f"{size:6d} {correct:8.1f}% {false:7.1f}% "
            f"{100 - correct - false:8.1f}% "
            f"{latencies[len(latencies) // 2]:8.0f} "
            f"{latencies[int(len(latencies) * 0.95)]:8.0f} "
            f"{100 * partitioned / len(sample):12.1f}%"
        )


if __name__ == "__main__":
    asyncio.run(main())
