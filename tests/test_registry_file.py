"""Registry serialisation — spec: registry-file-format."""

from __future__ import annotations

import json

import pytest

from graph_router.errors import RegistryError
from graph_router.models import Capability, Domain, RegistryDocument, SkillProvider
from graph_router.registry_file import (
    export_graph,
    load_document,
    load_registry_file,
    save_registry,
)
from graph_router.seed import REGISTRY_DOCUMENT, load_seed_graph


def test_yaml_round_trip_is_lossless(tmp_path):
    path = save_registry(REGISTRY_DOCUMENT, tmp_path / "graph.yaml")

    reloaded = load_document(path)

    assert reloaded == REGISTRY_DOCUMENT


def test_save_is_byte_stable(tmp_path):
    first = save_registry(REGISTRY_DOCUMENT, tmp_path / "a.yaml").read_bytes()
    second = save_registry(REGISTRY_DOCUMENT, tmp_path / "b.yaml").read_bytes()

    assert first == second, "a file that churns on every write is unreviewable"


def test_defaults_are_omitted(tmp_path):
    document = RegistryDocument(
        domains=(Domain(id="d", title="D"),),
        providers=(SkillProvider(id="s1", name="s1", handler="h"),),
        capabilities=(
            Capability(
                id="c1", domain="d", title="C1", description="",
                shape="chain", providers=("s1",), triggers=("do the thing",),
            ),
        ),
    )

    text = save_registry(document, tmp_path / "g.yaml").read_text()

    assert "aliases" not in text
    assert "depends_on" not in text
    assert "merge_provider" not in text
    # The discriminator carries a default but must survive, or the file will
    # not load back.
    assert "kind: skill" in text


def test_discriminator_survives_the_round_trip(tmp_path):
    path = save_registry(REGISTRY_DOCUMENT, tmp_path / "g.yaml")

    graph = load_registry_file(path)

    kinds = {p.kind for p in graph.providers.values()}
    assert kinds == {"skill", "a2a"}


def test_seed_exports_and_reloads_identically(tmp_path):
    original = load_seed_graph()

    reloaded = load_registry_file(export_graph(original, tmp_path / "seed.yaml"))

    assert reloaded.lexicon() == original.lexicon()
    assert set(reloaded.capabilities) == set(original.capabilities)
    assert set(reloaded.providers) == set(original.providers)
    assert set(reloaded.domains) == set(original.domains)


def test_json_format_is_supported(tmp_path):
    path = save_registry(REGISTRY_DOCUMENT, tmp_path / "graph.json")

    assert json.loads(path.read_text())["domains"]
    assert load_document(path) == REGISTRY_DOCUMENT


def test_unknown_suffix_is_rejected(tmp_path):
    with pytest.raises(RegistryError, match="format"):
        save_registry(REGISTRY_DOCUMENT, tmp_path / "graph.txt")


def test_invalid_file_raises_registry_error_with_path(tmp_path):
    path = tmp_path / "broken.yaml"
    path.write_text(
        "domains:\n- id: d\n  title: D\n"
        "providers: []\n"
        "capabilities:\n"
        "- id: c1\n  domain: d\n  title: C\n  description: ''\n"
        "  shape: chain\n  providers: [nope]\n  triggers: [do it]\n"
    )

    with pytest.raises(RegistryError) as excinfo:
        load_registry_file(path)

    assert "broken.yaml" in str(excinfo.value)
    assert "nope" in str(excinfo.value)


def test_malformed_yaml_is_rejected(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("domains: [unclosed\n")

    with pytest.raises(RegistryError, match="not valid yaml"):
        load_registry_file(path)


def test_secret_value_in_file_is_rejected(tmp_path):
    """The schema has no field for a secret; the failure must still be legible."""
    path = tmp_path / "leaky.yaml"
    path.write_text(
        "domains:\n- id: d\n  title: D\n"
        "providers:\n"
        "- id: a2a.x\n  kind: a2a\n  name: X\n  vendor: V\n"
        "  endpoint: https://x.example/a2a\n"
        "  token_audience: https://x.example\n"
        "  required_scopes: [x:read]\n"
        "  client_id: c\n  client_secret_env: X_SECRET\n"
        "  client_secret: hunter2\n"
        "capabilities: []\n"
    )

    with pytest.raises(RegistryError) as excinfo:
        load_registry_file(path)

    assert "client_secret" in str(excinfo.value)


def test_saved_file_contains_no_secret_values(tmp_path):
    text = save_registry(REGISTRY_DOCUMENT, tmp_path / "g.yaml").read_text()

    assert "CLIENT_SECRET" in text, "the env var *name* is configuration"
    assert "hunter2" not in text
    assert "client_secret:" not in text


def test_adding_a_capability_produces_a_minimal_diff(tmp_path):
    before = save_registry(REGISTRY_DOCUMENT, tmp_path / "before.yaml").read_text()

    extended = REGISTRY_DOCUMENT.model_copy(
        update={
            "capabilities": (
                *REGISTRY_DOCUMENT.capabilities,
                Capability(
                    id="new_thing", domain="revenue", title="New thing",
                    description="", shape="chain", providers=("skill.summarize",),
                    triggers=("do the new thing",),
                ),
            )
        }
    )
    after = save_registry(extended, tmp_path / "after.yaml").read_text()

    before_lines = before.splitlines()
    after_lines = after.splitlines()

    # The real property: nothing that already existed moved or changed, and the
    # new capability appended a small, self-contained block.
    assert after_lines[: len(before_lines)] == before_lines
    appended = after_lines[len(before_lines) :]
    assert appended and len(appended) <= 12, appended
    assert any("new_thing" in line for line in appended)
