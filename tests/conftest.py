"""Shared fixtures and instrumentation helpers.

The helpers here exist so shape tests can assert on *behaviour* — invocation
order, peak concurrency, partial failure — rather than on mocks of the
execution path. An instrumented provider is a real provider; only its body is
synthetic.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

from graph_router.mocks import MockCloud
from graph_router.models import Capability, Domain, RegistryDocument, SkillProvider
from graph_router.registry import CapabilityGraph, load_registry
from graph_router.seed import load_seed_graph
from graph_router.skills import SkillRegistry


@pytest.fixture
def seed_graph() -> CapabilityGraph:
    return load_seed_graph()


@pytest.fixture
def cloud() -> MockCloud:
    return MockCloud()


@dataclass
class Probe:
    """Records everything the shape tests need to make assertions about."""

    order: list[str] = field(default_factory=list)
    inputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    calls: dict[str, int] = field(default_factory=dict)
    in_flight: int = 0
    peak_in_flight: int = 0

    def count(self, name: str) -> int:
        return self.calls.get(name, 0)


class ProbeSkills(SkillRegistry):
    """A skill registry whose providers are scripted by the test.

    `add` builds a handler with the knobs the shape specs actually need: a
    delay (to prove parallelism), a failure (to prove degradation), and a
    findings generator (to drive a cycle).
    """

    def __init__(self, probe: Probe) -> None:
        super().__init__()
        self.probe = probe

    def add(
        self,
        name: str,
        *,
        delay: float = 0.0,
        fails: bool = False,
        output: dict[str, Any] | None = None,
        findings_by_iteration: list[list[str]] | None = None,
    ) -> str:
        async def handler(envelope) -> dict[str, Any]:
            probe = self.probe
            probe.order.append(name)
            probe.calls[name] = probe.calls.get(name, 0) + 1
            probe.inputs[name] = dict(envelope.upstream)
            probe.in_flight += 1
            probe.peak_in_flight = max(probe.peak_in_flight, probe.in_flight)
            try:
                if delay:
                    await asyncio.sleep(delay)
                if fails:
                    raise RuntimeError(f"{name} failed on purpose")
                if findings_by_iteration is not None:
                    iteration = int(envelope.payload.get("iteration", 0))
                    found = (
                        findings_by_iteration[iteration]
                        if iteration < len(findings_by_iteration)
                        else []
                    )
                    return {"source": name, "findings": list(found)}
                return {"source": name, **(output or {})}
            finally:
                probe.in_flight -= 1

        self.register(name, handler)
        return name


@pytest.fixture
def probe() -> Probe:
    return Probe()


@pytest.fixture
def probe_skills(probe: Probe) -> ProbeSkills:
    return ProbeSkills(probe)


def build_graph(
    capabilities: list[Capability],
    provider_names: list[str],
    *,
    domain_terms: tuple[str, ...] = (),
) -> CapabilityGraph:
    """A minimal single-domain graph over the named skill providers."""
    return load_registry(
        RegistryDocument(
            domains=(Domain(id="test", title="Test", terms=domain_terms),),
            providers=tuple(
                SkillProvider(id=name, name=name, handler=name)
                for name in provider_names
            ),
            capabilities=tuple(capabilities),
        )
    )
