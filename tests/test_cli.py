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
