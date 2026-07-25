"""Execution shapes — spec: graph-orchestrator-shapes.

These tests use instrumented providers rather than the seed data, because the
properties under test (ordering, concurrency, degradation, loop termination)
need providers that can be made to sleep, fail, or run dry on cue.

The timing assertions use generous bounds. They must prove parallelism without
flaking on a loaded CI runner — if one starts flaking, widen the bound rather
than deleting it, because it is the only thing standing between a diamond and
an accidental chain.
"""

from __future__ import annotations

import time

from graph_router.intent import IntentRouter
from graph_router.models import Branch, Capability, CycleConfig
from graph_router.orchestrator import Orchestrator

from .conftest import build_graph

STEP_DELAY = 0.1


def chain_capability(providers, **kwargs) -> Capability:
    return Capability(
        id="target", domain="test", title="Target", description="",
        shape="chain", providers=tuple(providers), triggers=("run the target",),
        **kwargs,
    )


async def run(graph, skills, request="run the target", **kwargs):
    orchestrator = Orchestrator(
        graph=graph, router=IntentRouter(graph), skills=skills, **kwargs
    )
    return await orchestrator.run(request)


# ── Chain ──────────────────────────────────────────────────────────────────


async def test_chain_executes_in_order_passing_state(probe_skills, probe):
    names = [probe_skills.add(f"s{i}", output={f"value{i}": i}) for i in range(3)]
    graph = build_graph([chain_capability(names)], names)

    result = await run(graph, probe_skills)

    assert result.status == "ok"
    assert probe.order == names, "chain steps must run in declared order"
    # Each step sees everything the steps before it produced.
    assert probe.inputs["s0"] == {}
    assert set(probe.inputs["s1"]) == {"s0"}
    assert set(probe.inputs["s2"]) == {"s0", "s1"}


async def test_chain_short_circuits_after_a_failure(probe_skills, probe):
    names = [
        probe_skills.add("s0"),
        probe_skills.add("s1", fails=True),
        probe_skills.add("s2"),
    ]
    graph = build_graph([chain_capability(names)], names)

    result = await run(graph, probe_skills)

    assert result.status == "partial"
    assert probe.count("s2") == 0, (
        "a step whose input never materialised must not run"
    )
    outcomes = {e.provider_id: e.outcome for e in result.ledger}
    assert outcomes == {"s0": "ok", "s1": "error", "s2": "skipped"}


# ── Diamond ────────────────────────────────────────────────────────────────


def diamond_capability(branches, merge, **kwargs) -> Capability:
    return Capability(
        id="target", domain="test", title="Target", description="",
        shape="diamond", providers=tuple(branches), merge_provider=merge,
        triggers=("run the target",), **kwargs,
    )


async def test_diamond_runs_branches_concurrently(probe_skills, probe):
    branches = [
        probe_skills.add(f"b{i}", delay=STEP_DELAY) for i in range(4)
    ]
    merge = probe_skills.add("merge")
    graph = build_graph(
        [diamond_capability(branches, merge)], [*branches, merge]
    )

    started = time.perf_counter()
    result = await run(graph, probe_skills)
    elapsed = time.perf_counter() - started

    assert result.status == "ok"
    serial_cost = STEP_DELAY * len(branches)
    assert elapsed < serial_cost * 0.6, (
        f"four {STEP_DELAY}s branches took {elapsed:.3f}s — that is a chain, "
        f"not a diamond"
    )
    assert probe.peak_in_flight == len(branches)


async def test_diamond_partial_failure_degrades(probe_skills, probe):
    branches = [
        probe_skills.add("b0"),
        probe_skills.add("b1", fails=True),
        probe_skills.add("b2"),
        probe_skills.add("b3"),
    ]
    merge = probe_skills.add("merge")
    graph = build_graph([diamond_capability(branches, merge)], [*branches, merge])

    result = await run(graph, probe_skills)

    assert result.status == "partial"
    assert probe.count("merge") == 1, "surviving branches must still be merged"
    assert set(probe.inputs["merge"]) == {"b0", "b2", "b3"}
    failed = [e for e in result.ledger if e.outcome == "error"]
    assert [e.provider_id for e in failed] == ["b1"]


async def test_diamond_total_failure_skips_merge(probe_skills, probe):
    branches = [probe_skills.add(f"b{i}", fails=True) for i in range(3)]
    merge = probe_skills.add("merge")
    graph = build_graph([diamond_capability(branches, merge)], [*branches, merge])

    result = await run(graph, probe_skills)

    assert result.status == "failed"
    assert probe.count("merge") == 0, "there is nothing to merge"
    assert result.outputs == {}


async def test_diamond_runs_the_verifier_before_merging(probe_skills, probe):
    branches = [probe_skills.add("b0"), probe_skills.add("b1")]
    verifier = probe_skills.add("verify")
    merge = probe_skills.add("merge")
    graph = build_graph(
        [diamond_capability(branches, merge, verifier=verifier)],
        [*branches, verifier, merge],
    )

    result = await run(graph, probe_skills)

    assert result.status == "ok"
    assert probe.order.index("verify") < probe.order.index("merge")
    assert set(probe.inputs["verify"]) == {"b0", "b1"}


async def test_concurrency_limit_respected(probe_skills, probe):
    limit = 3
    branches = [probe_skills.add(f"b{i}", delay=0.02) for i in range(limit * 2)]
    merge = probe_skills.add("merge")
    graph = build_graph([diamond_capability(branches, merge)], [*branches, merge])

    result = await run(graph, probe_skills, concurrency=limit)

    assert result.status == "ok"
    assert probe.peak_in_flight <= limit


async def test_step_timeout_isolated_to_branch(probe_skills, probe):
    branches = [
        probe_skills.add("slow", delay=1.0),
        probe_skills.add("fast0"),
        probe_skills.add("fast1"),
    ]
    merge = probe_skills.add("merge")
    graph = build_graph([diamond_capability(branches, merge)], [*branches, merge])

    result = await run(graph, probe_skills, step_timeout=0.05)

    assert result.status == "partial"
    outcomes = {e.provider_id: e.outcome for e in result.ledger}
    assert outcomes["slow"] == "timeout"
    assert outcomes["fast0"] == "ok" and outcomes["fast1"] == "ok"


# ── Router ─────────────────────────────────────────────────────────────────


def router_capability(critical_providers, standard_providers) -> Capability:
    return Capability(
        id="target", domain="test", title="Target", description="",
        shape="router", triggers=("run the target",),
        branches=(
            Branch(name="critical", predicate="critical_severity",
                   providers=tuple(critical_providers)),
            Branch(name="standard", predicate="always",
                   providers=tuple(standard_providers)),
        ),
    )


async def test_router_takes_exactly_one_branch(probe_skills, probe):
    critical = [probe_skills.add("page"), probe_skills.add("escalate")]
    standard = [probe_skills.add("queue")]
    graph = build_graph(
        [router_capability(critical, standard)], [*critical, *standard]
    )

    result = await run(graph, probe_skills, request="run the target, the api is down")

    assert result.status == "ok"
    assert probe.count("queue") == 0
    assert probe.count("page") == 1 and probe.count("escalate") == 1
    assert {e.detail for e in result.ledger} == {
        "branch=critical predicate=critical_severity"
    }


async def test_router_falls_through_to_the_always_branch(probe_skills, probe):
    critical = [probe_skills.add("page")]
    standard = [probe_skills.add("queue")]
    graph = build_graph(
        [router_capability(critical, standard)], [*critical, *standard]
    )

    result = await run(graph, probe_skills, request="run the target please")

    assert result.status == "ok"
    assert probe.count("page") == 0
    assert probe.count("queue") == 1
    assert all("branch=standard" in e.detail for e in result.ledger)


# ── Cycle ──────────────────────────────────────────────────────────────────


def cycle_capability(providers, *, max_iterations=4, cost_budget=100) -> Capability:
    return Capability(
        id="target", domain="test", title="Target", description="",
        shape="cycle", providers=tuple(providers), triggers=("run the target",),
        cycle=CycleConfig(max_iterations=max_iterations, cost_budget=cost_budget),
    )


async def test_cycle_converges_early(probe_skills, probe):
    scanner = probe_skills.add(
        "scan", findings_by_iteration=[["a", "b"], ["c"], []]
    )
    graph = build_graph([cycle_capability([scanner], max_iterations=6)], [scanner])

    result = await run(graph, probe_skills)

    assert result.status == "converged"
    assert result.iterations == 3, "stop the round after nothing new turns up"
    assert set(result.outputs["findings"]) == {"a", "b", "c"}


async def test_cycle_hard_caps_iterations(probe_skills, probe):
    # A scanner that always finds something new — the loop can only be stopped
    # by its cap, which is exactly the runaway case the cap exists for.
    scanner = probe_skills.add(
        "scan", findings_by_iteration=[[f"finding-{i}"] for i in range(50)]
    )
    graph = build_graph([cycle_capability([scanner], max_iterations=3)], [scanner])

    result = await run(graph, probe_skills)

    assert result.status == "capped"
    assert result.iterations == 3
    assert probe.count("scan") == 3


async def test_cycle_halts_on_budget_exhaustion(probe_skills, probe):
    scanner = probe_skills.add(
        "scan", findings_by_iteration=[[f"finding-{i}"] for i in range(50)]
    )
    graph = build_graph(
        [cycle_capability([scanner], max_iterations=10, cost_budget=2)], [scanner]
    )

    result = await run(graph, probe_skills)

    assert result.status == "budget_exhausted"
    assert probe.count("scan") == 2, "the budget must halt the loop before the cap"
    assert result.total_cost >= 2


async def test_cycle_deduplicates_findings_across_iterations(probe_skills):
    scanner = probe_skills.add(
        "scan", findings_by_iteration=[["a"], ["a", "b"], ["a", "b"]]
    )
    graph = build_graph([cycle_capability([scanner], max_iterations=5)], [scanner])

    result = await run(graph, probe_skills)

    assert result.outputs["findings"] == ["a", "b"]
    assert result.status == "converged"


# ── Cross-cutting ──────────────────────────────────────────────────────────


async def test_dependencies_execute_first(probe_skills, probe):
    base = probe_skills.add("base")
    mid = probe_skills.add("mid")
    top = probe_skills.add("top")
    graph = build_graph(
        [
            Capability(id="base_cap", domain="test", title="Base", description="",
                       shape="chain", providers=(base,), triggers=("base thing",)),
            Capability(id="mid_cap", domain="test", title="Mid", description="",
                       shape="chain", providers=(mid,), triggers=("mid thing",),
                       depends_on=("base_cap",)),
            Capability(id="target", domain="test", title="Target", description="",
                       shape="chain", providers=(top,), triggers=("run the target",),
                       depends_on=("mid_cap",)),
        ],
        [base, mid, top],
    )

    result = await run(graph, probe_skills)

    assert result.status == "ok"
    assert probe.order == [base, mid, top]
    assert [e.capability_id for e in result.ledger] == [
        "base_cap", "mid_cap", "target"
    ]


async def test_clarify_short_circuits_orchestration(probe_skills, probe):
    name = probe_skills.add("never")
    graph = build_graph([chain_capability([name])], [name])

    result = await run(graph, probe_skills, request="qwertyuiop asdfghjkl")

    assert result.status == "clarify"
    assert result.ledger == ()
    assert probe.order == [], "an unresolved request must invoke nothing"


async def test_ledger_records_one_row_per_call(probe_skills, probe):
    branches = [probe_skills.add("b0"), probe_skills.add("b1")]
    merge = probe_skills.add("merge")
    graph = build_graph([diamond_capability(branches, merge)], [*branches, merge])

    result = await run(graph, probe_skills)

    assert len(result.ledger) == 3
    for entry in result.ledger:
        assert entry.shape == "diamond"
        assert entry.capability_id == "target"
        assert entry.duration_ms >= 0.0
        assert entry.provider_kind == "skill"
        assert entry.grant_type is None, "local skills mint no tokens"
