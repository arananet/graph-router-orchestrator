"""Command-line entry point for the Lumen Labs demo deployment.

    graph-router "qualify this lead from acme"
    graph-router --explain "can we afford hiring two more engineers"
    graph-router --list

Everything runs against the in-process mock IdP and mock vendor agents, so no
credentials and no network access are needed. Set ANTHROPIC_API_KEY to enable
the LLM tie-breaker for requests the graph cannot resolve on its own.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from .app import build_demo_orchestrator
from .llm import default_tie_breaker
from .mocks import user_subject_token
from .models import RouteDecision, RunResult
from .seed import load_seed_graph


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
    return parser


def print_graph() -> None:
    graph = load_seed_graph()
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


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.list:
        print_graph()
        return 0
    if not args.request:
        build_parser().print_help()
        return 2
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
