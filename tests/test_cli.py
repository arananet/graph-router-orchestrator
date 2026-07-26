"""The command-line entry point.

Thin, but it is the surface most people will touch first, and the exit codes
are contractual.
"""

from __future__ import annotations

import json

from graph_router.cli import main


def test_list_prints_the_capability_graph(capsys):
    assert main(["--list"]) == 0

    out = capsys.readouterr().out
    assert "lead_qualification" in out
    assert "diamond" in out
    assert "Revenue & Growth" in out


def test_no_arguments_prints_help(capsys):
    assert main([]) == 2
    assert "usage" in capsys.readouterr().out.lower()


def test_running_a_request_reports_the_ledger(capsys):
    assert main(["--no-llm", "qualify this lead from acme"]) == 0

    out = capsys.readouterr().out
    assert "lead_qualification" in out
    assert "a2a.enrichment" in out
    assert "auth=token-exchange" in out, "external calls must show their grant"
    assert "auth=local" in out, "local skills must be distinguishable"


def test_clarification_is_reported_without_running_anything(capsys):
    assert main(["--no-llm", "--explain", "can we afford hiring two more engineers"]) == 0

    out = capsys.readouterr().out
    assert "clarify" in out
    assert "Which of these did you mean?" in out
    assert "routing trace:" in out
    assert "deterministic gate not met" in out


def test_json_output_is_machine_readable(capsys):
    assert main(["--no-llm", "--json", "pipeline review for this week"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["capability_id"] == "pipeline_review"
    assert payload["route"]["strategy"] == "exact"
    assert len(payload["ledger"]) == 2


def test_json_output_never_contains_a_token(capsys):
    main(["--no-llm", "--json", "--user", "dani", "qualify this lead from acme"])

    out = capsys.readouterr().out
    assert "Bearer" not in out
    assert "access_token" not in out


# ── Graph tooling commands ─────────────────────────────────────────────────


def test_lint_command_passes_on_the_seed(capsys):
    assert main(["--lint"]) == 0
    assert "lint clean" in capsys.readouterr().out


def test_lint_command_fails_on_a_graph_with_errors(tmp_path, capsys):
    """Exit code is what CI gates on, so it has to track the findings."""
    from graph_router.models import (
        Capability,
        Domain,
        RegistryDocument,
        SkillProvider,
    )
    from graph_router.registry_file import save_registry

    document = RegistryDocument(
        domains=(Domain(id="d", title="D"),),
        providers=(SkillProvider(id="s1", name="s1", handler="h"),),
        capabilities=(
            Capability(id="narrow", domain="d", title="Narrow", description="",
                       shape="chain", providers=("s1",), triggers=("invoice",),
                       aliases=("invoice single",)),
            Capability(id="wide", domain="d", title="Wide", description="",
                       shape="chain", providers=("s1",),
                       triggers=("invoice reconciliation report",),
                       aliases=("reconcile invoice",)),
        ),
    )
    path = save_registry(document, tmp_path / "g.yaml")

    assert main(["--lint", "--registry", str(path)]) == 1
    assert "error" in capsys.readouterr().out


def test_lint_json_output_is_machine_readable(capsys):
    assert main(["--lint", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_registry_flag_loads_a_file(tmp_path, capsys):
    from graph_router.registry_file import export_graph
    from graph_router.seed import load_seed_graph

    path = export_graph(load_seed_graph(), tmp_path / "seed.yaml")

    assert main(["--list", "--registry", str(path)]) == 0
    assert "lead_qualification" in capsys.readouterr().out


def test_bad_registry_path_is_reported_not_raised(tmp_path, capsys):
    assert main(["--list", "--registry", str(tmp_path / "nope.yaml")]) == 1
    assert "✗" in capsys.readouterr().out


def test_card_command_emits_our_agent_card(capsys):
    assert main(["--card", "https://router.lumen.example/a2a"]) == 0

    card = json.loads(capsys.readouterr().out)
    assert card["url"] == "https://router.lumen.example/a2a"
    assert {s["id"] for s in card["skills"]} >= {"market_scan", "lead_qualification"}
    assert "market scan" in next(
        s for s in card["skills"] if s["id"] == "market_scan"
    )["examples"]


def test_discover_command_reports_without_registering(monkeypatch, capsys):
    import httpx

    from tests.test_discovery import CARD, HOST, host_serving

    client, _ = host_serving(CARD)
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: client)

    assert main(["--discover", HOST]) == 0

    out = capsys.readouterr().out
    assert "Zephyr Invoicing" in out
    assert "look up an invoice" in out
    assert "Nothing was added" in out


def test_discover_command_reports_a_missing_card(monkeypatch, capsys):
    import httpx

    from tests.test_discovery import CARD, HOST, host_serving

    client, _ = host_serving(CARD, paths=())
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: client)

    assert main(["--discover", HOST]) == 1
    assert "no agent card found" in capsys.readouterr().out
