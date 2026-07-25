"""A2A client — dispatching a task to a remote agent over authorized HTTP.

The wire format is JSON-RPC 2.0 `message/send`, which is what the A2A protocol
specifies. Every request carries a bearer token obtained from `auth`, and a
correlation id that round-trips so a response can always be tied back to the
step that caused it.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

import httpx

from .auth import OAuthTokenProvider
from .errors import AuthError, TransportError
from .models import A2AProvider, TaskEnvelope

logger = logging.getLogger(__name__)

JSONRPC_VERSION = "2.0"
METHOD_MESSAGE_SEND = "message/send"


@dataclass(frozen=True)
class AgentResponse:
    """What a remote agent returned, plus how the call was authorized."""

    output: dict
    grant_type: str
    granted_scopes: tuple[str, ...]
    correlation_id: str


class A2AClient:
    """Sends task envelopes to remote agents, authorized per provider."""

    def __init__(self, *, http: httpx.AsyncClient, tokens: OAuthTokenProvider) -> None:
        self._http = http
        self._tokens = tokens

    async def send(
        self,
        provider: A2AProvider,
        envelope: TaskEnvelope,
        *,
        subject_token: str | None = None,
        timeout: float | None = None,
    ) -> AgentResponse:
        """Dispatch one task to `provider`.

        A 401 is retried exactly once with a freshly minted token, since the
        common cause is a token revoked or rotated mid-flight. A second 401 is
        a real authorization failure and is raised.
        """
        token = await self._tokens.token_for(provider, subject_token)
        response = await self._post(provider, envelope, token.value, timeout)

        if response.status_code == 401:
            logger.info(
                "agent %s rejected the token; re-authenticating once", provider.id
            )
            self._tokens.invalidate(provider, subject_token)
            token = await self._tokens.token_for(provider, subject_token)
            response = await self._post(provider, envelope, token.value, timeout)
            if response.status_code == 401:
                raise AuthError(
                    f"agent {provider.id!r} rejected a freshly minted token "
                    f"(audience {provider.token_audience!r}, scopes "
                    f"{sorted(token.scopes)})"
                )

        if response.status_code >= 400:
            raise TransportError(
                f"agent {provider.id!r} returned HTTP {response.status_code}"
            )

        return AgentResponse(
            output=_unwrap(provider, envelope.correlation_id, response),
            grant_type=token.grant_type,
            granted_scopes=tuple(sorted(token.scopes)),
            correlation_id=envelope.correlation_id,
        )

    async def _post(
        self,
        provider: A2AProvider,
        envelope: TaskEnvelope,
        token_value: str,
        timeout: float | None,
    ) -> httpx.Response:
        body = {
            "jsonrpc": JSONRPC_VERSION,
            "id": envelope.correlation_id,
            "method": METHOD_MESSAGE_SEND,
            "params": {
                "message": {
                    "role": "user",
                    "messageId": uuid.uuid4().hex,
                    "parts": [{"kind": "text", "text": envelope.request}],
                },
                "metadata": {
                    "capabilityId": envelope.capability_id,
                    "payload": envelope.payload,
                    "upstream": envelope.upstream,
                },
            },
        }
        try:
            return await self._http.post(
                provider.endpoint,
                json=body,
                headers={"Authorization": f"Bearer {token_value}"},
                timeout=timeout,
            )
        except httpx.TransportError as exc:
            raise TransportError(f"could not reach agent {provider.id!r}: {exc}") from exc


def _unwrap(
    provider: A2AProvider, correlation_id: str, response: httpx.Response
) -> dict:
    try:
        payload = response.json()
    except ValueError as exc:
        raise TransportError(
            f"agent {provider.id!r} returned a non-JSON response"
        ) from exc

    if not isinstance(payload, dict) or payload.get("jsonrpc") != JSONRPC_VERSION:
        raise TransportError(
            f"agent {provider.id!r} returned a non JSON-RPC 2.0 response"
        )
    if payload.get("id") != correlation_id:
        raise TransportError(
            f"agent {provider.id!r} returned correlation id {payload.get('id')!r}, "
            f"expected {correlation_id!r}"
        )
    if "error" in payload:
        error = payload["error"] or {}
        raise TransportError(
            f"agent {provider.id!r} returned JSON-RPC error "
            f"{error.get('code')}: {error.get('message')}"
        )

    result = payload.get("result")
    if not isinstance(result, dict):
        raise TransportError(
            f"agent {provider.id!r} returned a result that is not an object"
        )
    return result
