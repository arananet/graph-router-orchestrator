"""Seed capability graph for **Lumen Labs**, a fictional 11-person B2B SaaS
startup selling usage analytics to API companies.

The shape of this data is the point. A company this size has a handful of
in-house skills reading its own systems, and a long tail of third-party agents
it pays for — enrichment, billing, helpdesk, payroll, screening, security. The
orchestrator's job is to route across both without the caller knowing which is
which, and to make sure every hop over the company boundary carries a scoped
OAuth token.

Team of 11: 2 founders, 3 engineers, 1 designer, 2 AE/SDR, 1 support lead,
1 finance/ops, 1 people ops.
"""

from __future__ import annotations

from .models import A2AProvider as A2A
from .models import Branch, Capability, CycleConfig, Domain, RegistryDocument
from .models import SkillProvider as Skill
from .registry import CapabilityGraph, load_registry

DOMAINS = (
    Domain(
        id="revenue",
        title="Revenue & Growth",
        terms=("pipeline", "deal", "lead", "prospect", "quota", "crm", "outbound", "arr"),
    ),
    Domain(
        id="support",
        title="Customer Support",
        terms=("ticket", "customer", "escalation", "sla", "helpdesk", "complaint"),
    ),
    Domain(
        id="finance",
        title="Finance & Billing",
        terms=("invoice", "mrr", "burn", "expense", "payroll", "stripe", "accounting"),
    ),
    Domain(
        id="engineering",
        title="Product Engineering",
        terms=("deploy", "incident", "repo", "latency", "oncall", "codebase", "cve"),
    ),
    Domain(
        id="people",
        title="People Operations",
        terms=("candidate", "interview", "offer", "handbook", "hire", "employee"),
    ),
)

# ── Providers ──────────────────────────────────────────────────────────────
# `skill.*` run in-process against Lumen's own systems. `a2a.*` are external
# vendor agents: each is a trust boundary, so each carries an audience and the
# exact scopes Lumen's client is entitled to.

PROVIDERS = (
    Skill(id="skill.crm_lookup", name="CRM lookup", handler="crm_lookup"),
    Skill(id="skill.usage_metrics", name="Product usage metrics", handler="usage_metrics"),
    Skill(id="skill.ticket_search", name="Helpdesk search", handler="ticket_search"),
    Skill(id="skill.ledger_read", name="Accounting ledger read", handler="ledger_read"),
    Skill(id="skill.repo_scan", name="Repository scan", handler="repo_scan"),
    Skill(id="skill.policy_check", name="Internal policy check", handler="policy_check"),
    Skill(id="skill.hris_read", name="HRIS read", handler="hris_read"),
    Skill(id="skill.notify_slack", name="Slack notification", handler="notify_slack"),
    Skill(id="skill.verify_sources", name="Source verification", handler="verify_sources"),
    Skill(id="skill.summarize", name="Summarize and merge", handler="summarize"),
    Skill(
        id="skill.deep_research",
        name="Deep research agent",
        handler="deep_research",
        unit_cost=8,
    ),
    A2A(
        id="a2a.enrichment",
        name="Northbeam Enrichment Agent",
        vendor="Northbeam",
        endpoint="https://agents.northbeam.example/a2a",
        token_audience="https://agents.northbeam.example",
        required_scopes=("leads:read", "enrich:write"),
        client_id="lumen-orchestrator",
        client_secret_env="NORTHBEAM_CLIENT_SECRET",
    ),
    A2A(
        id="a2a.billing",
        name="Stripe Billing Agent",
        vendor="Stripe",
        endpoint="https://agents.stripe.example/a2a",
        token_audience="https://agents.stripe.example",
        required_scopes=("invoices:read", "charges:read"),
        client_id="lumen-orchestrator",
        client_secret_env="STRIPE_CLIENT_SECRET",
    ),
    A2A(
        id="a2a.helpdesk",
        name="Helpscout Triage Agent",
        vendor="Helpscout",
        endpoint="https://agents.helpscout.example/a2a",
        token_audience="https://agents.helpscout.example",
        required_scopes=("tickets:read", "tickets:write"),
        client_id="lumen-orchestrator",
        client_secret_env="HELPSCOUT_CLIENT_SECRET",
    ),
    A2A(
        id="a2a.market_intel",
        name="Kestrel Market Intelligence Agent",
        vendor="Kestrel",
        endpoint="https://agents.kestrel.example/a2a",
        token_audience="https://agents.kestrel.example",
        required_scopes=("research:read",),
        client_id="lumen-orchestrator",
        client_secret_env="KESTREL_CLIENT_SECRET",
    ),
    A2A(
        id="a2a.security_audit",
        name="Sentinel Security Agent",
        vendor="Sentinel",
        endpoint="https://agents.sentinel.example/a2a",
        token_audience="https://agents.sentinel.example",
        required_scopes=("audit:read", "findings:write"),
        client_id="lumen-orchestrator",
        client_secret_env="SENTINEL_CLIENT_SECRET",
    ),
    A2A(
        id="a2a.payroll",
        name="Deel Payroll Agent",
        vendor="Deel",
        endpoint="https://agents.deel.example/a2a",
        token_audience="https://agents.deel.example",
        required_scopes=("payroll:read",),
        client_id="lumen-orchestrator",
        client_secret_env="DEEL_CLIENT_SECRET",
    ),
    A2A(
        id="a2a.screening",
        name="Ashby Screening Agent",
        vendor="Ashby",
        endpoint="https://agents.ashby.example/a2a",
        token_audience="https://agents.ashby.example",
        required_scopes=("candidates:read",),
        client_id="lumen-orchestrator",
        client_secret_env="ASHBY_CLIENT_SECRET",
    ),
)

# ── Capabilities ───────────────────────────────────────────────────────────

CAPABILITIES = (
    # Revenue ---------------------------------------------------------------
    Capability(
        id="lead_qualification",
        domain="revenue",
        title="Qualify an inbound lead",
        description=(
            "Pull the CRM record, enrich the company externally, and check "
            "product usage, then score the lead."
        ),
        shape="diamond",
        providers=("skill.crm_lookup", "a2a.enrichment", "skill.usage_metrics"),
        verifier="skill.verify_sources",
        merge_provider="skill.summarize",
        triggers=("qualify this lead", "lead qualification", "score this prospect"),
        aliases=(
            "is this lead worth chasing",
            "qualify inbound signup",
            "lead score",
            "evaluate this prospect",
        ),
    ),
    Capability(
        id="pipeline_review",
        domain="revenue",
        title="Review the sales pipeline",
        description="Summarize open opportunities and their stages from the CRM.",
        shape="chain",
        providers=("skill.crm_lookup", "skill.summarize"),
        triggers=("pipeline review", "review the pipeline", "open opportunities"),
        aliases=(
            "how is the pipeline looking",
            "deal stages this quarter",
            "pipeline health",
            "opportunities by stage",
        ),
    ),
    Capability(
        id="churn_risk_analysis",
        domain="revenue",
        title="Analyse churn risk",
        description=(
            "Combine usage decline, support history and billing signals to flag "
            "accounts at risk of cancelling."
        ),
        shape="diamond",
        providers=("skill.usage_metrics", "skill.ticket_search", "a2a.billing"),
        merge_provider="skill.summarize",
        triggers=("churn risk", "which accounts might cancel", "retention risk"),
        aliases=(
            "accounts at risk",
            "who is likely to churn",
            "cancellation risk",
            "accounts going quiet",
            "usage dropped off",
        ),
    ),
    Capability(
        id="market_scan",
        domain="revenue",
        title="Scan the competitive market",
        description="Gather competitor and category intelligence from external research.",
        shape="diamond",
        providers=("a2a.market_intel", "skill.deep_research"),
        verifier="skill.verify_sources",
        merge_provider="skill.summarize",
        triggers=("market scan", "competitor landscape", "market research"),
        aliases=(
            "who else is in this space",
            "competitive analysis",
            "competitive intel",
            "size up the market",
        ),
    ),
    # Support ---------------------------------------------------------------
    Capability(
        id="ticket_triage",
        domain="support",
        title="Triage an incoming support ticket",
        description=(
            "Classify a new ticket and route it. Critical tickets additionally "
            "page the team."
        ),
        shape="router",
        branches=(
            Branch(
                name="critical",
                predicate="critical_severity",
                providers=("a2a.helpdesk", "skill.notify_slack"),
            ),
            Branch(name="standard", predicate="always", providers=("a2a.helpdesk",)),
        ),
        triggers=("triage this ticket", "new support ticket", "classify this ticket"),
        aliases=(
            "customer just reported an issue",
            "route this ticket",
            "incoming ticket",
            "categorise this ticket",
        ),
    ),
    Capability(
        id="escalation_brief",
        domain="support",
        title="Prepare an escalation brief",
        description="Assemble ticket history plus account context for an exec escalation.",
        shape="chain",
        providers=("skill.ticket_search", "skill.crm_lookup", "skill.summarize"),
        triggers=("escalation brief", "prepare an escalation", "exec brief for account"),
        aliases=(
            "brief me before the customer call",
            "account context for a call",
            "customer background before a meeting",
        ),
    ),
    Capability(
        id="sla_breach_report",
        domain="support",
        title="Report SLA breaches",
        description="List tickets that missed their response or resolution SLA.",
        shape="chain",
        providers=("skill.ticket_search", "skill.summarize"),
        triggers=("sla breach", "which tickets missed sla", "sla report"),
        aliases=(
            "did we miss any response targets",
            "late ticket responses",
            "response time misses",
        ),
    ),
    # Finance ---------------------------------------------------------------
    Capability(
        id="invoice_reconciliation",
        domain="finance",
        title="Reconcile invoices against the ledger",
        description="Compare the billing provider's invoices with the internal ledger.",
        shape="diamond",
        providers=("skill.ledger_read", "a2a.billing"),
        merge_provider="skill.summarize",
        triggers=("reconcile invoices", "invoice reconciliation", "billing mismatch"),
        aliases=(
            "do our invoices match the ledger",
            "invoices versus the ledger",
            "billing discrepancies",
        ),
    ),
    Capability(
        id="runway_forecast",
        domain="finance",
        title="Forecast cash runway",
        description="Project months of runway from the reconciled ledger and burn rate.",
        shape="chain",
        providers=("skill.ledger_read", "skill.summarize"),
        depends_on=("invoice_reconciliation",),
        triggers=("runway forecast", "how much runway", "burn rate"),
        aliases=(
            "how long until we run out of cash",
            "cash runway",
            "months of cash left",
            "can we afford to hire",
        ),
    ),
    Capability(
        id="payroll_run_check",
        domain="finance",
        title="Check the payroll run",
        description="Validate the upcoming payroll run against internal policy.",
        shape="chain",
        providers=("a2a.payroll", "skill.policy_check"),
        triggers=("payroll check", "verify payroll run", "payroll run"),
        aliases=(
            "is payroll correct this month",
            "payroll accuracy",
            "salaries this month",
        ),
    ),
    # Engineering -----------------------------------------------------------
    Capability(
        id="incident_triage",
        domain="engineering",
        title="Triage a production incident",
        description=(
            "Scan for the likely cause of a production incident. Critical "
            "incidents also page the on-call engineer."
        ),
        shape="router",
        branches=(
            Branch(
                name="page_oncall",
                predicate="critical_severity",
                providers=("skill.repo_scan", "skill.notify_slack"),
            ),
            Branch(name="investigate", predicate="always", providers=("skill.repo_scan",)),
        ),
        triggers=("production incident", "service is degraded", "triage this incident"),
        aliases=(
            "the api is down",
            "customers cannot log in",
            "outage",
            "site is broken",
        ),
    ),
    Capability(
        id="security_sweep",
        domain="engineering",
        title="Sweep the codebase for security findings",
        description=(
            "Iteratively audit the codebase: each round's findings widen the "
            "next round's search, until nothing new turns up or limits are hit."
        ),
        shape="cycle",
        providers=("a2a.security_audit", "skill.repo_scan"),
        cycle=CycleConfig(max_iterations=4, cost_budget=40),
        triggers=("security sweep", "audit the codebase", "find vulnerabilities"),
        aliases=(
            "are we exposed to anything",
            "security review of the code",
            "vulnerability scan",
            "security holes",
        ),
    ),
    Capability(
        id="dependency_audit",
        domain="engineering",
        title="Audit third-party dependencies",
        description="Walk the dependency tree looking for outdated or vulnerable packages.",
        shape="cycle",
        providers=("skill.repo_scan",),
        cycle=CycleConfig(max_iterations=3, cost_budget=12),
        triggers=("dependency audit", "outdated dependencies", "check our packages"),
        aliases=(
            "are any libraries out of date",
            "third party packages",
            "package versions",
            "upgrade libraries",
        ),
    ),
    Capability(
        id="release_readiness",
        domain="engineering",
        title="Assess release readiness",
        description="Check code, open tickets and policy gates before shipping a release.",
        shape="diamond",
        providers=("skill.repo_scan", "skill.ticket_search", "skill.policy_check"),
        merge_provider="skill.summarize",
        depends_on=("dependency_audit",),
        triggers=("release readiness", "are we ready to ship", "ship checklist"),
        aliases=(
            "can we release today",
            "release checklist",
            "good to deploy",
        ),
    ),
    # People ----------------------------------------------------------------
    Capability(
        id="candidate_screen",
        domain="people",
        title="Screen a candidate",
        description="Pull the applicant's screening result and check it against hiring policy.",
        shape="chain",
        providers=("a2a.screening", "skill.policy_check", "skill.summarize"),
        triggers=("screen this candidate", "candidate screening", "review this applicant"),
        aliases=(
            "should we interview this person",
            "evaluate an applicant",
            "resume screen",
        ),
    ),
    Capability(
        id="onboarding_plan",
        domain="people",
        title="Build a new-hire onboarding plan",
        description="Assemble the first-week plan for a new hire from HRIS records.",
        shape="chain",
        providers=("skill.hris_read", "skill.summarize"),
        triggers=("onboarding plan", "onboard a new hire", "first week plan"),
        aliases=(
            "what does the new engineer need on day one",
            "new starter plan",
            "ramp plan for a hire",
        ),
    ),
    Capability(
        id="pto_policy_answer",
        domain="people",
        title="Answer a time-off policy question",
        description="Answer questions about the leave policy from the handbook.",
        shape="chain",
        providers=("skill.policy_check",),
        triggers=("pto policy", "time off policy", "how many vacation days"),
        aliases=(
            "parental leave policy",
            "can i carry over holiday",
            "holiday allowance",
            "unused holiday",
            "sick days",
        ),
    ),
)

REGISTRY_DOCUMENT = RegistryDocument(
    domains=DOMAINS,
    providers=PROVIDERS,
    capabilities=CAPABILITIES,
)


def load_seed_graph() -> CapabilityGraph:
    """Load and validate the Lumen Labs seed graph."""
    return load_registry(REGISTRY_DOCUMENT)
