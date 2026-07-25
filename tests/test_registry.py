"""Registry validation — spec: graph-capability-registry."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from graph_router.errors import RegistryError
from graph_router.models import (
    A2AProvider,
    SkillProvider,
)
from graph_router.registry import load_registry
from graph_router.seed import load_seed_graph


def _document(**overrides) -> dict:
    base = {
        "domains": [{"id": "d", "title": "D"}],
        "providers": [{"kind": "skill", "id": "s1", "name": "s1", "handler": "h"}],
        "capabilities": [
            {
                "id": "c1",
                "domain": "d",
                "title": "C1",
                "description": "",
                "shape": "chain",
                "providers": ["s1"],
                "triggers": ["do c one"],
            }
        ],
    }
    base.update(overrides)
    return base


def test_registry_loads_seed():
    graph = load_seed_graph()

    assert len(graph.domains) >= 5
    assert len(graph.capabilities) >= 12
    kinds = {provider.kind for provider in graph.providers.values()}
    assert kinds == {"skill", "a2a"}

    # Node lookup is by id, and covers every declared capability.
    for capability_id in graph.capabilities:
        assert graph.capability(capability_id).id == capability_id
        assert graph.providers_for(capability_id)


def test_dangling_provider_reference_rejected():
    document = _document(
        capabilities=[
            {
                "id": "c1",
                "domain": "d",
                "title": "C1",
                "description": "",
                "shape": "chain",
                "providers": ["s1", "does.not.exist"],
                "triggers": ["do c one"],
            }
        ]
    )
    with pytest.raises(RegistryError) as excinfo:
        load_registry(document)

    message = str(excinfo.value)
    assert "c1" in message and "does.not.exist" in message


def test_dependency_cycle_rejected():
    document = _document(
        capabilities=[
            {
                "id": "a", "domain": "d", "title": "A", "description": "",
                "shape": "chain", "providers": ["s1"], "triggers": ["alpha"],
                "depends_on": ["b"],
            },
            {
                "id": "b", "domain": "d", "title": "B", "description": "",
                "shape": "chain", "providers": ["s1"], "triggers": ["bravo"],
                "depends_on": ["a"],
            },
        ]
    )
    with pytest.raises(RegistryError) as excinfo:
        load_registry(document)

    message = str(excinfo.value)
    assert "cycle" in message.lower()
    assert "a" in message and "b" in message


def test_a2a_provider_requires_oauth_fields():
    # An a2a provider without token_audience / required_scopes cannot be built.
    with pytest.raises(ValidationError):
        A2AProvider(
            id="a2a.x", name="X", vendor="V",
            endpoint="https://x.example/a2a",
            client_id="c", client_secret_env="X_SECRET",
        )

    # A skill provider must not carry transport or OAuth configuration.
    with pytest.raises(ValidationError):
        SkillProvider(
            id="skill.x", name="X", handler="h",
            endpoint="https://x.example/a2a",
        )

    complete = A2AProvider(
        id="a2a.x", name="X", vendor="V",
        endpoint="https://x.example/a2a",
        token_audience="https://x.example",
        required_scopes=("x:read",),
        client_id="c", client_secret_env="X_SECRET",
    )
    assert complete.required_scopes == ("x:read",)


def test_dependency_order_is_topological():
    document = _document(
        capabilities=[
            {"id": "base", "domain": "d", "title": "Base", "description": "",
             "shape": "chain", "providers": ["s1"], "triggers": ["base step"]},
            {"id": "mid", "domain": "d", "title": "Mid", "description": "",
             "shape": "chain", "providers": ["s1"], "triggers": ["mid step"],
             "depends_on": ["base"]},
            {"id": "top", "domain": "d", "title": "Top", "description": "",
             "shape": "chain", "providers": ["s1"], "triggers": ["top step"],
             "depends_on": ["mid"]},
        ]
    )
    graph = load_registry(document)

    order = graph.dependency_order("top")

    assert order == ["base", "mid", "top"]
    assert order[-1] == "top", "the requested capability must run last"


def test_dependency_order_on_seed_precedes_dependants():
    graph = load_seed_graph()

    order = graph.dependency_order("release_readiness")

    assert order.index("dependency_audit") < order.index("release_readiness")


def test_lexicon_covers_every_capability():
    graph = load_seed_graph()
    lexicon = graph.lexicon()

    covered = set(lexicon.values())
    assert covered == set(graph.capabilities), "every capability needs a trigger"

    # One phrase, one capability — enforced at load time, asserted here.
    assert len(lexicon) == len(set(lexicon))


def test_duplicate_trigger_phrase_across_capabilities_rejected():
    document = _document(
        capabilities=[
            {"id": "a", "domain": "d", "title": "A", "description": "",
             "shape": "chain", "providers": ["s1"], "triggers": ["same phrase"]},
            {"id": "b", "domain": "d", "title": "B", "description": "",
             "shape": "chain", "providers": ["s1"], "triggers": ["same phrase"]},
        ]
    )
    with pytest.raises(RegistryError, match="same phrase"):
        load_registry(document)


def test_diamond_without_merge_provider_rejected():
    document = _document(
        providers=[
            {"kind": "skill", "id": "s1", "name": "s1", "handler": "h"},
            {"kind": "skill", "id": "s2", "name": "s2", "handler": "h"},
        ],
        capabilities=[
            {"id": "c1", "domain": "d", "title": "C1", "description": "",
             "shape": "diamond", "providers": ["s1", "s2"], "triggers": ["fan out"]},
        ],
    )
    with pytest.raises(RegistryError, match="merge_provider"):
        load_registry(document)


def test_router_without_terminal_always_branch_rejected():
    document = _document(
        capabilities=[
            {"id": "c1", "domain": "d", "title": "C1", "description": "",
             "shape": "router", "triggers": ["branch it"],
             "branches": [
                 {"name": "a", "predicate": "critical_severity", "providers": ["s1"]},
                 {"name": "b", "predicate": "critical_severity", "providers": ["s1"]},
             ]},
        ]
    )
    with pytest.raises(RegistryError, match="always"):
        load_registry(document)


def test_cycle_without_limits_rejected():
    document = _document(
        capabilities=[
            {"id": "c1", "domain": "d", "title": "C1", "description": "",
             "shape": "cycle", "providers": ["s1"], "triggers": ["loop it"]},
        ]
    )
    with pytest.raises(RegistryError, match="cycle config"):
        load_registry(document)
