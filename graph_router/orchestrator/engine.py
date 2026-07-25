"""The orchestrator: route a request, then execute what it resolved to.

Order of operations is deliberate. Routing happens first and can end the run —
a `clarify` outcome invokes no provider at all, which is the cheapest possible
response to an ambiguous request and the reason the router is allowed to refuse.
When routing does resolve, the capability's `depends_on` closure runs first, in
the registry's topological order, and every step lands in one shared ledger.
"""

from __future__ import annotations

import logging
from typing import Any

from ..a2a import A2AClient
from ..intent import IntentRouter
from ..models import Capability, LedgerEntry, RunResult, RunStatus
from ..registry import CapabilityGraph
from ..skills import SkillRegistry
from .invoker import ProviderInvoker
from .shapes import ShapeBuilder
from .state import RunState, new_state

logger = logging.getLogger(__name__)


class Orchestrator:
    """Routes and executes one request at a time against a capability graph."""

    def __init__(
        self,
        *,
        graph: CapabilityGraph,
        router: IntentRouter,
        skills: SkillRegistry | None = None,
        a2a_client: A2AClient | None = None,
        concurrency: int = 8,
        step_timeout: float = 15.0,
    ) -> None:
        self._graph = graph
        self._router = router
        self._skills = skills or SkillRegistry()
        self._a2a = a2a_client
        self._concurrency = concurrency
        self._step_timeout = step_timeout

    async def run(
        self,
        request: str,
        *,
        payload: dict[str, Any] | None = None,
        subject_token: str | None = None,
    ) -> RunResult:
        decision = await self._router.route(request)
        if decision.outcome != "resolved" or decision.capability_id is None:
            return RunResult(
                status="clarify",
                route=decision,
                detail=decision.question,
            )

        invoker = ProviderInvoker(
            graph=self._graph,
            skills=self._skills,
            a2a_client=self._a2a,
            concurrency=self._concurrency,
            step_timeout=self._step_timeout,
            subject_token=subject_token,
        )
        builder = ShapeBuilder(graph=self._graph, invoker=invoker)

        ledger: list[LedgerEntry] = []
        carried: dict[str, Any] = dict(payload or {})
        final_state: RunState | None = None
        final_capability: Capability | None = None

        # Dependencies first. Each one's outputs are carried into the next as
        # payload context, which is what makes `depends_on` more than ordering.
        for capability_id in self._graph.dependency_order(decision.capability_id):
            capability = self._graph.capability(capability_id)
            compiled = builder.build(capability)
            state = new_state(request, capability_id, carried)

            result_state: RunState = await compiled.ainvoke(
                state,
                config={"recursion_limit": _recursion_limit(capability)},
            )
            ledger.extend(result_state.get("ledger", []))
            outputs = _outputs_for(capability, result_state)
            if capability_id != decision.capability_id:
                carried = {**carried, f"{capability_id}_result": outputs}
            final_state, final_capability = result_state, capability

        assert final_state is not None and final_capability is not None
        return RunResult(
            status=_status_for(final_capability, final_state),
            route=decision,
            capability_id=decision.capability_id,
            outputs=_outputs_for(final_capability, final_state),
            ledger=tuple(ledger),
            iterations=final_state.get("iteration", 0),
            detail=final_state.get("stop_reason"),
        )


def _recursion_limit(capability: Capability) -> int:
    """Headroom for LangGraph supersteps.

    A cycle costs two supersteps per iteration; the constant covers the fixed
    nodes of the other shapes. This is a guard against a runaway graph, not the
    cycle's real limit — that is `CycleConfig.max_iterations`.
    """
    if capability.cycle is not None:
        return capability.cycle.max_iterations * 2 + 10
    return 25


def _status_for(capability: Capability, state: RunState) -> RunStatus:
    """Derive the terminal status from what actually ran.

    A cycle reports *how* it stopped, because "we ran out of budget" and "we
    found everything" are different answers that a bare `ok` would conflate.
    """
    if capability.shape == "cycle":
        stop_reason = state.get("stop_reason")
        if stop_reason in {"converged", "capped", "budget_exhausted"}:
            return stop_reason  # type: ignore[return-value]

    results = state.get("results", [])
    if not results:
        return "failed"
    succeeded = [r for r in results if r.outcome == "ok"]
    if not succeeded:
        return "failed"
    return "ok" if len(succeeded) == len(results) else "partial"


def _outputs_for(capability: Capability, state: RunState) -> dict[str, Any]:
    """The answer, as opposed to the intermediate results.

    Which provider holds it depends on the shape, so this is the one place that
    has to know about all four.
    """
    upstream = state.get("upstream", {})

    if capability.shape == "diamond" and capability.merge_provider:
        return dict(upstream.get(capability.merge_provider, {}))

    if capability.shape == "cycle":
        return {
            "findings": list(state.get("findings", [])),
            "iterations": state.get("iteration", 0),
            "stop_reason": state.get("stop_reason"),
        }

    if capability.shape == "router":
        branch = next(
            (b for b in capability.branches if b.name == state.get("branch")), None
        )
        provider_ids = branch.providers if branch else ()
    else:  # chain
        provider_ids = capability.providers

    for provider_id in reversed(provider_ids):
        if provider_id in upstream:
            return dict(upstream[provider_id])
    return {}
