"""Static analysis of a capability graph's *routability*.

`load_registry` rejects graphs that are structurally broken. It has nothing to
say about graphs that are structurally perfect and route badly — which is the
failure mode that actually bites, because it stays invisible until a real
request lands on the wrong capability or, far more often, on none at all.

The behaviour this exists to catch is measured in
`docs/adr/0001-graph-shapes-and-scalability.md`: routing accuracy falls from
100% to 22.7% between 20 and 500 capabilities, entirely through vocabulary
collision. Every one of those collisions is present in the graph before any
request arrives, so lint finds them at authoring time.

Every check here is decidable from the graph alone. Checks that would need to
know what a provider *returns* at runtime — whether a cycle can actually
converge, say — are deliberately absent, because a lint rule that guesses is
worse than no rule.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Literal

from .intent import IntentRouter
from .registry import CapabilityGraph

Severity = Literal["error", "warn"]


@dataclass(frozen=True)
class Finding:
    """One problem, with a stable code so CI can filter on it."""

    severity: Severity
    code: str
    subject: str
    message: str

    def __str__(self) -> str:
        return f"[{self.severity}] {self.code}: {self.subject} — {self.message}"


@dataclass(frozen=True)
class LintReport:
    findings: tuple[Finding, ...] = ()

    @property
    def errors(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity == "error")

    @property
    def warnings(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity == "warn")

    @property
    def ok(self) -> bool:
        """Warnings are advice; only errors mean the graph should not ship."""
        return not self.errors

    def __bool__(self) -> bool:
        return bool(self.findings)


async def lint_graph(graph: CapabilityGraph) -> LintReport:
    """Analyse `graph` and return every finding, in a stable order.

    The router is reused rather than reimplemented so lint cannot drift from
    actual routing behaviour — lint should warn about exactly what the router
    will find ambiguous, not offer a second opinion.

    It is constructed here rather than accepted as an argument, and constructed
    without a tie-breaker on purpose. A caller-supplied router could carry an
    LLM, which would make lint non-deterministic and put a network call in the
    middle of a static check.
    """
    router = IntentRouter(graph)
    findings: list[Finding] = []

    findings.extend(await _check_triggers_route_home(graph, router))
    findings.extend(_check_thin_trigger_surface(graph))
    findings.extend(_check_orphan_providers(graph))
    findings.extend(_check_duplicate_branch_providers(graph))
    findings.extend(_check_router_branch_reachability(graph))
    findings.extend(_check_cycle_budgets(graph))

    return LintReport(findings=tuple(findings))


# ── Routability ────────────────────────────────────────────────────────────


async def _check_triggers_route_home(
    graph: CapabilityGraph, router: IntentRouter
) -> list[Finding]:
    """Every trigger must resolve to the capability that declared it.

    A trigger that routes somewhere else is a live misroute sitting in the
    graph; one that fails to resolve at all is a capability the user cannot
    reach by the words its author chose.
    """
    findings: list[Finding] = []
    for capability_id in sorted(graph.capabilities):
        capability = graph.capability(capability_id)
        for phrase in capability.triggers:
            decision = await router.route(phrase)
            if decision.outcome == "resolved":
                if decision.capability_id != capability_id:
                    findings.append(
                        Finding(
                            "error",
                            "trigger_routes_elsewhere",
                            capability_id,
                            f"its trigger {phrase!r} routes to "
                            f"{decision.capability_id!r} instead",
                        )
                    )
                continue

            runner_up = decision.trace.candidates[:2]
            competitors = ", ".join(
                f"{c.capability_id}={c.score}" for c in runner_up
            )
            findings.append(
                Finding(
                    "error",
                    "trigger_unroutable",
                    capability_id,
                    f"its trigger {phrase!r} does not resolve to it "
                    f"({competitors or 'no candidates'})",
                )
            )
    return findings


def _check_thin_trigger_surface(graph: CapabilityGraph) -> list[Finding]:
    """One phrase and no aliases is the profile that stops resolving first."""
    findings: list[Finding] = []
    for capability_id in sorted(graph.capabilities):
        capability = graph.capability(capability_id)
        if len(capability.triggers) == 1 and not capability.aliases:
            findings.append(
                Finding(
                    "warn",
                    "thin_trigger_surface",
                    capability_id,
                    "has one trigger and no aliases — it will be among the "
                    "first to become unroutable as the graph grows",
                )
            )
    return findings


# ── Hygiene ────────────────────────────────────────────────────────────────


def _check_orphan_providers(graph: CapabilityGraph) -> list[Finding]:
    referenced: set[str] = set()
    for capability_id in graph.capabilities:
        referenced.update(p.id for p in graph.providers_for(capability_id))

    return [
        Finding(
            "warn",
            "orphan_provider",
            provider_id,
            "is declared but no capability references it",
        )
        for provider_id in sorted(set(graph.providers) - referenced)
    ]


def _check_duplicate_branch_providers(graph: CapabilityGraph) -> list[Finding]:
    """A diamond naming one provider twice has fewer branches than it looks."""
    findings: list[Finding] = []
    for capability_id in sorted(graph.capabilities):
        capability = graph.capability(capability_id)
        if capability.shape != "diamond":
            continue
        duplicates = [
            provider_id
            for provider_id, count in Counter(capability.providers).items()
            if count > 1
        ]
        if duplicates:
            findings.append(
                Finding(
                    "warn",
                    "duplicate_branch_provider",
                    capability_id,
                    f"lists {', '.join(sorted(duplicates))} more than once, so "
                    f"it fans out narrower than its provider count suggests",
                )
            )
    return findings


def _check_router_branch_reachability(graph: CapabilityGraph) -> list[Finding]:
    """Branches are evaluated in order, so anything after `always` is dead."""
    findings: list[Finding] = []
    for capability_id in sorted(graph.capabilities):
        capability = graph.capability(capability_id)
        if capability.shape != "router":
            continue
        for index, branch in enumerate(capability.branches):
            if branch.predicate == "always" and index < len(capability.branches) - 1:
                dead = [b.name for b in capability.branches[index + 1 :]]
                findings.append(
                    Finding(
                        "warn",
                        "unreachable_branch",
                        capability_id,
                        f"branch {branch.name!r} always matches, so "
                        f"{', '.join(dead)} can never fire",
                    )
                )
                break
    return findings


def _check_cycle_budgets(graph: CapabilityGraph) -> list[Finding]:
    """A budget that cannot fund two iterations makes the loop pointless."""
    findings: list[Finding] = []
    for capability_id in sorted(graph.capabilities):
        capability = graph.capability(capability_id)
        if capability.shape != "cycle" or capability.cycle is None:
            continue
        per_iteration = sum(
            graph.provider(provider_id).unit_cost
            for provider_id in capability.providers
        )
        if per_iteration and capability.cycle.cost_budget < per_iteration * 2:
            findings.append(
                Finding(
                    "warn",
                    "cycle_budget_too_small",
                    capability_id,
                    f"one iteration costs {per_iteration} but cost_budget is "
                    f"{capability.cycle.cost_budget} — the loop can only ever "
                    f"halt on budget, never converge",
                )
            )
    return findings


__all__ = ["Finding", "LintReport", "Severity", "lint_graph"]
