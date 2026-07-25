"""In-process mock authorization server and mock A2A agents.

These are wired through `httpx.MockTransport`, so the suite is hermetic: no
sockets are bound, nothing races on a port, and the same `A2AClient` code runs
against these mocks as would run against a real deployment.

Tokens minted here are unsigned base64 JSON. That is deliberate and in scope:
this package is an OAuth *client*, and its job is to obtain, scope-check, cache
and attach tokens. Signature verification belongs to the resource server, which
is exactly what these mocks stand in for.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx

from .auth import CLIENT_CREDENTIALS, TOKEN_EXCHANGE

DEFAULT_TOKEN_ENDPOINT = "https://idp.lumen.example/oauth2/token"


def encode_token(claims: dict[str, Any]) -> str:
    raw = json.dumps(claims, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_token(value: str) -> dict[str, Any]:
    padded = value + "=" * (-len(value) % 4)
    return json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))


@dataclass
class TokenRequest:
    """One recorded call to the mock authorization server."""

    form: dict[str, str]

    @property
    def grant_type(self) -> str:
        return self.form.get("grant_type", "")

    @property
    def scopes(self) -> set[str]:
        return set(self.form.get("scope", "").split())


class MockAuthorizationServer:
    """A minimal RFC 6749 / RFC 8693 token endpoint.

    `scope_policy` lets a test simulate an authorization server that grants less
    than was asked for, which is the interesting failure: the orchestrator must
    refuse to dispatch rather than send an under-scoped token.
    """

    def __init__(
        self,
        *,
        ttl: float = 3600.0,
        scope_policy: Callable[[set[str]], set[str]] | None = None,
        status_sequence: list[int] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.requests: list[TokenRequest] = []
        self._ttl = ttl
        self._scope_policy = scope_policy or (lambda requested: requested)
        self._statuses: Iterator[int] | None = (
            iter(status_sequence) if status_sequence else None
        )
        self._clock = clock

    @property
    def call_count(self) -> int:
        return len(self.requests)

    def handle(self, request: httpx.Request) -> httpx.Response:
        form = dict(httpx.QueryParams(request.content.decode("utf-8")))
        self.requests.append(TokenRequest(form=form))

        status = next(self._statuses, 200) if self._statuses else 200
        if status >= 500:
            return httpx.Response(status, json={"error": "temporarily_unavailable"})
        if status >= 400:
            return httpx.Response(status, json={"error": "invalid_client"})

        grant_type = form.get("grant_type", "")
        if grant_type not in (CLIENT_CREDENTIALS, TOKEN_EXCHANGE):
            return httpx.Response(400, json={"error": "unsupported_grant_type"})

        requested = set(form.get("scope", "").split())
        granted = self._scope_policy(requested)

        # Under token exchange the issued token acts *for* the end user; the
        # orchestrator itself becomes the actor. That distinction is what lets
        # the remote agent authorize the human rather than the service account.
        subject = None
        actor = form.get("client_id")
        if grant_type == TOKEN_EXCHANGE:
            subject = decode_token(form["subject_token"]).get("sub", "unknown-user")

        claims = {
            "aud": form.get("audience"),
            "scope": " ".join(sorted(granted)),
            "sub": subject or actor,
            "act": {"sub": actor},
            "exp": self._clock() + self._ttl,
        }
        return httpx.Response(
            200,
            json={
                "access_token": encode_token(claims),
                "token_type": "Bearer",
                "expires_in": int(self._ttl),
                "scope": " ".join(sorted(granted)),
                "sub": claims["sub"],
            },
        )


@dataclass
class RecordedCall:
    """One inbound request a mock agent saw."""

    authorization: str
    body: dict[str, Any]

    @property
    def token_claims(self) -> dict[str, Any]:
        return decode_token(self.authorization.removeprefix("Bearer "))

    @property
    def subject(self) -> str | None:
        return self.token_claims.get("sub")

    @property
    def scopes(self) -> set[str]:
        return set(str(self.token_claims.get("scope", "")).split())


class MockA2AAgent:
    """A remote agent that speaks just enough JSON-RPC 2.0 to be honest.

    `status_sequence` drives failure scenarios (e.g. `[401, 200]` for a token
    that was rotated out from under us).
    """

    def __init__(
        self,
        agent_id: str,
        *,
        result: dict[str, Any] | None = None,
        responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        status_sequence: list[int] | None = None,
        required_scopes: set[str] | None = None,
    ) -> None:
        self.agent_id = agent_id
        self.calls: list[RecordedCall] = []
        self._result = result if result is not None else {"agent": agent_id, "ok": True}
        self._responder = responder
        self._statuses: Iterator[int] | None = (
            iter(status_sequence) if status_sequence else None
        )
        self._required_scopes = required_scopes or set()

    @property
    def call_count(self) -> int:
        return len(self.calls)

    def handle(self, request: httpx.Request) -> httpx.Response:
        authorization = request.headers.get("Authorization", "")
        body = json.loads(request.content or b"{}")
        self.calls.append(RecordedCall(authorization=authorization, body=body))

        status = next(self._statuses, 200) if self._statuses else 200
        if status != 200:
            return httpx.Response(status, json={"error": "unauthorized"})

        if not authorization.startswith("Bearer "):
            return httpx.Response(401, json={"error": "missing_token"})

        claims = decode_token(authorization.removeprefix("Bearer "))
        if not self._required_scopes <= set(str(claims.get("scope", "")).split()):
            return httpx.Response(403, json={"error": "insufficient_scope"})

        params = body.get("params", {})
        result = self._responder(params) if self._responder else dict(self._result)
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": result}
        )


@dataclass
class MockCloud:
    """Routes outbound httpx traffic to the mock IdP or a mock agent by URL.

    Anything unrecognised returns 404 rather than silently succeeding, so a
    typo'd endpoint in the registry fails loudly in tests.
    """

    authorization_server: MockAuthorizationServer = field(
        default_factory=MockAuthorizationServer
    )
    agents: dict[str, MockA2AAgent] = field(default_factory=dict)
    token_endpoint: str = DEFAULT_TOKEN_ENDPOINT

    def add_agent(self, endpoint: str, agent: MockA2AAgent) -> MockA2AAgent:
        self.agents[endpoint] = agent
        return agent

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == self.token_endpoint:
            return self.authorization_server.handle(request)
        agent = self.agents.get(url)
        if agent is not None:
            return agent.handle(request)
        return httpx.Response(404, json={"error": "no_such_endpoint", "url": url})

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))


def user_subject_token(subject: str, *, email: str | None = None) -> str:
    """A stand-in for the end-user access token the front door would present."""
    return encode_token(
        {"sub": subject, "email": email or f"{subject}@lumenlabs.example"}
    )
