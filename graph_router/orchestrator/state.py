"""Shared run state and its reducers.

Parallel branches in a diamond write into the same state keys during one
superstep, so every key a branch can touch needs an explicit reducer. Keys
written by exactly one node per superstep (`iteration`, `stop_reason`) are left
as plain overwrites.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict

from ..models import LedgerEntry, StepResult


def merge_outputs(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """Last write wins per provider id. Providers write disjoint keys, so in
    practice this is a union."""
    return {**left, **right}


class RunState(TypedDict, total=False):
    request: str
    capability_id: str
    payload: dict[str, Any]

    #: provider id -> that provider's output, accumulated as the shape executes.
    upstream: Annotated[dict[str, Any], merge_outputs]
    results: Annotated[list[StepResult], operator.add]
    ledger: Annotated[list[LedgerEntry], operator.add]
    cost: Annotated[int, operator.add]

    #: Cycle bookkeeping.
    iteration: int
    findings: Annotated[list[str], operator.add]
    stop_reason: str | None

    #: Router bookkeeping — which branch was taken, and why.
    branch: str | None
    predicate: str | None

    outputs: dict[str, Any]


def new_state(
    request: str, capability_id: str, payload: dict[str, Any]
) -> RunState:
    return RunState(
        request=request,
        capability_id=capability_id,
        payload=dict(payload),
        upstream={},
        results=[],
        ledger=[],
        cost=0,
        iteration=0,
        findings=[],
        stop_reason=None,
        branch=None,
        predicate=None,
        outputs={},
    )
