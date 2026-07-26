"""Routing lint — spec: capability-graph-lint."""

from __future__ import annotations

from graph_router.lint import Finding, LintReport, lint_graph
from graph_router.models import (
    Branch,
    Capability,
    CycleConfig,
    Domain,
    RegistryDocument,
    SkillProvider,
)
from graph_router.registry import load_registry
from graph_router.seed import load_seed_graph


def graph_of(capabilities, providers=("s1", "s2")):
    return load_registry(
        RegistryDocument(
            domains=(Domain(id="d", title="D"),),
            providers=tuple(
                SkillProvider(id=p, name=p, handler="h") for p in providers
            ),
            capabilities=tuple(capabilities),
        )
    )


def chain(cid, triggers, aliases=(), providers=("s1",)):
    return Capability(
        id=cid, domain="d", title=cid.replace("_", " "), description="",
        shape="chain", providers=tuple(providers),
        triggers=tuple(triggers), aliases=tuple(aliases),
    )


def codes(report: LintReport) -> set[str]:
    return {finding.code for finding in report.findings}


async def test_seed_graph_has_no_lint_errors():
    report = await lint_graph(load_seed_graph())

    assert report.errors == ()
    assert report.ok


async def test_clean_graph_produces_empty_report():
    graph = graph_of(
        [
            chain("alpha_thing", ["reticulate the splines"], ["spline work"]),
            chain("beta_thing", ["polish the widgets"], ["widget polishing"], ("s2",)),
        ]
    )

    report = await lint_graph(graph)

    assert report.findings == ()
    assert report.ok


async def test_trigger_that_does_not_route_home_is_an_error():
    """A short trigger swallowed by a longer one on another capability."""
    graph = graph_of(
        [
            chain("narrow", ["invoice"], ["invoice single"]),
            chain("wide", ["invoice reconciliation report"], ["reconcile invoice"]),
        ]
    )

    report = await lint_graph(graph)

    routing_errors = [f for f in report.errors if f.code.startswith("trigger_")]
    assert routing_errors, report.findings
    assert not report.ok


async def test_orphan_provider_warns():
    graph = graph_of(
        [chain("alpha_thing", ["reticulate the splines"], ["spline work"])],
        providers=("s1", "unused_provider"),
    )

    report = await lint_graph(graph)

    orphans = [f for f in report.warnings if f.code == "orphan_provider"]
    assert [f.subject for f in orphans] == ["unused_provider"]
    assert report.ok, "an orphan is advice, not a blocker"


async def test_thin_trigger_surface_warns():
    graph = graph_of([chain("alpha_thing", ["reticulate the splines"])])

    report = await lint_graph(graph)

    assert "thin_trigger_surface" in codes(report)
    assert report.ok


async def test_duplicate_branch_provider_warns():
    graph = graph_of(
        [
            Capability(
                id="fan_out", domain="d", title="Fan out", description="",
                shape="diamond", providers=("s1", "s1", "s2"),
                merge_provider="s2", triggers=("fan the work out",),
                aliases=("spread the work",),
            )
        ]
    )

    report = await lint_graph(graph)

    finding = next(f for f in report.warnings if f.code == "duplicate_branch_provider")
    assert "s1" in finding.message


async def test_cycle_budget_too_small_warns():
    graph = graph_of(
        [
            Capability(
                id="sweep_it", domain="d", title="Sweep", description="",
                shape="cycle", providers=("s1", "s2"),
                cycle=CycleConfig(max_iterations=5, cost_budget=3),
                triggers=("sweep the whole thing",), aliases=("do a sweep",),
            )
        ]
    )

    report = await lint_graph(graph)

    finding = next(f for f in report.warnings if f.code == "cycle_budget_too_small")
    assert "halt on budget" in finding.message


async def test_cycle_with_adequate_budget_does_not_warn():
    graph = graph_of(
        [
            Capability(
                id="sweep_it", domain="d", title="Sweep", description="",
                shape="cycle", providers=("s1", "s2"),
                cycle=CycleConfig(max_iterations=5, cost_budget=20),
                triggers=("sweep the whole thing",), aliases=("do a sweep",),
            )
        ]
    )

    report = await lint_graph(graph)

    assert "cycle_budget_too_small" not in codes(report)


async def test_branch_after_always_is_unreachable():
    graph = graph_of(
        [
            Capability(
                id="route_it", domain="d", title="Route", description="",
                shape="router",
                branches=(
                    Branch(name="catch_all", predicate="always", providers=("s1",)),
                    Branch(
                        name="critical", predicate="critical_severity",
                        providers=("s2",),
                    ),
                    Branch(name="fallback", predicate="always", providers=("s1",)),
                ),
                triggers=("route the request",), aliases=("send it onward",),
            )
        ]
    )

    report = await lint_graph(graph)

    finding = next(f for f in report.warnings if f.code == "unreachable_branch")
    assert "critical" in finding.message and "fallback" in finding.message


async def test_findings_carry_severity_and_code():
    graph = graph_of(
        [chain("alpha_thing", ["reticulate the splines"])],
        providers=("s1", "unused"),
    )

    report = await lint_graph(graph)

    assert report.findings
    for finding in report.findings:
        assert finding.severity in {"error", "warn"}
        assert finding.code and finding.subject and finding.message


def test_ok_is_false_only_for_errors():
    warn_only = LintReport(findings=(Finding("warn", "c", "s", "m"),))
    with_error = LintReport(
        findings=(Finding("warn", "c", "s", "m"), Finding("error", "e", "s", "m"))
    )

    assert warn_only.ok
    assert not with_error.ok
    assert bool(warn_only), "a report with findings is still truthy"


async def test_lint_is_deterministic():
    graph = load_seed_graph()

    first = await lint_graph(graph)
    second = await lint_graph(graph)

    assert first.findings == second.findings


async def test_lint_makes_no_llm_calls_even_when_one_is_available(monkeypatch):
    """Lint must stay offline and deterministic regardless of the environment."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "would-be-used-if-we-let-it")

    report = await lint_graph(load_seed_graph())

    assert report.ok
