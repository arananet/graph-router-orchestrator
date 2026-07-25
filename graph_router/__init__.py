"""Graph router and orchestrator for A2A agents and local skills.

A request arrives, a deterministic router resolves it against a capability
graph, and the resolved capability executes as one of four shapes — chain,
diamond, router, cycle. Calls that leave the company carry an OAuth 2.0 token
scoped to the specific agent being called.
"""

from .app import Deployment, build_demo_orchestrator, build_orchestrator
from .errors import (
    AuthError,
    GraphRouterError,
    RegistryError,
    ScopeError,
    TransportError,
)
from .intent import IntentRouter, TieBreaker, TieBreakOption
from .models import (
    Capability,
    LedgerEntry,
    RouteDecision,
    RunResult,
    StepResult,
    TaskEnvelope,
)
from .orchestrator import Orchestrator
from .registry import CapabilityGraph, load_registry
from .seed import load_seed_graph
from .skills import SkillRegistry

__version__ = "0.1.0"

__all__ = [
    "AuthError",
    "Capability",
    "CapabilityGraph",
    "Deployment",
    "GraphRouterError",
    "IntentRouter",
    "LedgerEntry",
    "Orchestrator",
    "RegistryError",
    "RouteDecision",
    "RunResult",
    "ScopeError",
    "SkillRegistry",
    "StepResult",
    "TaskEnvelope",
    "TieBreakOption",
    "TieBreaker",
    "TransportError",
    "__version__",
    "build_demo_orchestrator",
    "build_orchestrator",
    "load_registry",
    "load_seed_graph",
]
