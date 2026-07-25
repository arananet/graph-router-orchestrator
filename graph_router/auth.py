"""OAuth 2.0 token acquisition for outbound A2A calls.

Every call to an external agent crosses a trust boundary, so it carries a token
minted for *that* agent's audience with *that* agent's declared scopes. Two
grants are supported:

* ``client_credentials`` (RFC 6749 §4.4) — the orchestrator acting as itself.
* ``urn:ietf:params:oauth:grant-type:token-exchange`` (RFC 8693) — the
  orchestrator acting *on behalf of* an end user, so the remote agent can apply
  its own authorization instead of trusting a blanket service account.

Which one is used is decided by whether the request carries a subject token, and
the grant actually used is recorded on every ledger entry — "who authorised
this call" has to be answerable after the fact.

Token values are treated as secrets throughout: `Token.__repr__` redacts, the
cache keys on a hash of the subject token rather than the token, and nothing in
this module logs a token.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

import httpx

from .errors import AuthError, ScopeError
from .models import A2AProvider

CLIENT_CREDENTIALS = "client_credentials"
TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"


@dataclass(frozen=True)
class Token:
    """An access token plus the facts about it that are safe to record."""

    value: str = field(repr=False)
    audience: str
    scopes: frozenset[str]
    grant_type: str
    expires_at: float
    subject: str | None = None

    def __repr__(self) -> str:
        # Explicit, because the default dataclass repr for a redacted field
        # still prints the field name and this type ends up inside exception
        # messages and debugger output.
        return (
            f"Token(audience={self.audience!r}, scopes={sorted(self.scopes)!r}, "
            f"grant_type={self.grant_type!r}, expires_at={self.expires_at!r}, "
            f"subject={self.subject!r}, value=<redacted>)"
        )

    __str__ = __repr__

    def expires_in(self, now: float) -> float:
        return self.expires_at - now


class OAuthTokenProvider:
    """Mints, scope-checks and caches tokens for A2A providers.

    Cache keys are `(provider id, subject hash, scope set)`. Keying on the
    subject means a token minted for one employee is never reused for another,
    which is the whole point of doing token exchange in the first place.
    """

    def __init__(
        self,
        *,
        token_endpoint: str,
        http: httpx.AsyncClient,
        secret_resolver: Callable[[str], str | None] = os.environ.get,
        refresh_skew: float = 60.0,
        max_attempts: int = 3,
        backoff_base: float = 0.05,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Coroutine[Any, Any, None]] = asyncio.sleep,
    ) -> None:
        self._token_endpoint = token_endpoint
        self._http = http
        self._secret_resolver = secret_resolver
        self._refresh_skew = refresh_skew
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base
        self._clock = clock
        self._sleep = sleep
        self._cache: dict[tuple[str, str, frozenset[str]], Token] = {}

    async def token_for(
        self, provider: A2AProvider, subject_token: str | None = None
    ) -> Token:
        """Return a valid token for `provider`, minting one if needed.

        Raises `ScopeError` if the authorization server will not grant every
        scope the provider requires — the call is refused before any request
        reaches the agent, so an under-scoped token is never sent.
        """
        required = frozenset(provider.required_scopes)
        key = (provider.id, _subject_key(subject_token), required)

        cached = self._cache.get(key)
        if cached is not None and cached.expires_in(self._clock()) > self._refresh_skew:
            return cached

        token = await self._mint(provider, subject_token, required)
        missing = required - token.scopes
        if missing:
            raise ScopeError(provider.id, missing)

        self._cache[key] = token
        return token

    def invalidate(self, provider: A2AProvider, subject_token: str | None = None) -> None:
        """Drop the cached token, e.g. after the agent rejected it with a 401."""
        self._cache.pop(
            (
                provider.id,
                _subject_key(subject_token),
                frozenset(provider.required_scopes),
            ),
            None,
        )

    # ── Internals ──────────────────────────────────────────────────────────

    async def _mint(
        self,
        provider: A2AProvider,
        subject_token: str | None,
        required: frozenset[str],
    ) -> Token:
        secret = self._secret_resolver(provider.client_secret_env)
        if not secret:
            raise AuthError(
                f"no client secret available for provider {provider.id!r}: "
                f"environment variable {provider.client_secret_env!r} is unset"
            )

        form = {
            "client_id": provider.client_id,
            "client_secret": secret,
            "audience": provider.token_audience,
            "scope": " ".join(sorted(required)),
        }
        if subject_token is None:
            form["grant_type"] = CLIENT_CREDENTIALS
        else:
            form.update(
                grant_type=TOKEN_EXCHANGE,
                subject_token=subject_token,
                subject_token_type=ACCESS_TOKEN_TYPE,
                requested_token_type=ACCESS_TOKEN_TYPE,
            )

        payload = await self._post_with_retry(form, provider)
        try:
            value = payload["access_token"]
            expires_in = float(payload.get("expires_in", 3600))
        except (KeyError, TypeError, ValueError) as exc:
            raise AuthError(
                f"authorization server returned a malformed token response for "
                f"provider {provider.id!r}"
            ) from exc

        granted = frozenset(str(payload.get("scope", "")).split())
        return Token(
            value=value,
            audience=provider.token_audience,
            scopes=granted,
            grant_type=form["grant_type"],
            expires_at=self._clock() + expires_in,
            subject=payload.get("sub"),
        )

    async def _post_with_retry(
        self, form: dict[str, str], provider: A2AProvider
    ) -> dict[str, Any]:
        """POST the token request, retrying only what is worth retrying.

        5xx and transport failures are transient; a 4xx means the client is
        misconfigured and retrying it just multiplies the failed-auth count on
        the authorization server.
        """
        last_error: str = "unknown error"
        for attempt in range(1, self._max_attempts + 1):
            try:
                response = await self._http.post(self._token_endpoint, data=form)
            except httpx.TransportError as exc:
                last_error = f"transport error: {exc}"
            else:
                if response.status_code < 400:
                    return response.json()
                if response.status_code < 500:
                    raise AuthError(
                        f"authorization server rejected the token request for "
                        f"provider {provider.id!r}: HTTP {response.status_code} "
                        f"{_error_code(response)}"
                    )
                last_error = f"HTTP {response.status_code}"

            if attempt < self._max_attempts:
                await self._sleep(self._backoff_base * (2 ** (attempt - 1)))

        raise AuthError(
            f"could not obtain a token for provider {provider.id!r} after "
            f"{self._max_attempts} attempts ({last_error})"
        )


def _subject_key(subject_token: str | None) -> str:
    """Hash the subject token so the cache never holds a raw credential."""
    if subject_token is None:
        return "-"
    return hashlib.sha256(subject_token.encode("utf-8")).hexdigest()[:32]


def _error_code(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error", ""))
    except Exception:
        return ""
