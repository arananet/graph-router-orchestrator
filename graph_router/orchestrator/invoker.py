"""Provider invocation: the one place a step actually happens.

Every shape funnels through `ProviderInvoker`, which is what makes the execution
contract uniform — bounded concurrency, a per-step timeout, failures captured
rather than raised, and one ledger row per call with the OAuth grant type
recorded for anything that left the building.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

from ..a2a import A2AClient
from ..errors import GraphRouterError
from ..models import (
    A2AProvider,
    ExecutionShape,
    LedgerEntry,
    SkillProvider,
    StepResult,
    TaskEnvelope,
)
from ..registry import CapabilityGraph
from ..skills import SkillRegistry

logger = logging.getLogger(__name__)


class ProviderInvoker:
    """Calls one provider and returns what happened, never raising for a step
    failure — a failed branch is data the shape needs, not an exception."""

    def __init__(
        self,
        *,
        graph: CapabilityGraph,
        skills: SkillRegistry,
        a2a_client: A2AClient | None = None,
        concurrency: int = 8,
        step_timeout: float = 15.0,
        subject_token: str | None = None,
    ) -> None:
        self._graph = graph
        self._skills = skills
        self._a2a = a2a_client
        self._step_timeout = step_timeout
        self._subject_token = subject_token
        self._semaphore = asyncio.Semaphore(concurrency)

    async def invoke(
        self,
        provider_id: str,
        *,
        capability_id: str,
        shape: ExecutionShape,
        request: str,
        payload: dict[str, Any],
        upstream: dict[str, Any],
        detail: str | None = None,
    ) -> tuple[StepResult, LedgerEntry]:
        provider = self._graph.provider(provider_id)
        envelope = TaskEnvelope(
            correlation_id=uuid.uuid4().hex,
            capability_id=capability_id,
            request=request,
            payload=dict(payload),
            upstream=dict(upstream),
        )

        started = time.perf_counter()
        grant_type: str | None = None
        granted_scopes: tuple[str, ...] = ()
        outcome = "ok"
        error: str | None = None
        output: dict[str, Any] = {}

        try:
            async with self._semaphore:
                async with asyncio.timeout(self._step_timeout):
                    if isinstance(provider, SkillProvider):
                        output = await self._skills.invoke(provider.handler, envelope)
                    elif isinstance(provider, A2AProvider):
                        if self._a2a is None:
                            raise GraphRouterError(
                                f"provider {provider.id!r} is an external agent but no "
                                f"A2A client is configured"
                            )
                        response = await self._a2a.send(
                            provider, envelope, subject_token=self._subject_token
                        )
                        output = response.output
                        grant_type = response.grant_type
                        granted_scopes = response.granted_scopes
        except TimeoutError:
            outcome, error = "timeout", (
                f"step exceeded the {self._step_timeout}s budget"
            )
        except Exception as exc:
            # Deliberately broad: a misbehaving provider must degrade its own
            # branch, not take down the run. The reason is preserved verbatim.
            outcome, error = "error", f"{type(exc).__name__}: {exc}"
            logger.warning(
                "provider %s failed during %s: %s", provider_id, capability_id, error
            )

        duration_ms = (time.perf_counter() - started) * 1000.0
        result = StepResult(
            provider_id=provider_id, outcome=outcome, output=output, error=error
        )
        entry = LedgerEntry(
            provider_id=provider_id,
            provider_kind=provider.kind,
            capability_id=capability_id,
            shape=shape,
            outcome=outcome,
            duration_ms=round(duration_ms, 3),
            cost=provider.unit_cost if outcome == "ok" else 0,
            grant_type=grant_type,
            granted_scopes=granted_scopes,
            detail=detail,
        )
        return result, entry

    @staticmethod
    def skipped(
        provider_id: str,
        *,
        capability_id: str,
        shape: ExecutionShape,
        kind: str,
        reason: str,
    ) -> tuple[StepResult, LedgerEntry]:
        """A step that was never attempted, recorded so the ledger stays complete."""
        return (
            StepResult(provider_id=provider_id, outcome="skipped", error=reason),
            LedgerEntry(
                provider_id=provider_id,
                provider_kind=kind,  # type: ignore[arg-type]
                capability_id=capability_id,
                shape=shape,
                outcome="skipped",
                duration_ms=0.0,
                detail=reason,
            ),
        )
