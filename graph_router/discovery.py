"""A2A Agent Card discovery.

An A2A agent publishes a card at a well-known URL saying who it is, what skills
it offers and how to authenticate against it. This module fetches that card and
turns it into a *proposal*: a candidate `A2AProvider` plus trigger phrases drawn
from the card's declared skill examples.

"Proposal" is the security model, not a naming accident. Registering a provider
grants a third party a scoped OAuth token and a place in the routing graph, and
neither may follow automatically from an HTTP GET. So nothing here writes to a
registry — `discover_agent` returns a typed result carrying warnings, and a
human (or the wizard, on a human's behalf) decides.

Three things a hostile or careless card must not achieve, each handled below:
redirecting traffic by declaring a `url` on a different host than served the
card; escalating privilege by declaring scopes nobody approved; and exhausting
the client with an unbounded body.

The orchestrator is itself an A2A agent, so `build_agent_card` runs the mapping
in reverse — capabilities become skills, and their trigger phrases become the
examples that let someone else's router discover us.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from pydantic import BaseModel, ConfigDict, Field

from .errors import GraphRouterError
from .models import A2AProvider, Capability
from .registry import CapabilityGraph, normalize

#: Tried in order. The A2A spec moved the card from the first path to the
#: second, and agents in the wild serve one or the other.
WELL_KNOWN_PATHS = ("/.well-known/agent.json", "/.well-known/agent-card.json")

#: A card is a small JSON document. Anything much larger is either a mistake or
#: an attempt to exhaust us, and neither is worth buffering.
MAX_CARD_BYTES = 512 * 1024

_SLUG = re.compile(r"[^a-z0-9]+")


class DiscoveryError(GraphRouterError):
    """A card could not be fetched or could not be understood."""


# ── The card ───────────────────────────────────────────────────────────────


class _Card(BaseModel):
    # Unknown fields are permitted here, and only here. Everywhere else in this
    # codebase `extra="forbid"` protects us from our own misconfiguration; this
    # document belongs to somebody else and is still evolving, so a card from a
    # newer agent must not fail to parse over a field we do not read.
    model_config = ConfigDict(extra="allow")


class AgentSkill(_Card):
    """One skill a remote agent advertises."""

    id: str
    name: str
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    examples: list[str] = Field(default_factory=list)


class AgentCapabilities(_Card):
    streaming: bool = False
    pushNotifications: bool = False
    stateTransitionHistory: bool = False


class AgentProvider(_Card):
    organization: str = ""
    url: str = ""


class AgentCard(_Card):
    """An A2A agent card, as published at a well-known URL."""

    name: str
    url: str
    description: str = ""
    version: str = ""
    protocolVersion: str = ""
    preferredTransport: str = "JSONRPC"
    provider: AgentProvider | None = None
    capabilities: AgentCapabilities = Field(default_factory=AgentCapabilities)
    defaultInputModes: list[str] = Field(default_factory=list)
    defaultOutputModes: list[str] = Field(default_factory=list)
    securitySchemes: dict[str, Any] = Field(default_factory=dict)
    security: list[dict[str, list[str]]] = Field(default_factory=list)
    skills: list[AgentSkill] = Field(default_factory=list)

    def oauth_scopes(self) -> set[str]:
        """Every scope named by an OAuth 2.0 security scheme on this card."""
        scopes: set[str] = set()
        for scheme in self.securitySchemes.values():
            if not isinstance(scheme, dict) or scheme.get("type") != "oauth2":
                continue
            for flow in (scheme.get("flows") or {}).values():
                if isinstance(flow, dict):
                    scopes.update((flow.get("scopes") or {}).keys())
        for requirement in self.security:
            for named in requirement.values():
                scopes.update(named)
        return scopes

    def token_url(self) -> str | None:
        for scheme in self.securitySchemes.values():
            if not isinstance(scheme, dict) or scheme.get("type") != "oauth2":
                continue
            for flow in (scheme.get("flows") or {}).values():
                if isinstance(flow, dict) and flow.get("tokenUrl"):
                    return str(flow["tokenUrl"])
        return None

    def has_oauth(self) -> bool:
        return any(
            isinstance(scheme, dict) and scheme.get("type") == "oauth2"
            for scheme in self.securitySchemes.values()
        )


# ── The proposal ───────────────────────────────────────────────────────────


@dataclass
class AgentProposal:
    """A candidate provider, and everything the operator should know first.

    `trusted` is advisory — it summarises whether anything about the card looked
    off. Nothing in the transport consults it; it exists so a human or the
    wizard can require an explicit override.
    """

    provider: A2AProvider
    card: AgentCard
    source_url: str
    suggested_triggers: tuple[str, ...] = ()
    rejected_triggers: tuple[str, ...] = ()
    dropped_scopes: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    trusted: bool = True

    @property
    def summary(self) -> str:
        return (
            f"{self.card.name} ({self.provider.id}) at {self.provider.endpoint} — "
            f"{len(self.card.skills)} skill(s), scopes "
            f"{sorted(self.provider.required_scopes) or 'none'}"
        )


@dataclass
class _Findings:
    warnings: list[str] = field(default_factory=list)
    trusted: bool = True

    def flag(self, message: str, *, untrusted: bool = False) -> None:
        self.warnings.append(message)
        if untrusted:
            self.trusted = False


# ── Fetching ───────────────────────────────────────────────────────────────


async def fetch_agent_card(
    base_url: str,
    *,
    http: httpx.AsyncClient,
    max_bytes: int = MAX_CARD_BYTES,
    timeout: float | None = 10.0,
) -> tuple[AgentCard, str]:
    """Fetch and parse the agent card published by `base_url`.

    Returns the card and the URL it actually came from. Raises `DiscoveryError`
    if no well-known path yields a usable card.
    """
    attempted: list[str] = []
    last_error: str | None = None

    for path in WELL_KNOWN_PATHS:
        url = urljoin(base_url if base_url.endswith("/") else base_url + "/", path[1:])
        attempted.append(url)
        try:
            response = await http.get(url, timeout=timeout)
        except httpx.TransportError as exc:
            last_error = f"{url}: {exc}"
            continue

        if response.status_code == 404:
            last_error = f"{url}: HTTP 404"
            continue
        if response.status_code >= 400:
            last_error = f"{url}: HTTP {response.status_code}"
            continue

        # Measured against the body we actually received — Content-Length is
        # supplied by the same party we are being careful about.
        body = response.content
        if len(body) > max_bytes:
            raise DiscoveryError(
                f"agent card at {url} is {len(body)} bytes, over the "
                f"{max_bytes} byte limit"
            )

        return parse_agent_card(body, source_url=url), url

    raise DiscoveryError(
        f"no agent card found for {base_url!r}; tried {', '.join(attempted)}"
        + (f" (last error: {last_error})" if last_error else "")
    )


def parse_agent_card(payload: bytes | str | dict, *, source_url: str = "") -> AgentCard:
    """Parse a card, turning any schema problem into a `DiscoveryError`."""
    where = f" at {source_url}" if source_url else ""
    try:
        if isinstance(payload, dict):
            return AgentCard.model_validate(payload)
        return AgentCard.model_validate_json(payload)
    except Exception as exc:
        raise DiscoveryError(f"agent card{where} is not valid: {exc}") from exc


# ── Mapping a card to a provider ───────────────────────────────────────────


def slugify(value: str) -> str:
    return _SLUG.sub("_", value.strip().lower()).strip("_") or "agent"


def propose_provider(
    card: AgentCard,
    *,
    source_url: str,
    id_prefix: str = "a2a",
    approved_scopes: set[str] | None = None,
    client_id: str = "orchestrator",
    client_secret_env: str | None = None,
    graph: CapabilityGraph | None = None,
    unit_cost: int = 5,
) -> AgentProposal:
    """Turn a fetched card into a reviewable provider proposal.

    `approved_scopes` is the operator's allow-list. Scopes the card asks for
    that are not in it are dropped and reported — a card is a request, never an
    entitlement.
    """
    findings = _Findings()

    endpoint = card.url
    if not endpoint:
        raise DiscoveryError(f"agent card at {source_url} declares no url")

    card_host = urlparse(endpoint).netloc
    source_host = urlparse(source_url).netloc
    if source_host and card_host and card_host != source_host:
        findings.flag(
            f"card served by {source_host} points its endpoint at a different "
            f"host ({card_host}) — traffic would go somewhere other than the "
            f"agent you discovered",
            untrusted=True,
        )

    if not card.has_oauth():
        findings.flag(
            "card declares no OAuth 2.0 security scheme — calls to this agent "
            "would be unauthenticated",
            untrusted=True,
        )

    requested = card.oauth_scopes()
    dropped: set[str] = set()
    if approved_scopes is not None:
        dropped = requested - approved_scopes
        if dropped:
            findings.flag(
                f"card requests scope(s) outside the approved set and they were "
                f"dropped: {', '.join(sorted(dropped))}",
                untrusted=True,
            )
    granted = tuple(sorted(requested - dropped))
    if not granted:
        findings.flag("no scopes will be requested for this provider")

    slug = slugify(card.name)
    provider = A2AProvider(
        id=f"{id_prefix}.{slug}",
        name=card.name,
        vendor=(card.provider.organization if card.provider else "") or card.name,
        endpoint=endpoint,
        token_audience=f"{urlparse(endpoint).scheme}://{card_host}",
        required_scopes=granted,
        client_id=client_id,
        client_secret_env=client_secret_env or f"{slug.upper()}_CLIENT_SECRET",
        unit_cost=unit_cost,
    )

    suggested, rejected = _suggest_triggers(card, graph)
    if rejected:
        findings.flag(
            f"{len(rejected)} suggested trigger(s) are already claimed by "
            f"existing capabilities and were excluded"
        )

    return AgentProposal(
        provider=provider,
        card=card,
        source_url=source_url,
        suggested_triggers=suggested,
        rejected_triggers=rejected,
        dropped_scopes=tuple(sorted(dropped)),
        warnings=tuple(findings.warnings),
        trusted=findings.trusted,
    )


def _suggest_triggers(
    card: AgentCard, graph: CapabilityGraph | None
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Skill examples make natural trigger phrases — minus any already taken."""
    claimed = graph.lexicon() if graph is not None else {}
    suggested: list[str] = []
    rejected: list[str] = []
    seen: set[str] = set()

    for skill in card.skills:
        for example in [*skill.examples, skill.name]:
            phrase = normalize(example)
            if not phrase or phrase in seen:
                continue
            seen.add(phrase)
            if phrase in claimed:
                rejected.append(f"{phrase} (claimed by {claimed[phrase]})")
            else:
                suggested.append(phrase)
    return tuple(suggested), tuple(rejected)


async def discover_agent(
    base_url: str,
    *,
    http: httpx.AsyncClient,
    graph: CapabilityGraph | None = None,
    approved_scopes: set[str] | None = None,
    id_prefix: str = "a2a",
    client_id: str = "orchestrator",
    max_bytes: int = MAX_CARD_BYTES,
) -> AgentProposal:
    """Fetch `base_url`'s agent card and propose a provider for it.

    Has no write path: whatever this returns, the graph passed in is untouched.
    """
    card, source_url = await fetch_agent_card(
        base_url, http=http, max_bytes=max_bytes
    )
    return propose_provider(
        card,
        source_url=source_url,
        id_prefix=id_prefix,
        approved_scopes=approved_scopes,
        client_id=client_id,
        graph=graph,
    )


# ── Publishing our own card ────────────────────────────────────────────────


def build_agent_card(
    graph: CapabilityGraph,
    *,
    name: str = "Graph Router Orchestrator",
    url: str,
    description: str = (
        "Deterministic capability router and orchestrator for A2A agents and "
        "local skills."
    ),
    version: str = "0.1.0",
    token_url: str | None = None,
    scopes: dict[str, str] | None = None,
) -> AgentCard:
    """Describe this orchestrator as an A2A agent card.

    Each capability becomes a skill, and its trigger phrases become the skill's
    examples — the same field this module reads when discovering someone else,
    so another router can route to us on the terms we route on.
    """
    security_schemes: dict[str, Any] = {}
    if token_url:
        security_schemes["oauth2"] = {
            "type": "oauth2",
            "flows": {
                "clientCredentials": {
                    "tokenUrl": token_url,
                    "scopes": scopes or {"capabilities:invoke": "Invoke a capability"},
                }
            },
        }

    return AgentCard(
        name=name,
        url=url,
        description=description,
        version=version,
        protocolVersion="0.3.0",
        preferredTransport="JSONRPC",
        capabilities=AgentCapabilities(),
        defaultInputModes=["text/plain"],
        defaultOutputModes=["application/json"],
        securitySchemes=security_schemes,
        skills=[_skill_for(capability) for capability in graph.capabilities.values()],
    )


def _skill_for(capability: Capability) -> AgentSkill:
    return AgentSkill(
        id=capability.id,
        name=capability.title,
        description=capability.description,
        tags=[capability.domain, capability.shape],
        examples=list(capability.triggers),
    )


__all__ = [
    "MAX_CARD_BYTES",
    "WELL_KNOWN_PATHS",
    "AgentCard",
    "AgentProposal",
    "AgentSkill",
    "DiscoveryError",
    "build_agent_card",
    "discover_agent",
    "fetch_agent_card",
    "parse_agent_card",
    "propose_provider",
]
