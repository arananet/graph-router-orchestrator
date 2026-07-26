"""Reading and writing the capability graph as a file.

The graph is data, so it should live in a file a person can read and a tool can
edit — not in Python source that a wizard would have to rewrite. Loading goes
through the same `RegistryDocument` model as the in-repo seed, so a
file-authored graph gets identical validation.

Saving is deliberately boring: defaults omitted, field order taken from the
schema rather than the alphabet, no timestamps. A config file that churns on
every write cannot be reviewed in a diff, which defeats the point of having it
in version control.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from .errors import RegistryError
from .models import RegistryDocument
from .registry import CapabilityGraph, load_registry

YAML_SUFFIXES = {".yaml", ".yml"}
JSON_SUFFIXES = {".json"}


def _format_for(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in YAML_SUFFIXES:
        return "yaml"
    if suffix in JSON_SUFFIXES:
        return "json"
    raise RegistryError(
        f"cannot infer a registry format from {path.name!r}: expected one of "
        f"{', '.join(sorted(YAML_SUFFIXES | JSON_SUFFIXES))}"
    )


def dump_document(document: RegistryDocument) -> dict[str, Any]:
    """The document as plain data, with defaulted fields left out.

    `exclude_defaults` is what keeps the file showing only what was actually
    configured, and is why adding one capability produces a one-block diff.

    The one field that must survive it is `kind`: it carries a default, so
    `exclude_defaults` drops it, but it is also the union discriminator, so
    without it the file cannot be loaded back. Restoring it here keeps the
    round-trip closed.
    """
    data = document.model_dump(exclude_defaults=True, mode="json")
    for dumped, provider in zip(data.get("providers", []), document.providers):
        dumped["kind"] = provider.kind
    return data


def save_registry(document: RegistryDocument, path: str | Path) -> Path:
    """Write `document` to `path`, choosing the format from the suffix."""
    path = Path(path)
    data = dump_document(document)

    if _format_for(path) == "json":
        text = json.dumps(data, indent=2, sort_keys=False) + "\n"
    else:
        text = yaml.safe_dump(
            data,
            sort_keys=False,       # schema order reads better than alphabetical
            default_flow_style=False,
            allow_unicode=True,
            width=88,
        )

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def load_document(path: str | Path) -> RegistryDocument:
    """Parse a registry file into a document, without building the graph."""
    path = Path(path)
    fmt = _format_for(path)

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RegistryError(f"could not read registry file {path}: {exc}") from exc

    try:
        data = json.loads(text) if fmt == "json" else yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise RegistryError(f"registry file {path} is not valid {fmt}: {exc}") from exc

    if not isinstance(data, dict):
        raise RegistryError(
            f"registry file {path} must contain a mapping with domains, "
            f"providers and capabilities"
        )

    try:
        return RegistryDocument.model_validate(data)
    except Exception as exc:
        # `extra="forbid"` on the models means a client secret written into the
        # file surfaces here rather than being silently carried around.
        raise RegistryError(f"registry file {path} is invalid: {exc}") from exc


def load_registry_file(path: str | Path) -> CapabilityGraph:
    """Load and fully validate a capability graph from a file."""
    path = Path(path)
    try:
        return load_registry(load_document(path))
    except RegistryError as exc:
        if str(path) in str(exc):
            raise
        raise RegistryError(f"{path}: {exc}") from exc


def export_graph(graph: CapabilityGraph, path: str | Path) -> Path:
    """Write an already-loaded graph back out to a file."""
    return save_registry(graph.document, path)


__all__ = [
    "dump_document",
    "export_graph",
    "load_document",
    "load_registry_file",
    "save_registry",
]
