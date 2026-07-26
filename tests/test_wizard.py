"""Graph authoring wizard — spec: graph-configuration-wizard.

Every test drives the session (or the shell with a scripted prompt) rather than
a mock of it, which is the point of keeping all the behaviour in
`WizardSession`: the interactive path and the scripted path are the same code.
"""

from __future__ import annotations

import pytest

from graph_router.models import Branch, CycleConfig
from graph_router.registry_file import load_registry_file
from graph_router.wizard import WizardSession, run_wizard

from .test_discovery import CARD, HOST, host_serving


@pytest.fixture
async def session():
    return WizardSession()


async def bootstrap(session: WizardSession) -> WizardSession:
    """A minimal but valid graph to build on."""
    await session.add_domain("support", "Customer Support", ("ticket", "sla"))
    await session.add_skill_provider("skill.ticket_search", "ticket_search")
    await session.add_skill_provider("skill.summarize", "summarize")
    await session.add_capability(
        "ticket_lookup",
        domain="support",
        title="Look up a ticket",
        shape="chain",
        providers=["skill.ticket_search", "skill.summarize"],
        triggers=["look up a ticket", "find a ticket"],
        aliases=["ticket search"],
    )
    return session


async def test_build_a_graph_from_scratch(session):
    await bootstrap(session)

    graph = session.graph()

    assert set(graph.capabilities) == {"ticket_lookup"}
    assert set(graph.domains) == {"support"}
    assert graph.capability("ticket_lookup").shape == "chain"
    assert session.dirty


async def test_duplicate_trigger_is_rejected(session):
    await bootstrap(session)

    outcome = await session.add_capability(
        "other_thing", domain="support", title="Other", shape="chain",
        providers=["skill.summarize"], triggers=["look up a ticket"],
    )

    assert not outcome.ok
    assert "ticket_lookup" in outcome.message
    assert len(session.document.capabilities) == 1


async def test_malformed_shape_is_rejected(session):
    await bootstrap(session)

    single_branch = await session.add_capability(
        "thin_diamond", domain="support", title="Thin", shape="diamond",
        providers=["skill.summarize"], triggers=["fan this out"],
        merge_provider="skill.summarize",
    )
    no_merge = await session.add_capability(
        "no_merge", domain="support", title="No merge", shape="diamond",
        providers=["skill.summarize", "skill.ticket_search"],
        triggers=["fan this out"],
    )

    assert not single_branch.ok and "at least 2" in single_branch.message
    assert not no_merge.ok and "merge_provider" in no_merge.message
    assert len(session.document.capabilities) == 1


async def test_router_without_always_branch_is_rejected(session):
    await bootstrap(session)

    outcome = await session.add_capability(
        "route_it", domain="support", title="Route", shape="router",
        triggers=["route this request"],
        branches=[
            Branch(name="a", predicate="critical_severity",
                   providers=("skill.summarize",)),
            Branch(name="b", predicate="critical_severity",
                   providers=("skill.summarize",)),
        ],
    )

    assert not outcome.ok
    assert "always" in outcome.message


async def test_warning_requires_confirmation_then_accepts(session):
    await bootstrap(session)

    held = await session.add_capability(
        "sweep_it", domain="support", title="Sweep", shape="cycle",
        providers=["skill.ticket_search"], triggers=["sweep the tickets"],
        aliases=["ticket sweep"],
        cycle=CycleConfig(max_iterations=5, cost_budget=1),
    )

    assert not held.ok
    assert held.needs_confirmation
    assert any(f.code == "cycle_budget_too_small" for f in held.findings)
    assert len(session.document.capabilities) == 1

    accepted = await session.add_capability(
        "sweep_it", domain="support", title="Sweep", shape="cycle",
        providers=["skill.ticket_search"], triggers=["sweep the tickets"],
        aliases=["ticket sweep"],
        cycle=CycleConfig(max_iterations=5, cost_budget=1),
        confirm_warnings=True,
    )

    assert accepted.ok
    assert len(session.document.capabilities) == 2


async def test_failed_mutation_rolls_back(session):
    await bootstrap(session)
    before = session.document

    await session.add_capability(
        "broken", domain="nonexistent_domain", title="Broken", shape="chain",
        providers=["skill.summarize"], triggers=["do something broken"],
    )

    assert session.document is before, "a refused mutation must change nothing"


async def test_orphan_provider_does_not_block_authoring(session):
    """A provider is always an orphan until a capability references it."""
    await session.add_domain("support", "Support")

    outcome = await session.add_skill_provider("skill.solo", "solo")

    assert outcome.ok, "the confirmation gate must not fire on a transient state"
    report = await session.lint()
    assert any(f.code == "orphan_provider" for f in report.warnings), (
        "lint should still report it"
    )


async def test_save_and_reload(session, tmp_path):
    await bootstrap(session)

    path = session.save(tmp_path / "graph.yaml")

    assert not session.dirty
    reloaded = load_registry_file(path)
    assert reloaded.lexicon() == session.graph().lexicon()


async def test_lint_command_reports_findings(session):
    await bootstrap(session)
    await session.add_skill_provider("skill.unused", "unused")

    report = await session.lint()

    assert any(f.code == "orphan_provider" for f in report.warnings)


async def test_lint_on_a_structurally_broken_document():
    """A half-built graph must report, not raise."""
    session = WizardSession()
    await session.add_domain("d", "D")

    report = await session.lint()

    assert report.ok or report.errors  # either way, it returned a report


# ── Discovery through the wizard ───────────────────────────────────────────


async def test_add_agent_via_discovery():
    http, _ = host_serving(CARD)
    async with http:
        session = WizardSession(http=http)
        await session.add_domain("finance", "Finance")

        proposal = await session.discover(HOST)
        outcome = await session.accept_proposal(proposal)

    assert outcome.ok
    assert "a2a.zephyr_invoicing" in {p.id for p in session.document.providers}
    assert "look up an invoice" in proposal.suggested_triggers


async def test_untrusted_card_requires_confirmation():
    http, _ = host_serving({**CARD, "url": "https://elsewhere.example/a2a"})
    async with http:
        session = WizardSession(http=http)
        proposal = await session.discover(HOST)

        refused = await session.accept_proposal(proposal)
        accepted = await session.accept_proposal(proposal, confirm_untrusted=True)

    assert not refused.ok and refused.needs_confirmation
    assert refused.findings, "the operator must be shown why"
    assert accepted.ok


async def test_discovery_respects_approved_scopes():
    http, _ = host_serving(CARD)
    async with http:
        session = WizardSession(http=http, approved_scopes=set())
        proposal = await session.discover(HOST)

    assert proposal.provider.required_scopes == ()
    assert proposal.dropped_scopes == ("invoices:read",)
    assert not proposal.trusted


async def test_discovery_without_an_http_client_is_a_clear_error(session):
    from graph_router.discovery import DiscoveryError

    with pytest.raises(DiscoveryError, match="no HTTP client"):
        await session.discover(HOST)


# ── The interactive shell ──────────────────────────────────────────────────


async def drive(session: WizardSession, script: list[str]) -> list[str]:
    output: list[str] = []
    answers = iter(script)
    await run_wizard(
        session, prompt=lambda _p: next(answers), echo=output.append
    )
    return output


async def test_scripted_shell_builds_the_same_graph(session):
    await drive(
        session,
        [
            "domain support Customer Support",
            "skill skill.ticket_search ticket_search Helpdesk search",
            "capability",
            "ticket_lookup", "support", "Look up a ticket", "chain",
            "look up a ticket, find a ticket",
            "skill.ticket_search",
            "Find a ticket and summarise it",
            "quit",
        ],
    )

    graph = session.graph()
    assert set(graph.capabilities) == {"ticket_lookup"}
    assert graph.capability("ticket_lookup").triggers == (
        "look up a ticket",
        "find a ticket",
    )


async def test_unknown_command_does_not_exit(session):
    output = await drive(session, ["floop", "domain d D", "quit"])

    assert any("unknown command" in line for line in output)
    assert set(session.document.domains[0].id) == set("d")


async def test_shell_reports_a_bad_domain_command(session):
    output = await drive(session, ["domain", "quit"])

    assert any("usage: domain" in line for line in output)


async def test_shell_discovery_flow():
    http, _ = host_serving(CARD)
    async with http:
        session = WizardSession(http=http)
        output = await drive(
            session, ["discover " + HOST, "y", "quit"]
        )

    assert any("Zephyr Invoicing" in line for line in output)
    assert "a2a.zephyr_invoicing" in {p.id for p in session.document.providers}


async def test_shell_declining_a_discovered_agent_adds_nothing():
    http, _ = host_serving(CARD)
    async with http:
        session = WizardSession(http=http)
        await drive(session, ["discover " + HOST, "n", "quit"])

    assert session.document.providers == ()


async def test_shell_save_writes_a_loadable_file(session, tmp_path):
    path = tmp_path / "out.yaml"
    await bootstrap(session)

    output = await drive(session, [f"save {path}", "quit"])

    assert any("wrote" in line for line in output)
    assert load_registry_file(path).capabilities


# ── End to end ─────────────────────────────────────────────────────────────


async def test_wizard_output_is_routable_end_to_end(session, tmp_path):
    """A graph built entirely through the wizard must actually route and run."""
    from graph_router.intent import IntentRouter
    from graph_router.orchestrator import Orchestrator
    from graph_router.skills import SkillRegistry

    await bootstrap(session)
    path = session.save(tmp_path / "built.yaml")

    graph = load_registry_file(path)
    orchestrator = Orchestrator(
        graph=graph, router=IntentRouter(graph), skills=SkillRegistry()
    )

    result = await orchestrator.run("look up a ticket for northwind")

    assert result.capability_id == "ticket_lookup"
    assert result.status == "ok"
    assert [e.provider_id for e in result.ledger] == [
        "skill.ticket_search",
        "skill.summarize",
    ]


async def test_shell_builds_a_router_capability(session):
    await session.add_domain("support", "Support")
    await session.add_skill_provider("skill.page", "notify_slack")
    await session.add_skill_provider("skill.queue", "ticket_search")

    await drive(
        session,
        [
            "capability",
            "incident_route", "support", "Route an incident", "router",
            "route this incident, dispatch the incident",
            "critical", "critical_severity", "skill.page",
            "standard", "always", "skill.queue",
            "",                       # finish branches
            "Send critical incidents to the pager",
            "quit",
        ],
    )

    capability = session.graph().capability("incident_route")
    assert capability.shape == "router"
    assert [b.name for b in capability.branches] == ["critical", "standard"]
    assert capability.branches[-1].predicate == "always"


async def test_shell_builds_a_cycle_capability(session):
    await session.add_domain("eng", "Engineering")
    await session.add_skill_provider("skill.repo_scan", "repo_scan")

    await drive(
        session,
        [
            "capability",
            "sweep_repo", "eng", "Sweep the repo", "cycle",
            "sweep the repository, repository sweep",
            "skill.repo_scan",
            "4",      # max iterations
            "20",     # cost budget
            "Iteratively scan the repository",
            "quit",
        ],
    )

    capability = session.graph().capability("sweep_repo")
    assert capability.shape == "cycle"
    assert capability.cycle.max_iterations == 4
    assert capability.cycle.cost_budget == 20


async def test_shell_rejects_an_unknown_shape(session):
    output = await drive(
        session,
        ["capability", "thing", "d", "Thing", "trapezoid", "quit"],
    )

    assert any("shape must be one of" in line for line in output)
    assert session.document.capabilities == ()


async def test_shell_rejects_a_capability_with_no_triggers(session):
    output = await drive(
        session,
        ["capability", "thing", "d", "Thing", "chain", "  ,  ", "quit"],
    )

    assert any("unroutable" in line for line in output)
    assert session.document.capabilities == ()


async def test_shell_confirmation_accepts_a_warned_capability(session):
    await session.add_domain("eng", "Engineering")
    await session.add_skill_provider("skill.repo_scan", "repo_scan")

    await drive(
        session,
        [
            "capability",
            "sweep_repo", "eng", "Sweep the repo", "cycle",
            "sweep the repository, repository sweep",
            "skill.repo_scan",
            "5", "1",                 # a budget too small to fund two rounds
            "Iteratively scan",
            "y",                      # accept despite the warning
            "quit",
        ],
    )

    assert "sweep_repo" in {c.id for c in session.document.capabilities}


async def test_shell_show_and_lint_and_help(session):
    await bootstrap(session)

    output = await drive(session, ["help", "show", "lint", "quit"])

    text = "\n".join(output)
    assert "commands:" in text
    assert "ticket_lookup" in text
    assert "lint clean" in text


async def test_shell_reports_an_unparseable_line(session):
    output = await drive(session, ['domain "unclosed', "quit"])

    assert any("could not parse" in line for line in output)


async def test_shell_save_without_a_path_is_reported(session):
    output = await drive(session, ["save", "quit"])

    assert any("usage: save" in line for line in output)
