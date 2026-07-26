"""Agent card discovery — spec: a2a-agent-card-discovery.

The security-relevant tests here are the ones asserting what discovery *will
not* do: follow a card to a different host without saying so, request scopes
nobody approved, buffer an unbounded body, or touch the registry.
"""

from __future__ import annotations

import json

import httpx
import pytest

from graph_router.discovery import (
    WELL_KNOWN_PATHS,
    AgentCard,
    DiscoveryError,
    build_agent_card,
    discover_agent,
    parse_agent_card,
    propose_provider,
)
from graph_router.registry import load_registry
from graph_router.seed import load_seed_graph

HOST = "https://agents.zephyr.example"

CARD = {
    "name": "Zephyr Invoicing",
    "url": f"{HOST}/a2a",
    "description": "Invoice operations for finance teams.",
    "version": "1.4.0",
    "protocolVersion": "0.3.0",
    "securitySchemes": {
        "oauth2": {
            "type": "oauth2",
            "flows": {
                "clientCredentials": {
                    "tokenUrl": "https://idp.zephyr.example/token",
                    "scopes": {"invoices:read": "Read invoices"},
                }
            },
        }
    },
    "skills": [
        {
            "id": "invoice_lookup",
            "name": "Invoice lookup",
            "description": "Find an invoice by number.",
            "examples": ["look up an invoice", "find invoice 2031"],
        }
    ],
}


def host_serving(card: dict | None, *, paths=(WELL_KNOWN_PATHS[0],), body: bytes | None = None):
    """A mock host that serves `card` at exactly `paths` and 404s elsewhere."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path not in paths:
            return httpx.Response(404, json={"error": "not_found"})
        if body is not None:
            return httpx.Response(200, content=body)
        return httpx.Response(200, json=card)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


async def test_discovers_card_at_primary_well_known_path():
    http, seen = host_serving(CARD)

    async with http:
        proposal = await discover_agent(HOST, http=http)

    assert seen == ["/.well-known/agent.json"]
    assert proposal.card.name == "Zephyr Invoicing"
    assert proposal.provider.endpoint == f"{HOST}/a2a"
    assert proposal.trusted


async def test_falls_back_to_agent_card_path():
    http, seen = host_serving(CARD, paths=(WELL_KNOWN_PATHS[1],))

    async with http:
        proposal = await discover_agent(HOST, http=http)

    assert seen == ["/.well-known/agent.json", "/.well-known/agent-card.json"]
    assert proposal.card.name == "Zephyr Invoicing"


async def test_missing_card_raises_with_both_urls():
    http, _ = host_serving(CARD, paths=())

    async with http:
        with pytest.raises(DiscoveryError) as excinfo:
            await discover_agent(HOST, http=http)

    message = str(excinfo.value)
    for path in WELL_KNOWN_PATHS:
        assert path in message


async def test_oversized_card_is_refused():
    http, _ = host_serving(None, body=b"x" * 5000)

    async with http:
        with pytest.raises(DiscoveryError, match="over the"):
            await discover_agent(HOST, http=http, max_bytes=1024)


def test_malformed_card_rejected():
    with pytest.raises(DiscoveryError):
        parse_agent_card(b"{not json", source_url=HOST)

    with pytest.raises(DiscoveryError, match="url"):
        parse_agent_card(json.dumps({"name": "No URL"}).encode(), source_url=HOST)


def test_proposal_maps_card_to_provider():
    card = AgentCard.model_validate(CARD)

    proposal = propose_provider(card, source_url=f"{HOST}/.well-known/agent.json")

    provider = proposal.provider
    assert provider.id == "a2a.zephyr_invoicing"
    assert provider.endpoint == f"{HOST}/a2a"
    assert provider.required_scopes == ("invoices:read",)
    assert provider.token_audience == HOST
    assert provider.client_secret_env == "ZEPHYR_INVOICING_CLIENT_SECRET"
    # It must be a provider the registry will actually accept.
    load_registry(
        {
            "domains": [{"id": "d", "title": "D"}],
            "providers": [provider.model_dump()],
            "capabilities": [
                {"id": "c", "domain": "d", "title": "C", "description": "",
                 "shape": "chain", "providers": [provider.id],
                 "triggers": ["do the thing"]}
            ],
        }
    )


def test_host_mismatch_is_flagged_untrusted():
    card = AgentCard.model_validate(
        {**CARD, "url": "https://someone-else.example/a2a"}
    )

    proposal = propose_provider(card, source_url=f"{HOST}/.well-known/agent.json")

    assert proposal.trusted is False
    warning = " ".join(proposal.warnings)
    assert "agents.zephyr.example" in warning
    assert "someone-else.example" in warning


def test_unapproved_scopes_are_stripped_and_reported():
    card = AgentCard.model_validate(
        {
            **CARD,
            "securitySchemes": {
                "oauth2": {
                    "type": "oauth2",
                    "flows": {
                        "clientCredentials": {
                            "tokenUrl": "https://idp.zephyr.example/token",
                            "scopes": {
                                "invoices:read": "Read",
                                "admin:write": "Everything",
                            },
                        }
                    },
                }
            },
        }
    )

    proposal = propose_provider(
        card,
        source_url=f"{HOST}/.well-known/agent.json",
        approved_scopes={"invoices:read"},
    )

    assert proposal.provider.required_scopes == ("invoices:read",)
    assert proposal.dropped_scopes == ("admin:write",)
    assert proposal.trusted is False
    assert any("admin:write" in w for w in proposal.warnings)


def test_card_without_oauth_is_flagged_untrusted():
    card = AgentCard.model_validate({**CARD, "securitySchemes": {}})

    proposal = propose_provider(card, source_url=f"{HOST}/.well-known/agent.json")

    assert proposal.trusted is False
    assert any("unauthenticated" in w for w in proposal.warnings)


def test_suggested_triggers_exclude_phrases_already_claimed():
    graph = load_seed_graph()
    card = AgentCard.model_validate(
        {
            **CARD,
            "skills": [
                {
                    "id": "s",
                    "name": "Scan",
                    "examples": ["market scan", "look up an invoice"],
                }
            ],
        }
    )

    proposal = propose_provider(
        card, source_url=f"{HOST}/.well-known/agent.json", graph=graph
    )

    assert "look up an invoice" in proposal.suggested_triggers
    assert "market scan" not in proposal.suggested_triggers
    assert any("market_scan" in r for r in proposal.rejected_triggers)


async def test_discovery_never_mutates_the_graph():
    graph = load_seed_graph()
    before = (
        dict(graph.capabilities),
        dict(graph.providers),
        graph.lexicon(),
    )

    http, _ = host_serving(CARD)
    async with http:
        await discover_agent(HOST, http=http, graph=graph)

    assert (dict(graph.capabilities), dict(graph.providers), graph.lexicon()) == before


def test_unknown_card_fields_are_tolerated():
    """A card from a newer agent must not fail over a field we do not read."""
    card = parse_agent_card(
        json.dumps({**CARD, "somethingBrandNew": {"nested": True}}).encode()
    )

    assert card.name == "Zephyr Invoicing"


# ── Publishing our own card ────────────────────────────────────────────────


def test_build_agent_card_round_trips():
    graph = load_seed_graph()

    card = build_agent_card(graph, url="https://router.lumen.example/a2a")

    assert len(card.skills) == len(graph.capabilities)
    reparsed = parse_agent_card(card.model_dump_json().encode())
    assert {s.id for s in reparsed.skills} == set(graph.capabilities)


def test_our_card_publishes_triggers_as_examples():
    graph = load_seed_graph()

    card = build_agent_card(graph, url="https://router.lumen.example/a2a")

    skill = next(s for s in card.skills if s.id == "market_scan")
    assert "market scan" in skill.examples
    assert "revenue" in skill.tags


def test_our_card_declares_oauth_when_a_token_url_is_given():
    graph = load_seed_graph()

    card = build_agent_card(
        graph,
        url="https://router.lumen.example/a2a",
        token_url="https://idp.lumen.example/oauth2/token",
    )

    assert card.has_oauth()
    assert card.token_url() == "https://idp.lumen.example/oauth2/token"
