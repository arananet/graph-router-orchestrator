"""Interactive authoring for the capability graph.

Writing a graph by hand means holding several invariants at once: trigger
phrases must be unique, a diamond needs a merge provider, a router needs a
terminal `always` branch, and — the one nobody remembers — a new capability
must not be lexically ambiguous with one that already exists. The registry
catches the structural mistakes at load time. The routing mistakes it cannot
catch at all.

So the wizard runs both checks on every mutation, and owns no validation logic
of its own: `load_registry` for structure, `lint_graph` for routability,
`discover_agent` for external agents. A graph built here and a graph written by
hand are therefore checked identically.

The split between `WizardSession` and the interactive shell is what makes the
non-interactive path free rather than a parallel implementation — the session
holds all the behaviour, and `run_wizard` only prompts and formats.

One deliberate asymmetry: a structural error is refused outright, while an
ambiguity warning can be overridden with confirmation. Two capabilities really
can be close, with the LLM tie-breaker there to separate them, so the wizard's
job is to make sure the author knows — not to forbid it.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .discovery import AgentProposal, DiscoveryError, discover_agent
from .errors import RegistryError
from .lint import Finding, LintReport, lint_graph
from .models import (
    A2AProvider,
    Branch,
    Capability,
    CycleConfig,
    Domain,
    RegistryDocument,
    SkillProvider,
)
from .registry import CapabilityGraph, load_registry, normalize
from .registry_file import save_registry

EMPTY = RegistryDocument(domains=(), providers=(), capabilities=())

#: Lint codes that are expected to appear mid-authoring and resolve on their
#: own. A provider is necessarily an orphan between being declared and being
#: referenced, so gating on it would block every provider you add. `lint` still
#: reports these — they are only excluded from the confirmation gate, because a
#: prompt that fires every single time trains the author to ignore it.
TRANSIENT_CODES = frozenset({"orphan_provider"})


@dataclass
class Outcome:
    """What a mutation did, or why it refused to."""

    ok: bool
    message: str
    findings: tuple[Finding, ...] = ()
    needs_confirmation: bool = False

    def __str__(self) -> str:
        prefix = "✓" if self.ok else ("?" if self.needs_confirmation else "✗")
        lines = [f"{prefix} {self.message}"]
        lines.extend(f"    {finding}" for finding in self.findings)
        return "\n".join(lines)


@dataclass
class WizardSession:
    """An editable capability graph that validates and lints on every change."""

    document: RegistryDocument = EMPTY
    http: httpx.AsyncClient | None = None
    approved_scopes: set[str] | None = None
    dirty: bool = False
    _baseline: tuple[Finding, ...] = field(default_factory=tuple)

    # ── Inspection ─────────────────────────────────────────────────────────

    def graph(self) -> CapabilityGraph:
        """The current document as a validated graph. Raises if it is broken."""
        return load_registry(self.document)

    async def lint(self) -> LintReport:
        try:
            return await lint_graph(self.graph())
        except RegistryError as exc:
            return LintReport(
                findings=(Finding("error", "invalid_graph", "document", str(exc)),)
            )

    def summary(self) -> str:
        counts = (
            f"{len(self.document.domains)} domain(s), "
            f"{len(self.document.providers)} provider(s), "
            f"{len(self.document.capabilities)} capability(ies)"
        )
        return counts + (" — unsaved changes" if self.dirty else "")

    # ── Mutations ──────────────────────────────────────────────────────────

    async def add_domain(
        self, domain_id: str, title: str, terms: Sequence[str] = ()
    ) -> Outcome:
        if any(d.id == domain_id for d in self.document.domains):
            return Outcome(False, f"domain {domain_id!r} already exists")
        domain = Domain(id=domain_id, title=title, terms=tuple(terms))
        return await self._commit(
            self.document.model_copy(
                update={"domains": (*self.document.domains, domain)}
            ),
            f"added domain {domain_id!r}",
        )

    async def add_skill_provider(
        self, provider_id: str, handler: str, name: str = "", unit_cost: int = 1
    ) -> Outcome:
        if any(p.id == provider_id for p in self.document.providers):
            return Outcome(False, f"provider {provider_id!r} already exists")
        provider = SkillProvider(
            id=provider_id, name=name or provider_id, handler=handler,
            unit_cost=unit_cost,
        )
        return await self._commit(
            self.document.model_copy(
                update={"providers": (*self.document.providers, provider)}
            ),
            f"added skill provider {provider_id!r}",
        )

    async def add_a2a_provider(self, provider: A2AProvider) -> Outcome:
        if any(p.id == provider.id for p in self.document.providers):
            return Outcome(False, f"provider {provider.id!r} already exists")
        return await self._commit(
            self.document.model_copy(
                update={"providers": (*self.document.providers, provider)}
            ),
            f"added A2A provider {provider.id!r}",
        )

    async def discover(self, base_url: str) -> AgentProposal:
        """Fetch a remote agent card. Adds nothing — the caller decides."""
        if self.http is None:
            raise DiscoveryError(
                "this session has no HTTP client, so discovery is unavailable"
            )
        graph = None
        try:
            graph = self.graph()
        except RegistryError:
            pass  # an incomplete graph just means no collision check yet
        return await discover_agent(
            base_url,
            http=self.http,
            graph=graph,
            approved_scopes=self.approved_scopes,
        )

    async def accept_proposal(
        self, proposal: AgentProposal, *, confirm_untrusted: bool = False
    ) -> Outcome:
        """Register a discovered agent, once someone has looked at it."""
        if not proposal.trusted and not confirm_untrusted:
            return Outcome(
                False,
                f"{proposal.provider.id!r} was flagged during discovery; "
                f"re-run with confirmation to accept it anyway",
                findings=tuple(
                    Finding("warn", "discovery", proposal.provider.id, w)
                    for w in proposal.warnings
                ),
                needs_confirmation=True,
            )
        return await self.add_a2a_provider(proposal.provider)

    async def add_capability(
        self,
        capability_id: str,
        *,
        domain: str,
        title: str,
        shape: str,
        triggers: Sequence[str],
        description: str = "",
        aliases: Sequence[str] = (),
        providers: Sequence[str] = (),
        verifier: str | None = None,
        merge_provider: str | None = None,
        branches: Sequence[Branch] = (),
        cycle: CycleConfig | None = None,
        depends_on: Sequence[str] = (),
        confirm_warnings: bool = False,
    ) -> Outcome:
        if any(c.id == capability_id for c in self.document.capabilities):
            return Outcome(False, f"capability {capability_id!r} already exists")

        claimed = self._claimed_phrases()
        for phrase in [*triggers, *aliases]:
            owner = claimed.get(normalize(phrase))
            if owner is not None:
                return Outcome(
                    False,
                    f"phrase {phrase!r} is already claimed by {owner!r} — "
                    f"one phrase must resolve to exactly one capability",
                )

        try:
            capability = Capability(
                id=capability_id,
                domain=domain,
                title=title,
                description=description,
                shape=shape,  # type: ignore[arg-type]
                triggers=tuple(triggers),
                aliases=tuple(aliases),
                providers=tuple(providers),
                verifier=verifier,
                merge_provider=merge_provider,
                branches=tuple(branches),
                cycle=cycle,
                depends_on=tuple(depends_on),
            )
        except Exception as exc:
            return Outcome(False, f"capability {capability_id!r} is invalid: {exc}")

        return await self._commit(
            self.document.model_copy(
                update={
                    "capabilities": (*self.document.capabilities, capability)
                }
            ),
            f"added capability {capability_id!r}",
            confirm_warnings=confirm_warnings,
        )

    def save(self, path: str | Path) -> Path:
        written = save_registry(self.document, path)
        self.dirty = False
        return written

    # ── Internals ──────────────────────────────────────────────────────────

    def _claimed_phrases(self) -> dict[str, str]:
        return {
            normalize(phrase): capability.id
            for capability in self.document.capabilities
            for phrase in (*capability.triggers, *capability.aliases)
        }

    async def _commit(
        self,
        candidate: RegistryDocument,
        message: str,
        *,
        confirm_warnings: bool = False,
    ) -> Outcome:
        """Validate, lint, then keep — or discard and leave the graph untouched.

        The document is only assigned on success, so a refused mutation cannot
        leave a half-applied change behind.
        """
        try:
            graph = load_registry(candidate)
        except RegistryError as exc:
            return Outcome(False, f"{message} — rejected: {exc}")

        report = await lint_graph(graph)
        if report.errors:
            return Outcome(
                False,
                f"{message} — rejected, it would break routing",
                findings=report.errors,
            )

        new_warnings = tuple(
            finding
            for finding in report.warnings
            if finding not in self._baseline and finding.code not in TRANSIENT_CODES
        )
        if new_warnings and not confirm_warnings:
            return Outcome(
                False,
                f"{message} — held back, it introduces routing warnings; "
                f"confirm to accept",
                findings=new_warnings,
                needs_confirmation=True,
            )

        self.document = candidate
        self._baseline = report.warnings
        self.dirty = True
        return Outcome(True, message, findings=new_warnings)


# ── Interactive shell ──────────────────────────────────────────────────────

HELP = """\
commands:
  show                          current graph summary
  domain <id> <title>           add a business domain
  skill <id> <handler> [name]   add a local skill provider
  discover <base-url>           fetch an agent card and offer to add it
  capability                    add a capability (guided)
  lint                          run the routing lint
  save <path.yaml>              write the graph to a file
  help                          this list
  quit                          exit
"""

SHAPES = ("chain", "diamond", "router", "cycle")


async def run_wizard(
    session: WizardSession,
    *,
    prompt: Callable[[str], str] = input,
    echo: Callable[[str], Any] = print,
) -> WizardSession:
    """Drive `session` from a prompt callable.

    `prompt` is injected so a scripted session can feed answers from a list,
    which is what makes the interactive path testable rather than a second
    implementation.
    """
    echo("graph-router wizard — 'help' for commands, 'quit' to exit")
    echo(session.summary())

    while True:
        try:
            raw = prompt("> ").strip()
        except (EOFError, KeyboardInterrupt):
            echo("")
            return session
        if not raw:
            continue

        try:
            parts = shlex.split(raw)
        except ValueError as exc:
            echo(f"✗ could not parse that: {exc}")
            continue

        command, args = parts[0].lower(), parts[1:]

        if command in {"quit", "exit"}:
            if session.dirty:
                echo("! unsaved changes — 'save <path>' before leaving to keep them")
            return session
        if command == "help":
            echo(HELP)
        elif command == "show":
            echo(session.summary())
            _show_graph(session, echo)
        elif command == "lint":
            _report(await session.lint(), echo)
        elif command == "domain":
            if len(args) < 2:
                echo("✗ usage: domain <id> <title>")
                continue
            echo(str(await session.add_domain(args[0], " ".join(args[1:]))))
        elif command == "skill":
            if len(args) < 2:
                echo("✗ usage: skill <id> <handler> [name]")
                continue
            echo(
                str(
                    await session.add_skill_provider(
                        args[0], args[1], " ".join(args[2:])
                    )
                )
            )
        elif command == "discover":
            if not args:
                echo("✗ usage: discover <base-url>")
                continue
            await _discover(session, args[0], prompt, echo)
        elif command == "capability":
            await _add_capability(session, prompt, echo)
        elif command == "save":
            if not args:
                echo("✗ usage: save <path.yaml>")
                continue
            try:
                echo(f"✓ wrote {session.save(args[0])}")
            except (RegistryError, OSError) as exc:
                echo(f"✗ could not save: {exc}")
        else:
            echo(f"✗ unknown command {command!r} — 'help' for the list")


def _show_graph(session: WizardSession, echo: Callable[[str], Any]) -> None:
    for capability in session.document.capabilities:
        echo(
            f"  {capability.id:24s} {capability.shape:8s} "
            f"[{capability.domain}] {capability.title}"
        )
    for provider in session.document.providers:
        echo(f"  {provider.id:24s} {provider.kind}")


def _report(report: LintReport, echo: Callable[[str], Any]) -> None:
    if not report.findings:
        echo("✓ lint clean")
        return
    for finding in report.errors:
        echo(f"  {finding}")
    for finding in report.warnings:
        echo(f"  {finding}")
    echo(f"{len(report.errors)} error(s), {len(report.warnings)} warning(s)")


def _yes(prompt: Callable[[str], str], question: str) -> bool:
    return prompt(f"{question} [y/N] ").strip().lower() in {"y", "yes"}


async def _discover(
    session: WizardSession,
    base_url: str,
    prompt: Callable[[str], str],
    echo: Callable[[str], Any],
) -> None:
    try:
        proposal = await session.discover(base_url)
    except DiscoveryError as exc:
        echo(f"✗ {exc}")
        return

    echo(f"  {proposal.summary}")
    for warning in proposal.warnings:
        echo(f"  ! {warning}")
    if proposal.suggested_triggers:
        echo(f"  suggested triggers: {', '.join(proposal.suggested_triggers[:6])}")

    if not _yes(prompt, "add this agent?"):
        echo("✗ not added")
        return

    confirm = proposal.trusted or _yes(prompt, "it was flagged above — add anyway?")
    echo(str(await session.accept_proposal(proposal, confirm_untrusted=confirm)))


async def _add_capability(
    session: WizardSession,
    prompt: Callable[[str], str],
    echo: Callable[[str], Any],
) -> None:
    capability_id = prompt("capability id: ").strip()
    domain = prompt("domain id: ").strip()
    title = prompt("title: ").strip()
    shape = prompt(f"shape {SHAPES}: ").strip().lower()
    if shape not in SHAPES:
        echo(f"✗ shape must be one of {', '.join(SHAPES)}")
        return
    triggers = [t.strip() for t in prompt("triggers (comma separated): ").split(",")]
    triggers = [t for t in triggers if t]
    if not triggers:
        echo("✗ a capability with no triggers is unroutable")
        return

    kwargs: dict[str, Any] = {}
    if shape == "router":
        kwargs["branches"] = _prompt_branches(prompt, echo)
        if not kwargs["branches"]:
            return
    else:
        providers = [p.strip() for p in prompt("providers (comma separated): ").split(",")]
        kwargs["providers"] = [p for p in providers if p]
        if shape == "diamond":
            kwargs["merge_provider"] = prompt("merge provider: ").strip() or None
        if shape == "cycle":
            kwargs["cycle"] = CycleConfig(
                max_iterations=int(prompt("max iterations: ").strip() or 3),
                cost_budget=int(prompt("cost budget: ").strip() or 20),
            )

    outcome = await session.add_capability(
        capability_id, domain=domain, title=title, shape=shape,
        triggers=triggers, description=prompt("description: ").strip(), **kwargs,
    )
    echo(str(outcome))

    if outcome.needs_confirmation and _yes(prompt, "accept despite the warnings?"):
        echo(
            str(
                await session.add_capability(
                    capability_id, domain=domain, title=title, shape=shape,
                    triggers=triggers, confirm_warnings=True, **kwargs
                )
            )
        )


def _prompt_branches(
    prompt: Callable[[str], str], echo: Callable[[str], Any]
) -> list[Branch]:
    branches: list[Branch] = []
    echo("  branches are tried in order; the last must use predicate 'always'")
    while True:
        name = prompt("  branch name (blank to finish): ").strip()
        if not name:
            break
        predicate = prompt("  predicate [always]: ").strip() or "always"
        providers = [
            p.strip() for p in prompt("  branch providers (comma): ").split(",")
        ]
        providers = [p for p in providers if p]
        if not providers:
            echo("  ✗ a branch needs at least one provider")
            continue
        branches.append(
            Branch(name=name, predicate=predicate, providers=tuple(providers))
        )
    return branches


__all__ = ["Outcome", "WizardSession", "run_wizard"]
