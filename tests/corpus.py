"""Labelled routing corpus — realistic requests a Lumen Labs employee would type.

Three buckets, because they test different layers and a single blended accuracy
number would hide which layer is actually carrying the load:

* `VERBATIM` — the request contains a registered trigger phrase. Must resolve
  via the `exact` strategy, with no LLM involved.
* `PARAPHRASE` — no registered phrase appears verbatim. Must still resolve
  deterministically, via the `lexical` strategy. This is the bucket that proves
  the scoring layer works rather than the substring matcher.
* `REFUSAL` — too vague, or outside the graph entirely. Must return `clarify`
  with no LLM configured. A router that never declines is one that misroutes
  silently, so these are assertions, not known failures.

When you add a capability to the registry, add rows to all three buckets in the
same PR — an uncovered capability is an untested route.
"""

from __future__ import annotations

#: (request, expected capability id)
VERBATIM: tuple[tuple[str, str], ...] = (
    ("qualify this lead from the website form", "lead_qualification"),
    ("can you score this prospect for me", "lead_qualification"),
    ("pipeline review for this week", "pipeline_review"),
    ("show me the open opportunities", "pipeline_review"),
    ("which accounts might cancel next quarter", "churn_risk_analysis"),
    ("run a market scan on the observability space", "market_scan"),
    ("triage this ticket from acme corp", "ticket_triage"),
    ("prepare an escalation for the northwind account", "escalation_brief"),
    ("which tickets missed sla last week", "sla_breach_report"),
    ("reconcile invoices against stripe", "invoice_reconciliation"),
    ("what is our burn rate right now", "runway_forecast"),
    ("verify payroll run for this month", "payroll_run_check"),
    ("production incident on the ingest service", "incident_triage"),
    ("run a security sweep of the codebase", "security_sweep"),
    ("dependency audit on the api repo", "dependency_audit"),
    ("release readiness for version 2.1", "release_readiness"),
    ("screen this candidate for the backend role", "candidate_screen"),
    ("onboarding plan for the new designer", "onboarding_plan"),
    ("what is the parental leave policy", "pto_policy_answer"),
    ("what is the cancellation risk on the enterprise tier", "churn_risk_analysis"),
    ("we have a bad outage affecting eu west", "incident_triage"),
    ("do a vulnerability scan ahead of soc2", "security_sweep"),
    ("are there any security holes in ingest", "security_sweep"),
    ("walk me through our release checklist", "release_readiness"),
    ("are we good to deploy this today", "release_readiness"),
    ("what is the holiday allowance here", "pto_policy_answer"),
)

#: (request, expected capability id) — no verbatim trigger present.
PARAPHRASE: tuple[tuple[str, str], ...] = (
    ("should we qualify the inbound lead from the form", "lead_qualification"),
    ("how would you score this inbound prospect", "lead_qualification"),
    ("how healthy is the pipeline right now", "pipeline_review"),
    ("what stage is each open deal in", "pipeline_review"),
    ("a few of our accounts have gone very quiet", "churn_risk_analysis"),
    ("their usage has dropped right off since the price change", "churn_risk_analysis"),
    ("i want to size up this market properly", "market_scan"),
    ("get me competitive intelligence on the observability vendors", "market_scan"),
    ("categorise the ticket that just came in", "ticket_triage"),
    ("route the incoming tickets from globex", "ticket_triage"),
    ("i need the account context ahead of a call", "escalation_brief"),
    ("pull customer background ahead of the northwind meeting", "escalation_brief"),
    ("were there late responses on any tickets this month", "sla_breach_report"),
    ("show me where response times were missed", "sla_breach_report"),
    ("we are seeing billing discrepancy reports again", "invoice_reconciliation"),
    ("compare the invoice totals against our ledger", "invoice_reconciliation"),
    ("how many months of cash do we have left", "runway_forecast"),
    ("check the payroll figures for accuracy before friday", "payroll_run_check"),
    ("are salaries correct on this run", "payroll_run_check"),
    ("the site appears broken for several customers", "incident_triage"),
    ("anything risky in the third party package tree", "dependency_audit"),
    ("which libraries should we upgrade", "dependency_audit"),
    ("evaluate the applicant who came through the careers page", "candidate_screen"),
    ("do a screen of this resume for the backend role", "candidate_screen"),
    ("put together a ramp plan for our new hire", "onboarding_plan"),
    ("i need a starter plan for the new designer", "onboarding_plan"),
    ("what happens to holiday i have not used", "pto_policy_answer"),
    ("how many sick day am i allowed", "pto_policy_answer"),
)

#: Genuinely ambiguous requests: two capabilities are plausible and the
#: deterministic layers cannot separate them. Without a tie-breaker these must
#: return `clarify`; with one, the LLM picks from this exact shortlist.
#: (request, the capability ids that must make up the shortlist)
AMBIGUOUS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("can we afford hiring two more engineers", ("runway_forecast", "onboarding_plan")),
)

#: Requests the router must decline rather than guess at.
REFUSAL: tuple[str, ...] = (
    "can you help me with the thing we discussed",
    "qwertyuiop asdfghjkl zxcvbnm",
    "book a table for six at the italian place",
    "do the needful",
    "sort this out before the end of the day",
    "translate the landing page into german",
)
