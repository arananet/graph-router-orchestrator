"""End-to-end runs against the Lumen Labs seed — spec: graph-orchestrator-shapes.

Full stack: deterministic routing, the four shapes, the mock IdP and the mock
vendor agents. Nothing is stubbed except the vendors themselves.
"""

from __future__ import annotations

import pytest

from graph_router.app import build_demo_orchestrator
from graph_router.mocks import MockAuthorizationServer, user_subject_token
from graph_router.models import A2AProvider


@pytest.fixture
async def deployment():
    built = build_demo_orchestrator()
    yield built
    await built.aclose()


SUBJECT = user_subject_token("priya")


@pytest.mark.parametrize(
    ("request_text", "capability_id", "shape", "status"),
    [
        ("pipeline review for this week", "pipeline_review", "chain", "ok"),
        ("qualify this lead from acme", "lead_qualification", "diamond", "ok"),
        ("triage this ticket from globex", "ticket_triage", "router", "ok"),
        ("run a security sweep of the codebase", "security_sweep", "cycle", "converged"),
    ],
)
async def test_end_to_end_run_all_shapes(
    deployment, request_text, capability_id, shape, status
):
    result = await deployment.orchestrator.run(request_text, subject_token=SUBJECT)

    assert result.status == status
    assert result.capability_id == capability_id
    assert result.route.outcome == "resolved"
    assert result.ledger, "every run must leave an audit trail"
    assert {e.shape for e in result.ledger} == {shape}
    assert result.outputs


async def test_ledger_records_grant_type_for_a2a_only(deployment):
    result = await deployment.orchestrator.run(
        "qualify this lead from acme", subject_token=SUBJECT
    )

    by_id = {e.provider_id: e for e in result.ledger}
    external = by_id["a2a.enrichment"]
    local = by_id["skill.crm_lookup"]

    assert external.provider_kind == "a2a"
    assert external.grant_type.endswith("token-exchange")
    assert set(external.granted_scopes) == {"leads:read", "enrich:write"}

    assert local.provider_kind == "skill"
    assert local.grant_type is None
    assert local.granted_scopes == ()


async def test_end_to_end_authorized_a2a_call_carries_end_user_identity(deployment):
    await deployment.orchestrator.run(
        "qualify this lead from acme", subject_token=user_subject_token("dani")
    )

    agent = deployment.cloud.agents["https://agents.northbeam.example/a2a"]
    assert agent.call_count == 1
    assert agent.calls[0].subject == "dani", (
        "the vendor must see the employee, not just the service account"
    )


async def test_without_a_subject_token_the_call_uses_client_credentials(deployment):
    result = await deployment.orchestrator.run("qualify this lead from acme")

    entry = next(e for e in result.ledger if e.provider_id == "a2a.enrichment")
    assert entry.grant_type == "client_credentials"

    agent = deployment.cloud.agents["https://agents.northbeam.example/a2a"]
    assert agent.calls[0].subject == "lumen-orchestrator"


async def test_dependencies_run_before_their_dependants(deployment):
    result = await deployment.orchestrator.run(
        "are we ready to ship the new dashboard", subject_token=SUBJECT
    )

    capability_order = []
    for entry in result.ledger:
        if entry.capability_id not in capability_order:
            capability_order.append(entry.capability_id)

    assert capability_order == ["dependency_audit", "release_readiness"]
    assert result.capability_id == "release_readiness"
    assert result.status == "ok"


async def test_clarification_invokes_nothing(deployment):
    result = await deployment.orchestrator.run("do the needful", subject_token=SUBJECT)

    assert result.status == "clarify"
    assert result.ledger == ()
    assert result.route.question
    assert deployment.cloud.authorization_server.call_count == 0, (
        "an unresolved request must not even mint a token"
    )


async def test_router_branches_on_severity(deployment):
    critical = await deployment.orchestrator.run(
        "triage this ticket from northwind",
        payload={"severity": "sev1"},
        subject_token=SUBJECT,
    )
    routine = await deployment.orchestrator.run(
        "triage this ticket from globex", subject_token=SUBJECT
    )

    assert {e.provider_id for e in critical.ledger} == {
        "a2a.helpdesk", "skill.notify_slack"
    }
    assert {e.provider_id for e in routine.ledger} == {"a2a.helpdesk"}


async def test_scope_failure_degrades_the_branch_not_the_run():
    """An under-scoped vendor must not take down the whole capability.

    The diamond loses one branch and reports `partial` — which is the honest
    answer, and far more useful than a 500.
    """
    from graph_router.mocks import MockCloud

    cloud = MockCloud(
        authorization_server=MockAuthorizationServer(
            scope_policy=lambda requested: requested - {"enrich:write"}
        )
    )
    deployment = build_demo_orchestrator(cloud=cloud)
    try:
        result = await deployment.orchestrator.run("qualify this lead from acme")
    finally:
        await deployment.aclose()

    assert result.status == "partial"
    entry = next(e for e in result.ledger if e.provider_id == "a2a.enrichment")
    assert entry.outcome == "error"
    assert "enrich:write" in entry.detail if entry.detail else True

    agent = cloud.agents["https://agents.northbeam.example/a2a"]
    assert agent.call_count == 0, "an under-scoped token must never be sent"

    # The rest of the diamond still produced an answer.
    assert result.outputs
    assert {e.provider_id for e in result.ledger if e.outcome == "ok"} >= {
        "skill.crm_lookup", "skill.usage_metrics", "skill.summarize"
    }


async def test_tokens_are_cached_across_a_run(deployment):
    """A cycle calling the same vendor four times must not mint four tokens."""
    await deployment.orchestrator.run(
        "run a security sweep of the codebase", subject_token=SUBJECT
    )

    audit_agent = deployment.cloud.agents["https://agents.sentinel.example/a2a"]
    assert audit_agent.call_count >= 2
    assert deployment.cloud.authorization_server.call_count == 1


async def test_no_token_value_leaks_into_the_result(deployment):
    result = await deployment.orchestrator.run(
        "qualify this lead from acme", subject_token=SUBJECT
    )

    agent = deployment.cloud.agents["https://agents.northbeam.example/a2a"]
    token_value = agent.calls[0].authorization.removeprefix("Bearer ")

    serialised = result.model_dump_json()
    assert token_value not in serialised
    assert SUBJECT not in serialised


async def test_every_seed_capability_executes(deployment):
    """Smoke-run one request per capability: no capability may be unreachable
    or blow up on its own seed data."""
    graph = deployment.graph
    failures = []
    for capability_id, capability in graph.capabilities.items():
        trigger = capability.triggers[0]
        result = await deployment.orchestrator.run(trigger, subject_token=SUBJECT)
        if result.capability_id != capability_id:
            failures.append((capability_id, "routed to", result.capability_id))
        elif result.status in {"failed", "clarify"}:
            failures.append((capability_id, "status", result.status))

    assert failures == []


async def test_missing_a2a_client_is_reported_not_crashed(seed_graph):
    """A capability that needs an external agent, with no client configured,
    fails that step cleanly rather than raising out of the run."""
    from graph_router.intent import IntentRouter
    from graph_router.orchestrator import Orchestrator

    orchestrator = Orchestrator(
        graph=seed_graph, router=IntentRouter(seed_graph), a2a_client=None
    )

    result = await orchestrator.run("qualify this lead from acme")

    assert result.status == "partial"
    entry = next(e for e in result.ledger if e.provider_id == "a2a.enrichment")
    assert entry.outcome == "error"


def test_demo_deployment_registers_every_external_agent(seed_graph):
    deployment = build_demo_orchestrator()
    external = {
        p.endpoint
        for p in seed_graph.providers.values()
        if isinstance(p, A2AProvider)
    }

    assert set(deployment.cloud.agents) == external
