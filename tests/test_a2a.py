"""A2A dispatch over authorized HTTP — spec: a2a-oauth-transport."""

from __future__ import annotations

import logging

import pytest

from graph_router.a2a import A2AClient
from graph_router.auth import TOKEN_EXCHANGE, OAuthTokenProvider
from graph_router.errors import AuthError, ScopeError, TransportError
from graph_router.mocks import MockA2AAgent, MockAuthorizationServer, user_subject_token
from graph_router.models import TaskEnvelope

from .test_auth import PROVIDER, SECRETS


def build_client(cloud, agent: MockA2AAgent) -> A2AClient:
    cloud.add_agent(PROVIDER.endpoint, agent)
    http = cloud.client()
    return A2AClient(
        http=http,
        tokens=OAuthTokenProvider(
            token_endpoint=cloud.token_endpoint,
            http=http,
            secret_resolver=SECRETS.get,
            backoff_base=0.0,
        ),
    )


def envelope(**overrides) -> TaskEnvelope:
    defaults = {
        "correlation_id": "corr-1",
        "capability_id": "invoice_reconciliation",
        "request": "reconcile invoices against stripe",
        "payload": {"account": "acme"},
        "upstream": {},
    }
    defaults.update(overrides)
    return TaskEnvelope(**defaults)


async def test_dispatch_sends_bearer_and_jsonrpc(cloud):
    agent = MockA2AAgent("billing", result={"invoices": 3})
    client = build_client(cloud, agent)

    response = await client.send(PROVIDER, envelope())

    assert response.output == {"invoices": 3}
    assert response.correlation_id == "corr-1"

    call = agent.calls[0]
    assert call.authorization.startswith("Bearer ")
    assert call.body["jsonrpc"] == "2.0"
    assert call.body["method"] == "message/send"
    assert call.body["id"] == "corr-1"
    assert call.body["params"]["message"]["parts"][0]["text"] == (
        "reconcile invoices against stripe"
    )
    assert call.body["params"]["metadata"]["capabilityId"] == "invoice_reconciliation"


async def test_dispatch_propagates_end_user_identity(cloud):
    agent = MockA2AAgent("billing")
    client = build_client(cloud, agent)

    response = await client.send(
        PROVIDER, envelope(), subject_token=user_subject_token("dani")
    )

    assert response.grant_type == TOKEN_EXCHANGE
    # The vendor sees which employee this was for, not just the service account.
    assert agent.calls[0].subject == "dani"
    assert agent.calls[0].scopes == set(PROVIDER.required_scopes)


async def test_401_triggers_single_reauth(cloud):
    agent = MockA2AAgent("billing", status_sequence=[401, 200])
    client = build_client(cloud, agent)

    response = await client.send(PROVIDER, envelope())

    assert response.output
    assert agent.call_count == 2
    assert cloud.authorization_server.call_count == 2, (
        "the rejected token must be invalidated and re-minted"
    )


async def test_repeated_401_raises_auth_error(cloud):
    agent = MockA2AAgent("billing", status_sequence=[401, 401])
    client = build_client(cloud, agent)

    with pytest.raises(AuthError, match="freshly minted token"):
        await client.send(PROVIDER, envelope())

    assert agent.call_count == 2, "we must not retry a second time"


async def test_insufficient_scope_blocks_before_the_agent_is_called(cloud):
    cloud.authorization_server = MockAuthorizationServer(
        scope_policy=lambda requested: requested - {"charges:read"}
    )
    agent = MockA2AAgent("billing")
    client = build_client(cloud, agent)

    with pytest.raises(ScopeError):
        await client.send(PROVIDER, envelope())

    assert agent.call_count == 0, "an under-scoped token must never be sent"


async def test_correlation_id_mismatch_is_rejected(cloud):
    class WrongIdAgent(MockA2AAgent):
        def handle(self, request):
            response = super().handle(request)
            return type(response)(
                200, json={"jsonrpc": "2.0", "id": "somebody-elses-id", "result": {}}
            )

    client = build_client(cloud, WrongIdAgent("billing"))

    with pytest.raises(TransportError, match="correlation id"):
        await client.send(PROVIDER, envelope())


async def test_jsonrpc_error_becomes_transport_error(cloud):
    import httpx

    class ErroringAgent(MockA2AAgent):
        def handle(self, request):
            super().handle(request)
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": "corr-1",
                    "error": {"code": -32000, "message": "upstream unavailable"},
                },
            )

    client = build_client(cloud, ErroringAgent("billing"))

    with pytest.raises(TransportError, match="upstream unavailable"):
        await client.send(PROVIDER, envelope())


async def test_unknown_endpoint_fails_loudly(cloud):
    client = build_client(cloud, MockA2AAgent("billing"))
    stray = PROVIDER.model_copy(update={"endpoint": "https://typo.example/a2a"})

    with pytest.raises(TransportError, match="HTTP 404"):
        await client.send(stray, envelope())


async def test_token_never_appears_in_response_or_logs(cloud, caplog):
    agent = MockA2AAgent("billing")
    client = build_client(cloud, agent)

    with caplog.at_level(logging.DEBUG):
        response = await client.send(
            PROVIDER, envelope(), subject_token=user_subject_token("priya")
        )

    token_value = agent.calls[0].authorization.removeprefix("Bearer ")
    assert token_value

    serialised = repr(response)
    assert token_value not in serialised
    assert token_value not in caplog.text
    # The auditable facts survive; only the credential is withheld.
    assert response.grant_type == TOKEN_EXCHANGE
    assert set(response.granted_scopes) == set(PROVIDER.required_scopes)
