"""Typed nodes of the capability graph, plus the envelopes that move through it.

The graph is data. These models are the schema that data must satisfy, and
`extra="forbid"` throughout is deliberate: a provider that declares a field the
wrong kind of provider owns is a configuration bug we want at load time, not a
silently ignored key.
"""

from __future__ import annotations

import time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ExecutionShape = Literal["chain", "diamond", "router", "cycle"]
ProviderKind = Literal["skill", "a2a"]

#: Terminal statuses a run can end in. `ok`/`partial`/`failed` apply to every
#: shape; the remaining three are the three ways a `cycle` can stop.
RunStatus = Literal[
    "ok",
    "partial",
    "failed",
    "clarify",
    "converged",
    "capped",
    "budget_exhausted",
]

StepOutcome = Literal["ok", "error", "timeout", "skipped"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Domain(_Strict):
    """A business area. Domain terms give the router bounded context signal."""

    id: str
    title: str
    terms: tuple[str, ...] = ()


class SkillProvider(_Strict):
    """A capability provider that runs in-process. No network, no token."""

    id: str
    kind: Literal["skill"] = "skill"
    name: str
    handler: str
    unit_cost: int = 1


class A2AProvider(_Strict):
    """A remote agent reached over HTTP, authorized with an OAuth 2.0 token.

    `client_secret_env` names an environment variable rather than holding the
    secret, so credentials never live in the graph data.
    """

    id: str
    kind: Literal["a2a"] = "a2a"
    name: str
    vendor: str
    endpoint: str
    token_audience: str
    required_scopes: tuple[str, ...]
    client_id: str
    client_secret_env: str
    unit_cost: int = 5


Provider = Annotated[SkillProvider | A2AProvider, Field(discriminator="kind")]


class Branch(_Strict):
    """One arm of a `router` capability, guarded by a named predicate."""

    name: str
    predicate: str
    providers: tuple[str, ...]


class CycleConfig(_Strict):
    """Hard limits on a `cycle` capability. Both are backstops, not the design."""

    max_iterations: int = Field(ge=1)
    cost_budget: int = Field(ge=1)


class Capability(_Strict):
    """A unit of work the router can resolve to, executed as one shape."""

    id: str
    domain: str
    title: str
    description: str
    shape: ExecutionShape
    triggers: tuple[str, ...]
    aliases: tuple[str, ...] = ()
    providers: tuple[str, ...] = ()
    verifier: str | None = None
    merge_provider: str | None = None
    branches: tuple[Branch, ...] = ()
    cycle: CycleConfig | None = None
    depends_on: tuple[str, ...] = ()


class RegistryDocument(_Strict):
    """The raw, unvalidated graph as authored. `load_registry` turns it into a
    `CapabilityGraph` after checking every cross-reference."""

    domains: tuple[Domain, ...]
    providers: tuple[Provider, ...]
    capabilities: tuple[Capability, ...]


# ── Routing ────────────────────────────────────────────────────────────────


class Candidate(BaseModel):
    """One scored capability, with the signals that produced the score."""

    model_config = ConfigDict(frozen=True)

    capability_id: str
    score: float
    signals: tuple[str, ...] = ()


class RouteTrace(BaseModel):
    """Why the router decided what it decided. Always populated, including on
    `clarify`, because a refusal has to be auditable too."""

    model_config = ConfigDict(frozen=True)

    candidates: tuple[Candidate, ...] = ()
    notes: tuple[str, ...] = ()
    shortlist: tuple[str, ...] = ()


class RouteDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    outcome: Literal["resolved", "clarify"]
    strategy: Literal["exact", "lexical", "llm_fallback", "none"]
    capability_id: str | None = None
    confidence: float = 0.0
    question: str | None = None
    options: tuple[str, ...] = ()
    trace: RouteTrace = RouteTrace()


# ── Execution ──────────────────────────────────────────────────────────────


class StepResult(BaseModel):
    """What one provider call produced."""

    model_config = ConfigDict(frozen=True)

    provider_id: str
    outcome: StepOutcome
    output: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class LedgerEntry(BaseModel):
    """One row of the run's audit trail.

    `grant_type` is set only for `a2a` providers — it is the record of how the
    call to a third party was authorized. The token itself is never recorded.
    """

    model_config = ConfigDict(frozen=True)

    provider_id: str
    provider_kind: ProviderKind
    capability_id: str
    shape: ExecutionShape
    outcome: StepOutcome
    duration_ms: float
    cost: int = 0
    grant_type: str | None = None
    granted_scopes: tuple[str, ...] = ()
    detail: str | None = None


class RunResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: RunStatus
    route: RouteDecision
    capability_id: str | None = None
    outputs: dict[str, Any] = Field(default_factory=dict)
    ledger: tuple[LedgerEntry, ...] = ()
    iterations: int = 0
    detail: str | None = None

    @property
    def total_cost(self) -> int:
        return sum(entry.cost for entry in self.ledger)


class TaskEnvelope(BaseModel):
    """The payload handed to a provider — local or remote — for one step."""

    model_config = ConfigDict(frozen=True)

    correlation_id: str
    capability_id: str
    request: str
    payload: dict[str, Any] = Field(default_factory=dict)
    upstream: dict[str, Any] = Field(default_factory=dict)
    issued_at: float = Field(default_factory=time.time)
