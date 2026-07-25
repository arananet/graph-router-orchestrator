"""The four shapes, built as LangGraph state graphs from registry data.

    chain   START → s1 → s2 → s3 → END
    diamond START → (b1 ‖ b2 ‖ b3) → verify → merge → END
    router  START → decide →(predicate)→ one branch → END
    cycle   START → iterate →(stop?)→ END, else back to iterate

Nothing here is capability-specific: each builder reads a `Capability` and emits
a graph. Adding a capability is a data change, which is the property that makes
the shape vocabulary worth having in the first place.
"""

from __future__ import annotations

from collections.abc import Callable
from itertools import pairwise

from langgraph.graph import END, START, StateGraph

from ..models import Capability
from ..registry import CapabilityGraph
from .invoker import ProviderInvoker
from .state import RunState

#: Named predicates a `router` capability may reference. Keeping them in a
#: registry — rather than as lambdas in the graph data — means a routing
#: decision is reviewable code with a name that shows up in the ledger.
Predicate = Callable[[RunState], bool]

CRITICAL_WORDS = (
    "down", "outage", "critical", "sev1", "urgent", "broken", "breach", "degraded",
)


def _critical_severity(state: RunState) -> bool:
    severity = str(state.get("payload", {}).get("severity", "")).lower()
    if severity in {"sev1", "critical", "high"}:
        return True
    request = state.get("request", "").lower()
    return any(word in request for word in CRITICAL_WORDS)


PREDICATES: dict[str, Predicate] = {
    "critical_severity": _critical_severity,
    "always": lambda _state: True,
}


class ShapeBuilder:
    """Compiles a capability into an executable LangGraph."""

    def __init__(self, *, graph: CapabilityGraph, invoker: ProviderInvoker) -> None:
        self._graph = graph
        self._invoker = invoker

    def build(self, capability: Capability):
        builder = {
            "chain": self._build_chain,
            "diamond": self._build_diamond,
            "router": self._build_router,
            "cycle": self._build_cycle,
        }[capability.shape]
        return builder(capability)

    # ── Chain ──────────────────────────────────────────────────────────────

    def _build_chain(self, capability: Capability):
        """Strictly sequential. A failed step short-circuits the rest: the
        following step's whole purpose is to consume output that no longer
        exists, so running it would manufacture a plausible-looking wrong
        answer."""
        graph = StateGraph(RunState)
        names = [f"step__{pid}" for pid in capability.providers]

        for provider_id, name in zip(capability.providers, names):
            graph.add_node(name, self._chain_step(capability, provider_id))

        graph.add_edge(START, names[0])
        for current, following in pairwise(names):
            graph.add_edge(current, following)
        graph.add_edge(names[-1], END)
        return graph.compile()

    def _chain_step(self, capability: Capability, provider_id: str):
        async def step(state: RunState) -> dict:
            broken = [r for r in state.get("results", []) if r.outcome != "ok"]
            if broken:
                result, entry = ProviderInvoker.skipped(
                    provider_id,
                    capability_id=capability.id,
                    shape="chain",
                    kind=self._graph.provider(provider_id).kind,
                    reason=f"upstream step {broken[0].provider_id} did not succeed",
                )
                return {"results": [result], "ledger": [entry]}

            result, entry = await self._invoker.invoke(
                provider_id,
                capability_id=capability.id,
                shape="chain",
                request=state["request"],
                payload=state["payload"],
                upstream=state.get("upstream", {}),
            )
            return _step_update(provider_id, result, entry)

        return step

    # ── Diamond ────────────────────────────────────────────────────────────

    def _build_diamond(self, capability: Capability):
        """Fan out, verify, merge. Branches are independent by construction —
        each receives the same upstream and none reads another's output — which
        is what makes running them in one superstep safe."""
        graph = StateGraph(RunState)

        branch_names = []
        for provider_id in capability.providers:
            name = f"branch__{provider_id}"
            branch_names.append(name)
            graph.add_node(name, self._diamond_branch(capability, provider_id))

        graph.add_node("verify", self._diamond_verify(capability))
        graph.add_node("merge", self._diamond_merge(capability))

        for name in branch_names:
            graph.add_edge(START, name)
            graph.add_edge(name, "verify")

        graph.add_conditional_edges(
            "verify",
            _merge_or_stop,
            {"merge": "merge", "stop": END},
        )
        graph.add_edge("merge", END)
        return graph.compile()

    def _diamond_branch(self, capability: Capability, provider_id: str):
        async def branch(state: RunState) -> dict:
            result, entry = await self._invoker.invoke(
                provider_id,
                capability_id=capability.id,
                shape="diamond",
                request=state["request"],
                payload=state["payload"],
                upstream={},
            )
            return _step_update(provider_id, result, entry)

        return branch

    def _diamond_verify(self, capability: Capability):
        async def verify(state: RunState) -> dict:
            if capability.verifier is None:
                return {}
            result, entry = await self._invoker.invoke(
                capability.verifier,
                capability_id=capability.id,
                shape="diamond",
                request=state["request"],
                payload=state["payload"],
                upstream=state.get("upstream", {}),
                detail="verification step",
            )
            # The verifier's own outcome is recorded but does not gate the
            # merge — a failed verifier means "unverified", not "no answer".
            return {"results": [], "ledger": [entry], "upstream": {capability.verifier: result.output}}

        return verify

    def _diamond_merge(self, capability: Capability):
        async def merge(state: RunState) -> dict:
            assert capability.merge_provider is not None
            succeeded = {
                r.provider_id: r.output
                for r in state.get("results", [])
                if r.outcome == "ok"
            }
            result, entry = await self._invoker.invoke(
                capability.merge_provider,
                capability_id=capability.id,
                shape="diamond",
                request=state["request"],
                payload=state["payload"],
                upstream={**state.get("upstream", {}), **succeeded},
                detail="merge step",
            )
            return {
                "ledger": [entry],
                "upstream": {capability.merge_provider: result.output},
            }

        return merge

    # ── Router ─────────────────────────────────────────────────────────────

    def _build_router(self, capability: Capability):
        """One decision node, exactly one downstream branch."""
        graph = StateGraph(RunState)
        graph.add_node("decide", self._router_decide(capability))

        path_map: dict[str, str] = {}
        for branch in capability.branches:
            node = f"branch__{branch.name}"
            path_map[branch.name] = node
            graph.add_node(node, self._router_branch(capability, branch))
            graph.add_edge(node, END)

        graph.add_edge(START, "decide")
        graph.add_conditional_edges("decide", _take_branch, path_map)
        return graph.compile()

    def _router_decide(self, capability: Capability):
        async def decide(state: RunState) -> dict:
            for branch in capability.branches:
                predicate = PREDICATES.get(branch.predicate)
                if predicate is None:
                    raise KeyError(
                        f"capability {capability.id!r} references unknown predicate "
                        f"{branch.predicate!r}"
                    )
                if predicate(state):
                    return {"branch": branch.name, "predicate": branch.predicate}
            # Unreachable: the registry requires a final 'always' branch.
            raise AssertionError(f"no branch matched for {capability.id!r}")

        return decide

    def _router_branch(self, capability: Capability, branch):
        async def run_branch(state: RunState) -> dict:
            detail = f"branch={branch.name} predicate={branch.predicate}"
            results, ledger, outputs = [], [], {}
            upstream = dict(state.get("upstream", {}))
            for provider_id in branch.providers:
                result, entry = await self._invoker.invoke(
                    provider_id,
                    capability_id=capability.id,
                    shape="router",
                    request=state["request"],
                    payload=state["payload"],
                    upstream=upstream,
                    detail=detail,
                )
                results.append(result)
                ledger.append(entry)
                if result.outcome == "ok":
                    upstream[provider_id] = result.output
                    outputs[provider_id] = result.output
            return {"results": results, "ledger": ledger, "upstream": outputs}

        return run_branch

    # ── Cycle ──────────────────────────────────────────────────────────────

    def _build_cycle(self, capability: Capability):
        """Bounded discovery. The loop exits when a round adds nothing new; the
        iteration cap and cost budget are backstops for when it doesn't."""
        graph = StateGraph(RunState)
        graph.add_node("iterate", self._cycle_iteration(capability))
        graph.add_edge(START, "iterate")
        graph.add_conditional_edges(
            "iterate",
            _cycle_should_continue,
            {"continue": "iterate", "stop": END},
        )
        return graph.compile()

    def _cycle_iteration(self, capability: Capability):
        async def iterate(state: RunState) -> dict:
            iteration = state.get("iteration", 0)
            known = set(state.get("findings", []))
            payload = {**state["payload"], "iteration": iteration,
                       "known_findings": sorted(known)}

            results, ledger, discovered, outputs = [], [], [], {}
            upstream = dict(state.get("upstream", {}))
            spent = 0
            for provider_id in capability.providers:
                result, entry = await self._invoker.invoke(
                    provider_id,
                    capability_id=capability.id,
                    shape="cycle",
                    request=state["request"],
                    payload=payload,
                    upstream=upstream,
                    detail=f"iteration={iteration}",
                )
                results.append(result)
                ledger.append(entry)
                spent += entry.cost
                if result.outcome == "ok":
                    upstream[provider_id] = result.output
                    outputs[provider_id] = result.output
                    for finding in _findings_of(result.output):
                        if finding not in known:
                            known.add(finding)
                            discovered.append(finding)

            return {
                "results": results,
                "ledger": ledger,
                "upstream": outputs,
                "findings": discovered,
                "cost": spent,
                "iteration": iteration + 1,
                "stop_reason": _cycle_stop_reason(capability, iteration + 1,
                                                  state.get("cost", 0) + spent,
                                                  discovered),
            }

        return iterate


# ── Edge functions ─────────────────────────────────────────────────────────


def _merge_or_stop(state: RunState) -> str:
    """Merge only if at least one branch produced something to merge."""
    if any(r.outcome == "ok" for r in state.get("results", [])):
        return "merge"
    return "stop"


def _take_branch(state: RunState) -> str:
    branch = state.get("branch")
    assert branch is not None, "decide node must set a branch"
    return branch


def _cycle_should_continue(state: RunState) -> str:
    """The iteration node already decided; this edge just reads the verdict."""
    return "stop" if state.get("stop_reason") else "continue"


def _cycle_stop_reason(
    capability: Capability,
    iterations_done: int,
    cost_spent: int,
    discovered: list[str],
) -> str | None:
    """Why the loop should stop, or None to keep going.

    Convergence is checked first: a round that found nothing new is a finished
    search, and reporting that as `capped` because it happened to land on the
    last allowed iteration would misdescribe a successful run.
    """
    assert capability.cycle is not None
    if not discovered:
        return "converged"
    if cost_spent >= capability.cycle.cost_budget:
        return "budget_exhausted"
    if iterations_done >= capability.cycle.max_iterations:
        return "capped"
    return None


def _step_update(provider_id: str, result, entry) -> dict:
    update = {"results": [result], "ledger": [entry]}
    if result.outcome == "ok":
        update["upstream"] = {provider_id: result.output}
    return update


def _findings_of(output: dict) -> list[str]:
    findings = output.get("findings", [])
    return [str(f) for f in findings] if isinstance(findings, list) else []
