"""Exception hierarchy.

Every failure mode the caller is expected to branch on has its own type, so
callers never have to match on message text.
"""

from __future__ import annotations


class GraphRouterError(Exception):
    """Base class for every error raised by this package."""


class RegistryError(GraphRouterError):
    """The capability graph is malformed and must not be used for routing."""


class AuthError(GraphRouterError):
    """A token could not be obtained, or the agent rejected the one we sent."""


class ScopeError(AuthError):
    """The authorization server granted fewer scopes than the provider requires."""

    def __init__(self, provider_id: str, missing: frozenset[str]) -> None:
        self.provider_id = provider_id
        self.missing = missing
        super().__init__(
            f"provider {provider_id!r} requires scopes that were not granted: "
            f"{', '.join(sorted(missing))}"
        )


class TransportError(GraphRouterError):
    """An A2A agent could not be reached or returned a malformed response."""
