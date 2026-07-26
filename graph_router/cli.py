"""Command-line entry point for the Lumen Labs demo deployment.

    graph-router "qualify this lead from acme"
    graph-router --explain "can we afford hiring two more engineers"
    graph-router --list
    graph-router --lint                       # check the graph routes cleanly
    graph-router --wizard --registry my.yaml  # build or extend a graph
    graph-router --discover https://agents.vendor.example
    graph-router --card https://router.internal/a2a

Everything runs against the in-process mock IdP and mock vendor agents, so no
credentials and no network access are needed. Set ANTHROPIC_API_KEY to enable
the LLM tie-breaker for requests the graph cannot resolve on its own.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx

from .app import build_demo_orchestrator
from .discovery import DiscoveryError, build_agent_card, discover_agent
from .errors import RegistryError
from .lint import LintReport, lint_graph
from .llm import default_tie_breaker
from .mocks import user_subject_token
from .models import RouteDecision, RunResult
from .registry import CapabilityGraph
from .registry_file import load_registry_file
from .seed import load_seed_graph
from .wizard import WizardSession, run_wizard


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="graph-router",
        description="Route a request across Lumen Labs' skills and A2A agents.",
    )
    parser.add_argument("request", nargs="?", help="the request to route")
    parser.add_argument(
        "--user", default="priya", help="end user to act on behalf of (default: priya)"
    )
    parser.add_argument(
        "--explain", action="store_true", help="show the full routing trace"
    )
    parser.add_argument(
        "--list", action="store_true", help="list the capability graph and exit"
    )
    parser.add_argument("--json", action="store_true", help="emit JSON instead of text")
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="never consult the LLM tie-breaker, even if a key is configured",
    )
    parser.add_argument(
        "--registry",
        metavar="PATH",
        help="load the capability graph from a YAML/JSON file instead of the seed",
    )
    parser.add_argument(
        "--lint", action="store_true", help="lint the capability graph and exit"
    )
    parser.add_argument(
        "--wizard", action="store_true", help="interactively build or extend a graph"
    )
    parser.add_argument(
        "--discover",
        metavar="URL",
        help="fetch an agent's card from its well-known URL and show the proposal",
    )
    parser.add_argument(
        "--card",
        metavar="URL",
        help="print this orchestrator's own agent card, served at the given URL",
    )
    return parser


def load_graph(path: str | None) -> CapabilityGraph:
    return load_registry_file(path) if path else load_seed_graph()


def print_graph(graph: CapabilityGraph) -> None:
    for domain_id, domain in graph.domains.items():
        print(f"\n{domain.title}  [{domain_id}]")
        for capability in graph.capabilities.values():
            if capability.domain != domain_id:
                continue
            providers = ", ".join(p.id for p in graph.providers_for(capability.id))
            print(f"  {capability.id:24s} {capability.shape:8s} {capability.title}")
            print(f"  {'':24s} {'':8s} providers: {providers}")


def print_result(result: RunResult, *, explain: bool) -> None:
    route = result.route
    print(f"status      {result.status}")
    print(f"capability  {result.capability_id or '—'}")
    print(f"strategy    {route.strategy}  (confidence {route.confidence})")

    if result.status == "clarify":
        print(f"\n{route.question}")
        for option in route.options:
            print(f"  • {option}")
    else:
        print(f"\nsteps ({len(result.ledger)}, cost {result.total_cost}):")
        for entry in result.ledger:
            grant = entry.grant_type.rsplit(":", 1)[-1] if entry.grant_type else "local"
            print(
                f"  {entry.outcome:8s} {entry.shape:8s} {entry.provider_id:22s} "
                f"{entry.duration_ms:7.1f}ms  auth={grant}"
            )
        if result.outputs:
            print("\noutput:")
            print(json.dumps(result.outputs, indent=2, default=str)[:2000])

    if explain:
        print_trace(route)


def print_trace(route: RouteDecision) -> None:
    print("\nrouting trace:")
    for candidate in route.trace.candidates[:6]:
        signals = ", ".join(candidate.signals[:6])
        print(f"  {candidate.score:6.3f}  {candidate.capability_id:24s} {signals}")
    if route.trace.shortlist:
        print(f"  shortlist: {', '.join(route.trace.shortlist)}")
    for note in route.trace.notes:
        print(f"  note: {note}")


def print_lint(report: LintReport) -> None:
    if not report.findings:
        print("✓ lint clean")
        return
    for finding in (*report.errors, *report.warnings):
        print(f"  {finding}")
    print(f"\n{len(report.errors)} error(s), {len(report.warnings)} warning(s)")


async def run(args: argparse.Namespace) -> int:
    tie_breaker = None if args.no_llm else default_tie_breaker()
    deployment = build_demo_orchestrator(tie_breaker=tie_breaker)
    try:
        result = await deployment.orchestrator.run(
            args.request, subject_token=user_subject_token(args.user)
        )
    finally:
        await deployment.aclose()

    if args.json:
        print(result.model_dump_json(indent=2))
    else:
        print_result(result, explain=args.explain)
    return 0 if result.status not in {"failed"} else 1


async def run_lint(args: argparse.Namespace) -> int:
    report = await lint_graph(load_graph(args.registry))
    if args.json:
        print(
            json.dumps(
                [f.__dict__ for f in report.findings], indent=2, default=str
            )
        )
    else:
        print_lint(report)
    # Errors fail the command so CI can gate on it; warnings are advice.
    return 0 if report.ok else 1


async def run_discover(args: argparse.Namespace) -> int:
    graph = load_graph(args.registry)
    async with httpx.AsyncClient() as http:
        try:
            proposal = await discover_agent(args.discover, http=http, graph=graph)
        except DiscoveryError as exc:
            print(f"✗ {exc}")
            return 1

    print(proposal.summary)
    print(f"trusted     {proposal.trusted}")
    if proposal.dropped_scopes:
        print(f"dropped     {', '.join(proposal.dropped_scopes)}")
    for warning in proposal.warnings:
        print(f"  ! {warning}")
    if proposal.suggested_triggers:
        print("\nsuggested triggers:")
        for phrase in proposal.suggested_triggers:
            print(f"  • {phrase}")
    for phrase in proposal.rejected_triggers:
        print(f"  ✗ {phrase}")
    print("\nNothing was added — use --wizard to register this agent.")
    return 0


def run_card(args: argparse.Namespace) -> int:
    card = build_agent_card(load_graph(args.registry), url=args.card)
    print(card.model_dump_json(indent=2, exclude_none=True))
    return 0


async def run_wizard_session(args: argparse.Namespace) -> int:
    document = None
    if args.registry and Path(args.registry).exists():
        document = load_registry_file(args.registry).document

    async with httpx.AsyncClient() as http:
        session = WizardSession(http=http)
        if document is not None:
            session.document = document
            print(f"loaded {args.registry}")
        await run_wizard(session)

    if session.dirty and args.registry:
        print(f"note: unsaved changes — 'save {args.registry}' inside the wizard")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.list:
            print_graph(load_graph(args.registry))
            return 0
        if args.lint:
            return asyncio.run(run_lint(args))
        if args.card:
            return run_card(args)
        if args.discover:
            return asyncio.run(run_discover(args))
        if args.wizard:
            return asyncio.run(run_wizard_session(args))
    except RegistryError as exc:
        print(f"✗ {exc}")
        return 1

    if not args.request:
        build_parser().print_help()
        return 2
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
