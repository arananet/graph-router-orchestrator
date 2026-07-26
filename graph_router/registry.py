"""Loading and validation of the capability graph.

Validation is fail-fast and total: every cross-reference is resolved at load
time, so by the time the router or the orchestrator touches a graph, no lookup
can miss. A silently dropped edge would become a silently unroutable intent,
which is far harder to debug than a startup crash.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from .errors import RegistryError
from .models import (
    A2AProvider,
    Capability,
    Domain,
    Provider,
    RegistryDocument,
    SkillProvider,
)

_WORD = re.compile(r"[a-z0-9']+")


def normalize(text: str) -> str:
    """Lowercase and collapse to single-spaced word tokens.

    Shared by the loader and the router so a phrase indexed at load time and a
    phrase matched at request time go through exactly the same transformation.
    """
    return " ".join(_WORD.findall(text.lower()))


def tokenize(text: str) -> list[str]:
    return _WORD.findall(text.lower())


class CapabilityGraph:
    """An immutable, validated capability graph with O(1) node lookup."""

    def __init__(self, document: RegistryDocument) -> None:
        self._document = document
        self._domains: dict[str, Domain] = {d.id: d for d in document.domains}
        self._providers: dict[str, Provider] = {p.id: p for p in document.providers}
        self._capabilities: dict[str, Capability] = {
            c.id: c for c in document.capabilities
        }
        self._lexicon: dict[str, str] = {}
        self._validate()

    # ── Accessors ──────────────────────────────────────────────────────────

    @property
    def document(self) -> RegistryDocument:
        """The validated source document, for serialisation back to a file."""
        return self._document

    @property
    def domains(self) -> dict[str, Domain]:
        return dict(self._domains)

    @property
    def providers(self) -> dict[str, Provider]:
        return dict(self._providers)

    @property
    def capabilities(self) -> dict[str, Capability]:
        return dict(self._capabilities)

    def capability(self, capability_id: str) -> Capability:
        try:
            return self._capabilities[capability_id]
        except KeyError:
            raise RegistryError(f"unknown capability {capability_id!r}") from None

    def provider(self, provider_id: str) -> Provider:
        try:
            return self._providers[provider_id]
        except KeyError:
            raise RegistryError(f"unknown provider {provider_id!r}") from None

    def providers_for(self, capability_id: str) -> list[Provider]:
        """Every provider a capability can reach, in declaration order.

        Includes branch providers, the verifier and the merge provider, because
        callers use this to answer "what could this capability call?".
        """
        capability = self.capability(capability_id)
        return [self._providers[pid] for pid in _referenced_providers(capability)]

    def lexicon(self) -> dict[str, str]:
        """Every trigger phrase and alias in the graph, mapped to capability id."""
        return dict(self._lexicon)

    def dependency_order(self, capability_id: str) -> list[str]:
        """The transitive `depends_on` closure, topologically ordered, with
        `capability_id` last."""
        order: list[str] = []
        seen: set[str] = set()

        def visit(cid: str) -> None:
            if cid in seen:
                return
            seen.add(cid)
            for dependency in self.capability(cid).depends_on:
                visit(dependency)
            order.append(cid)

        visit(capability_id)
        return order

    # ── Validation ─────────────────────────────────────────────────────────

    def _validate(self) -> None:
        self._check_unique_ids()
        for capability in self._capabilities.values():
            self._check_domain(capability)
            self._check_provider_refs(capability)
            self._check_shape(capability)
            self._check_dependency_refs(capability)
        self._check_no_dependency_cycles()
        self._build_lexicon()

    def _check_unique_ids(self) -> None:
        for label, items, mapping in (
            ("domain", self._document.domains, self._domains),
            ("provider", self._document.providers, self._providers),
            ("capability", self._document.capabilities, self._capabilities),
        ):
            if len(items) != len(mapping):
                duplicates = _duplicates(item.id for item in items)
                raise RegistryError(
                    f"duplicate {label} id(s): {', '.join(sorted(duplicates))}"
                )

    def _check_domain(self, capability: Capability) -> None:
        if capability.domain not in self._domains:
            raise RegistryError(
                f"capability {capability.id!r} references unknown domain "
                f"{capability.domain!r}"
            )

    def _check_provider_refs(self, capability: Capability) -> None:
        for provider_id in _referenced_providers(capability):
            if provider_id not in self._providers:
                raise RegistryError(
                    f"capability {capability.id!r} references unknown provider "
                    f"{provider_id!r}"
                )

    def _check_shape(self, capability: Capability) -> None:
        shape = capability.shape
        if shape == "router":
            if len(capability.branches) < 2:
                raise RegistryError(
                    f"router capability {capability.id!r} needs at least 2 branches"
                )
            if capability.branches[-1].predicate != "always":
                raise RegistryError(
                    f"router capability {capability.id!r} must end with an "
                    f"'always' branch so every request has a destination"
                )
            for branch in capability.branches:
                if not branch.providers:
                    raise RegistryError(
                        f"branch {branch.name!r} of {capability.id!r} has no providers"
                    )
            return

        if not capability.providers:
            raise RegistryError(f"capability {capability.id!r} declares no providers")

        if shape == "diamond":
            if len(capability.providers) < 2:
                raise RegistryError(
                    f"diamond capability {capability.id!r} needs at least 2 "
                    f"parallel providers — use shape 'chain' for a single provider"
                )
            if capability.merge_provider is None:
                raise RegistryError(
                    f"diamond capability {capability.id!r} needs a merge_provider"
                )
        elif shape == "cycle" and capability.cycle is None:
            raise RegistryError(
                f"cycle capability {capability.id!r} needs a cycle config with "
                f"max_iterations and cost_budget"
            )
        elif shape != "cycle" and capability.cycle is not None:
            raise RegistryError(
                f"capability {capability.id!r} has shape {shape!r} but declares a "
                f"cycle config"
            )

    def _check_dependency_refs(self, capability: Capability) -> None:
        for dependency in capability.depends_on:
            if dependency not in self._capabilities:
                raise RegistryError(
                    f"capability {capability.id!r} depends on unknown capability "
                    f"{dependency!r}"
                )

    def _check_no_dependency_cycles(self) -> None:
        WHITE, GREY, BLACK = 0, 1, 2
        colour = dict.fromkeys(self._capabilities, WHITE)
        stack: list[str] = []

        def visit(cid: str) -> None:
            colour[cid] = GREY
            stack.append(cid)
            for dependency in self._capabilities[cid].depends_on:
                if colour[dependency] == GREY:
                    cycle = stack[stack.index(dependency) :] + [dependency]
                    raise RegistryError(
                        f"depends_on cycle: {' -> '.join(cycle)}"
                    )
                if colour[dependency] == WHITE:
                    visit(dependency)
            stack.pop()
            colour[cid] = BLACK

        for cid in self._capabilities:
            if colour[cid] == WHITE:
                visit(cid)

    def _build_lexicon(self) -> None:
        for capability in self._capabilities.values():
            phrases = capability.triggers + capability.aliases
            if not phrases:
                raise RegistryError(
                    f"capability {capability.id!r} has no triggers — it would be "
                    f"unroutable"
                )
            for phrase in phrases:
                key = normalize(phrase)
                if not key:
                    raise RegistryError(
                        f"capability {capability.id!r} has an empty trigger phrase"
                    )
                owner = self._lexicon.get(key)
                if owner is not None and owner != capability.id:
                    raise RegistryError(
                        f"trigger phrase {phrase!r} is claimed by both "
                        f"{owner!r} and {capability.id!r} — one phrase must "
                        f"resolve to exactly one capability"
                    )
                self._lexicon[key] = capability.id


def _referenced_providers(capability: Capability) -> list[str]:
    """Every provider id a capability mentions, deduplicated, in declared order."""
    referenced = list(capability.providers)
    for branch in capability.branches:
        referenced.extend(branch.providers)
    if capability.verifier:
        referenced.append(capability.verifier)
    if capability.merge_provider:
        referenced.append(capability.merge_provider)
    seen: set[str] = set()
    return [pid for pid in referenced if not (pid in seen or seen.add(pid))]


def _duplicates(ids: Iterable[str]) -> set[str]:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for value in ids:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    return duplicates


def load_registry(document: RegistryDocument | dict) -> CapabilityGraph:
    """Validate a registry document and return an immutable graph.

    Raises `RegistryError` on any structural problem. Pydantic validation errors
    (wrong types, forbidden fields) are also surfaced as `RegistryError` so
    callers have one exception type to catch at startup.
    """
    if isinstance(document, dict):
        try:
            document = RegistryDocument.model_validate(document)
        except Exception as exc:  # pydantic.ValidationError and friends
            raise RegistryError(f"registry document is invalid: {exc}") from exc
    return CapabilityGraph(document)


__all__ = [
    "A2AProvider",
    "CapabilityGraph",
    "SkillProvider",
    "load_registry",
    "normalize",
    "tokenize",
]
