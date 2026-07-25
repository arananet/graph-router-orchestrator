"""Local skills — the providers that run in-process against Lumen's own systems.

The data here is mock data for a fictional company, but the *shape* is real: a
skill takes a `TaskEnvelope`, reads something, and returns a plain dict that the
next step (or the merge provider) can consume. Skills never see tokens; anything
that needs credentials is an A2A provider by definition.

Two skills are special:

* `summarize` is the merge provider for every diamond — it folds the branch
  outputs into one answer.
* `deep_research` is backed by a `deepagents` agent when a chat model is
  configured, and degrades to a deterministic outline when one is not, so the
  suite runs offline.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from .models import TaskEnvelope

logger = logging.getLogger(__name__)

SkillHandler = Callable[[TaskEnvelope], Awaitable[dict[str, Any]]]

# ── Mock company data ──────────────────────────────────────────────────────

ACCOUNTS = {
    "acme": {"name": "Acme Corp", "arr": 48_000, "stage": "renewal", "owner": "dani"},
    "globex": {"name": "Globex", "arr": 12_000, "stage": "expansion", "owner": "sam"},
    "northwind": {"name": "Northwind", "arr": 96_000, "stage": "at_risk", "owner": "dani"},
    "initech": {"name": "Initech", "arr": 6_000, "stage": "trial", "owner": "sam"},
}

USAGE = {
    "acme": {"calls_30d": 1_240_000, "trend_pct": +4},
    "globex": {"calls_30d": 310_000, "trend_pct": -2},
    "northwind": {"calls_30d": 420_000, "trend_pct": -63},
    "initech": {"calls_30d": 8_400, "trend_pct": +180},
}

TICKETS = [
    {"id": "T-118", "account": "northwind", "severity": "high", "sla_met": False,
     "subject": "Ingest latency spike on batch upload"},
    {"id": "T-119", "account": "acme", "severity": "low", "sla_met": True,
     "subject": "Question about invoice line items"},
    {"id": "T-121", "account": "northwind", "severity": "high", "sla_met": False,
     "subject": "Webhook retries dropping events"},
    {"id": "T-124", "account": "globex", "severity": "medium", "sla_met": True,
     "subject": "SSO metadata refresh"},
]

LEDGER = {
    "cash_on_hand": 1_180_000,
    "monthly_burn": 96_000,
    "mrr": 13_500,
    "open_invoices": [
        {"id": "INV-2031", "account": "acme", "amount": 4_000, "status": "sent"},
        {"id": "INV-2032", "account": "northwind", "amount": 8_000, "status": "overdue"},
        {"id": "INV-2033", "account": "globex", "amount": 1_000, "status": "paid"},
    ],
}

NEW_HIRES = [
    {"name": "R. Okafor", "role": "Product Designer", "starts": "2026-08-03",
     "manager": "priya", "equipment": "macbook-air-m4"},
]

HANDBOOK = {
    "pto": "25 days annual leave plus public holidays; up to 5 days carry over.",
    "sick": "Unlimited paid sick leave, manager notified on day one.",
    "parental": "16 weeks fully paid for all parents, regardless of caregiver status.",
    "hiring": "Every candidate needs two interviewers and a written scorecard.",
    "payroll": "Payroll runs on the 25th; variance over 5% needs founder sign-off.",
}

#: Findings surfaced per sweep iteration. Each round's findings widen the next
#: round's search — which is exactly why this capability is a cycle and not a
#: chain. Round 3 is empty, so a well-behaved loop converges before its cap.
REPO_FINDINGS = [
    ["dependency 'fastjson' pinned to a version with a known CVE",
     "debug endpoint reachable without auth in staging"],
    ["transitive dependency of 'fastjson' also unpatched"],
    [],
]


class SkillRegistry:
    """Resolves a provider's `handler` name to a callable.

    The chat model is injected rather than constructed so the entire suite runs
    offline: pass a fake model in tests, a real one in production, or none at
    all to get the deterministic path.
    """

    def __init__(self, *, chat_model: Any | None = None) -> None:
        self._chat_model = chat_model
        self._handlers: dict[str, SkillHandler] = {
            "crm_lookup": self._crm_lookup,
            "usage_metrics": self._usage_metrics,
            "ticket_search": self._ticket_search,
            "ledger_read": self._ledger_read,
            "repo_scan": self._repo_scan,
            "policy_check": self._policy_check,
            "hris_read": self._hris_read,
            "notify_slack": self._notify_slack,
            "verify_sources": self._verify_sources,
            "summarize": self._summarize,
            "deep_research": self._deep_research,
        }

    def register(self, name: str, handler: SkillHandler) -> None:
        """Add or replace a handler.

        Exists so tests can supply instrumented providers — ones that record
        their invocation order, sleep on demand, or fail on cue — without
        needing a parallel implementation of the execution path.
        """
        self._handlers[name] = handler

    def handler(self, name: str) -> SkillHandler:
        try:
            return self._handlers[name]
        except KeyError:
            raise KeyError(f"no skill handler registered under {name!r}") from None

    async def invoke(self, name: str, envelope: TaskEnvelope) -> dict[str, Any]:
        return await self.handler(name)(envelope)

    # ── Handlers ───────────────────────────────────────────────────────────

    async def _crm_lookup(self, envelope: TaskEnvelope) -> dict[str, Any]:
        account = _account_hint(envelope)
        records = (
            {account: ACCOUNTS[account]} if account in ACCOUNTS else dict(ACCOUNTS)
        )
        return {
            "source": "crm",
            "accounts": records,
            "pipeline_value": sum(r["arr"] for r in records.values()),
        }

    async def _usage_metrics(self, envelope: TaskEnvelope) -> dict[str, Any]:
        account = _account_hint(envelope)
        usage = {account: USAGE[account]} if account in USAGE else dict(USAGE)
        declining = [key for key, row in usage.items() if row["trend_pct"] < -20]
        return {"source": "usage_metrics", "usage": usage, "declining": declining}

    async def _ticket_search(self, envelope: TaskEnvelope) -> dict[str, Any]:
        account = _account_hint(envelope)
        tickets = [t for t in TICKETS if account is None or t["account"] == account]
        return {
            "source": "helpdesk",
            "tickets": tickets,
            "sla_breaches": [t["id"] for t in tickets if not t["sla_met"]],
        }

    async def _ledger_read(self, envelope: TaskEnvelope) -> dict[str, Any]:
        months = LEDGER["cash_on_hand"] / LEDGER["monthly_burn"]
        return {
            "source": "ledger",
            "cash_on_hand": LEDGER["cash_on_hand"],
            "monthly_burn": LEDGER["monthly_burn"],
            "runway_months": round(months, 1),
            "open_invoices": LEDGER["open_invoices"],
        }

    async def _repo_scan(self, envelope: TaskEnvelope) -> dict[str, Any]:
        iteration = int(envelope.payload.get("iteration", 0))
        findings = REPO_FINDINGS[iteration] if iteration < len(REPO_FINDINGS) else []
        return {"source": "repo_scan", "iteration": iteration, "findings": list(findings)}

    async def _policy_check(self, envelope: TaskEnvelope) -> dict[str, Any]:
        topic = _policy_topic(envelope.request)
        return {
            "source": "handbook",
            "topic": topic,
            "policy": HANDBOOK.get(topic, HANDBOOK["pto"]),
        }

    async def _hris_read(self, envelope: TaskEnvelope) -> dict[str, Any]:
        return {"source": "hris", "new_hires": NEW_HIRES}

    async def _notify_slack(self, envelope: TaskEnvelope) -> dict[str, Any]:
        channel = envelope.payload.get("channel", "#incidents")
        return {
            "source": "slack",
            "channel": channel,
            "posted": f"[{envelope.capability_id}] {envelope.request}",
        }

    async def _verify_sources(self, envelope: TaskEnvelope) -> dict[str, Any]:
        """Check that every upstream branch declared where its data came from.

        A verification step in a diamond is what stops the merge from laundering
        an unattributed guess into a confident-sounding answer.
        """
        upstream = envelope.upstream or {}
        verified = {k: v for k, v in upstream.items() if isinstance(v, dict) and "source" in v}
        unverified = sorted(set(upstream) - set(verified))
        return {
            "source": "verifier",
            "verified_sources": sorted({v["source"] for v in verified.values()}),
            "unverified": unverified,
        }

    async def _summarize(self, envelope: TaskEnvelope) -> dict[str, Any]:
        upstream = envelope.upstream or {}
        return {
            "source": "summarizer",
            "capability": envelope.capability_id,
            "request": envelope.request,
            "inputs": sorted(upstream),
            "summary": _describe(envelope.capability_id, upstream),
        }

    async def _deep_research(self, envelope: TaskEnvelope) -> dict[str, Any]:
        """Run a `deepagents` agent for open-ended research.

        Without a configured chat model this returns a deterministic outline
        instead. That keeps the offline path honest — the result is clearly
        marked `llm_backed: False` rather than pretending an agent ran.
        """
        if self._chat_model is None:
            return {
                "source": "deep_research",
                "llm_backed": False,
                "outline": _research_outline(envelope.request),
            }

        from deepagents import create_deep_agent

        agent = create_deep_agent(
            model=self._chat_model,
            tools=[],
            system_prompt=(
                "You are Lumen Labs' research agent. Answer the request using "
                "short, sourced bullet points. Say plainly when you do not know."
            ),
        )
        state = await agent.ainvoke(
            {"messages": [{"role": "user", "content": envelope.request}]}
        )
        messages = state.get("messages", [])
        text = getattr(messages[-1], "content", "") if messages else ""
        return {"source": "deep_research", "llm_backed": True, "findings": text}


# ── Helpers ────────────────────────────────────────────────────────────────


def _account_hint(envelope: TaskEnvelope) -> str | None:
    """Which account is this about? Explicit payload wins over a name mention."""
    explicit = envelope.payload.get("account")
    if isinstance(explicit, str) and explicit in ACCOUNTS:
        return explicit
    lowered = envelope.request.lower()
    for key in ACCOUNTS:
        if key in lowered:
            return key
    return None


def _policy_topic(request: str) -> str:
    lowered = request.lower()
    for topic, keywords in (
        ("parental", ("parental", "maternity", "paternity")),
        ("sick", ("sick", "illness")),
        ("hiring", ("candidate", "applicant", "interview", "resume", "screen")),
        ("payroll", ("payroll", "salary", "salaries")),
        ("pto", ("pto", "holiday", "vacation", "leave", "time off")),
    ):
        if any(word in lowered for word in keywords):
            return topic
    return "pto"


def _describe(capability_id: str, upstream: dict[str, Any]) -> str:
    """A one-line human summary naming which providers actually contributed."""
    contributors = sorted(
        value.get("source", key)
        for key, value in upstream.items()
        if isinstance(value, dict)
    )
    if not contributors:
        return f"No upstream results were available for {capability_id}."
    return (
        f"{capability_id}: combined findings from {', '.join(contributors)} "
        f"({len(contributors)} source(s))."
    )


def _research_outline(request: str) -> list[str]:
    return [
        f"Scope the question: {request}",
        "Identify the three closest competitors and their pricing model",
        "Collect public usage/pricing signals and note the source for each",
        "Flag anything that could not be sourced rather than inferring it",
    ]
