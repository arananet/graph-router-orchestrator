"""Assembly — wiring the pieces into a working orchestrator.

Two entry points:

* `build_demo_orchestrator` runs the Lumen Labs seed against the in-process mock
  IdP and mock vendor agents. Nothing leaves the machine; this is what the CLI
  and the integration tests use.
* `build_orchestrator` takes a real token endpoint and http client, for a
  deployment where the A2A providers are actual services.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from .a2a import A2AClient
from .auth import OAuthTokenProvider
from .intent import IntentRouter, TieBreaker
from .mocks import MockA2AAgent, MockCloud
from .models import A2AProvider
from .orchestrator import Orchestrator
from .registry import CapabilityGraph
from .seed import load_seed_graph
from .skills import SkillRegistry


@dataclass
class Deployment:
    """Everything a caller might need to inspect after building an orchestrator."""

    orchestrator: Orchestrator
    graph: CapabilityGraph
    http: httpx.AsyncClient
    cloud: MockCloud | None = None

    async def aclose(self) -> None:
        await self.http.aclose()


def build_orchestrator(
    *,
    graph: CapabilityGraph,
    http: httpx.AsyncClient,
    token_endpoint: str,
    tie_breaker: TieBreaker | None = None,
    chat_model: Any | None = None,
    concurrency: int = 8,
    step_timeout: float = 15.0,
) -> Deployment:
    tokens = OAuthTokenProvider(token_endpoint=token_endpoint, http=http)
    return Deployment(
        orchestrator=Orchestrator(
            graph=graph,
            router=IntentRouter(graph, tie_breaker=tie_breaker),
            skills=SkillRegistry(chat_model=chat_model),
            a2a_client=A2AClient(http=http, tokens=tokens),
            concurrency=concurrency,
            step_timeout=step_timeout,
        ),
        graph=graph,
        http=http,
    )


def build_demo_orchestrator(
    *,
    tie_breaker: TieBreaker | None = None,
    chat_model: Any | None = None,
    cloud: MockCloud | None = None,
    graph: CapabilityGraph | None = None,
    secrets: dict[str, str] | None = None,
    **kwargs: Any,
) -> Deployment:
    """Wire the seed graph to mock vendors, with every A2A provider registered.

    Client secrets default to per-provider placeholders because the mock IdP
    does not check them — but the code path that reads them from the
    environment is the same one a real deployment uses, so a missing secret
    fails the same way here as it would in production.
    """
    graph = graph or load_seed_graph()
    cloud = cloud or MockCloud()

    for provider in graph.providers.values():
        if isinstance(provider, A2AProvider) and provider.endpoint not in cloud.agents:
            cloud.add_agent(
                provider.endpoint,
                MockA2AAgent(
                    provider.id,
                    result={
                        "agent": provider.name,
                        "vendor": provider.vendor,
                        "source": provider.id,
                        "findings": [],
                    },
                    required_scopes=set(provider.required_scopes),
                ),
            )

    resolved = dict(secrets or {})
    for provider in graph.providers.values():
        if isinstance(provider, A2AProvider):
            resolved.setdefault(provider.client_secret_env, f"demo-secret-{provider.id}")

    http = cloud.client()
    tokens = OAuthTokenProvider(
        token_endpoint=cloud.token_endpoint,
        http=http,
        secret_resolver=resolved.get,
    )
    return Deployment(
        orchestrator=Orchestrator(
            graph=graph,
            router=IntentRouter(graph, tie_breaker=tie_breaker),
            skills=SkillRegistry(chat_model=chat_model),
            a2a_client=A2AClient(http=http, tokens=tokens),
            **kwargs,
        ),
        graph=graph,
        http=http,
        cloud=cloud,
    )


__all__ = [
    "Deployment",
    "build_demo_orchestrator",
    "build_orchestrator",
]
