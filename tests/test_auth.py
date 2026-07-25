"""OAuth token acquisition — spec: a2a-oauth-transport."""

from __future__ import annotations

import pytest

from graph_router.auth import (
    CLIENT_CREDENTIALS,
    TOKEN_EXCHANGE,
    OAuthTokenProvider,
)
from graph_router.errors import AuthError, ScopeError
from graph_router.mocks import (
    DEFAULT_TOKEN_ENDPOINT,
    MockAuthorizationServer,
    MockCloud,
    decode_token,
    user_subject_token,
)
from graph_router.models import A2AProvider

PROVIDER = A2AProvider(
    id="a2a.billing",
    name="Billing Agent",
    vendor="Stripe",
    endpoint="https://agents.stripe.example/a2a",
    token_audience="https://agents.stripe.example",
    required_scopes=("invoices:read", "charges:read"),
    client_id="lumen-orchestrator",
    client_secret_env="STRIPE_CLIENT_SECRET",
)

SECRETS = {"STRIPE_CLIENT_SECRET": "shhh"}


def build_provider(cloud: MockCloud, **kwargs) -> OAuthTokenProvider:
    return OAuthTokenProvider(
        token_endpoint=cloud.token_endpoint,
        http=cloud.client(),
        secret_resolver=SECRETS.get,
        backoff_base=0.0,
        **kwargs,
    )


async def test_client_credentials_grant_shape(cloud):
    tokens = build_provider(cloud)

    token = await tokens.token_for(PROVIDER)

    request = cloud.authorization_server.requests[-1]
    assert request.grant_type == CLIENT_CREDENTIALS
    assert request.form["audience"] == PROVIDER.token_audience
    assert request.scopes == set(PROVIDER.required_scopes)
    assert "subject_token" not in request.form
    assert token.grant_type == CLIENT_CREDENTIALS


async def test_token_exchange_grant_shape(cloud):
    tokens = build_provider(cloud)
    subject_token = user_subject_token("priya")

    token = await tokens.token_for(PROVIDER, subject_token)

    request = cloud.authorization_server.requests[-1]
    assert request.grant_type == TOKEN_EXCHANGE
    assert request.form["subject_token"] == subject_token
    assert request.form["subject_token_type"].endswith("access_token")
    # The issued token must act for the human, not the service account.
    assert token.subject == "priya"
    assert decode_token(token.value)["act"]["sub"] == PROVIDER.client_id


async def test_token_cache_hit_avoids_network(cloud):
    tokens = build_provider(cloud)

    first = await tokens.token_for(PROVIDER, user_subject_token("priya"))
    second = await tokens.token_for(PROVIDER, user_subject_token("priya"))

    assert first.value == second.value
    assert cloud.authorization_server.call_count == 1

    # A different end user must never reuse the first user's token.
    third = await tokens.token_for(PROVIDER, user_subject_token("sam"))
    assert cloud.authorization_server.call_count == 2
    assert third.value != first.value


async def test_token_refreshed_within_skew(cloud):
    cloud.authorization_server = MockAuthorizationServer(ttl=30.0)
    tokens = build_provider(cloud, refresh_skew=60.0)

    await tokens.token_for(PROVIDER)
    await tokens.token_for(PROVIDER)

    assert cloud.authorization_server.call_count == 2, (
        "a token expiring inside the refresh skew must not be reused"
    )


async def test_insufficient_scope_blocks_dispatch(cloud):
    cloud.authorization_server = MockAuthorizationServer(
        scope_policy=lambda requested: requested - {"charges:read"}
    )
    tokens = build_provider(cloud)

    with pytest.raises(ScopeError) as excinfo:
        await tokens.token_for(PROVIDER)

    assert "charges:read" in str(excinfo.value)
    assert excinfo.value.missing == frozenset({"charges:read"})


async def test_token_endpoint_retries_transient_failures(cloud):
    cloud.authorization_server = MockAuthorizationServer(
        status_sequence=[503, 503, 200]
    )
    tokens = build_provider(cloud, max_attempts=3)

    token = await tokens.token_for(PROVIDER)

    assert token.value
    assert cloud.authorization_server.call_count == 3


async def test_token_endpoint_does_not_retry_client_errors(cloud):
    cloud.authorization_server = MockAuthorizationServer(status_sequence=[400])
    tokens = build_provider(cloud, max_attempts=3)

    with pytest.raises(AuthError, match="invalid_client"):
        await tokens.token_for(PROVIDER)

    assert cloud.authorization_server.call_count == 1, (
        "a misconfigured client must not hammer the authorization server"
    )


async def test_exhausted_retries_raise_auth_error(cloud):
    cloud.authorization_server = MockAuthorizationServer(
        status_sequence=[503, 503, 503]
    )
    tokens = build_provider(cloud, max_attempts=3)

    with pytest.raises(AuthError, match="after 3 attempts"):
        await tokens.token_for(PROVIDER)


async def test_missing_client_secret_is_a_clear_error(cloud):
    tokens = OAuthTokenProvider(
        token_endpoint=cloud.token_endpoint,
        http=cloud.client(),
        secret_resolver=lambda _name: None,
    )

    with pytest.raises(AuthError, match="STRIPE_CLIENT_SECRET"):
        await tokens.token_for(PROVIDER)

    assert cloud.authorization_server.call_count == 0


async def test_token_repr_redacts_the_value(cloud):
    tokens = build_provider(cloud)

    token = await tokens.token_for(PROVIDER)

    assert token.value not in repr(token)
    assert token.value not in str(token)
    assert "redacted" in repr(token)
    # The safe facts are still there — that is the point of recording them.
    assert PROVIDER.token_audience in repr(token)


async def test_invalidate_forces_a_fresh_mint(cloud):
    tokens = build_provider(cloud)

    await tokens.token_for(PROVIDER)
    tokens.invalidate(PROVIDER)
    await tokens.token_for(PROVIDER)

    assert cloud.authorization_server.call_count == 2


def test_default_token_endpoint_is_the_mock_idp():
    assert MockCloud().token_endpoint == DEFAULT_TOKEN_ENDPOINT
