"""The deepagents-backed provider — spec: graph-orchestrator-shapes.

A deep agent is just another provider. That is the claim under test: it obeys
the same execution contract as a two-line skill, lands in the same ledger, and
its failures degrade its branch like anyone else's.
"""

from __future__ import annotations

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from graph_router.app import build_demo_orchestrator
from graph_router.models import TaskEnvelope
from graph_router.skills import SkillRegistry


class StubChatModel(GenericFakeChatModel):
    """A fake chat model that a deep agent can actually be built on.

    `GenericFakeChatModel` has no `bind_tools`, and `create_deep_agent` binds
    its built-in tools at construction. Accepting the binding and ignoring it is
    what makes the agent answer directly and halt — which is the behaviour these
    tests want from a stub.
    """

    def bind_tools(self, tools, **kwargs):
        return self


def stub_model(reply: str = "Three competitors, all sourced.") -> StubChatModel:
    """A chat model that answers once and calls no tools, so the agent halts."""
    return StubChatModel(messages=iter([AIMessage(content=reply)] * 50))


def envelope(request: str) -> TaskEnvelope:
    return TaskEnvelope(
        correlation_id="corr-1", capability_id="market_scan", request=request
    )


async def test_deep_research_runs_the_agent_when_a_model_is_configured():
    skills = SkillRegistry(chat_model=stub_model("Kestrel, Datadog, Honeycomb."))

    output = await skills.invoke("deep_research", envelope("competitor landscape"))

    assert output["llm_backed"] is True
    assert "Kestrel" in output["findings"]
    assert output["source"] == "deep_research"


async def test_deep_research_degrades_deterministically_without_a_model():
    """No API key, no agent — but the result says so rather than pretending."""
    skills = SkillRegistry(chat_model=None)

    output = await skills.invoke("deep_research", envelope("competitor landscape"))

    assert output["llm_backed"] is False
    assert output["outline"], "the offline path still has to return something usable"
    assert "findings" not in output, "an outline must not masquerade as findings"


async def test_deep_agent_capability_runs_under_diamond():
    """`market_scan` fans out an external agent and the deep agent in parallel."""
    deployment = build_demo_orchestrator(chat_model=stub_model())
    try:
        result = await deployment.orchestrator.run(
            "run a market scan on the observability space"
        )
    finally:
        await deployment.aclose()

    assert result.capability_id == "market_scan"
    assert result.status == "ok"

    by_id = {e.provider_id: e for e in result.ledger}
    deep = by_id["skill.deep_research"]
    assert deep.shape == "diamond"
    assert deep.outcome == "ok"
    assert deep.provider_kind == "skill"
    assert deep.grant_type is None, "a local deep agent needs no OAuth token"

    # It ran alongside the external research vendor, not instead of it.
    assert by_id["a2a.market_intel"].outcome == "ok"
    assert by_id["a2a.market_intel"].grant_type is not None


async def test_deep_agent_failure_degrades_only_its_branch():
    class ExplodingModel:
        def __getattr__(self, name):
            raise RuntimeError("model backend unavailable")

    deployment = build_demo_orchestrator(chat_model=ExplodingModel())
    try:
        result = await deployment.orchestrator.run(
            "run a market scan on the observability space"
        )
    finally:
        await deployment.aclose()

    assert result.status == "partial"
    by_id = {e.provider_id: e for e in result.ledger}
    assert by_id["skill.deep_research"].outcome == "error"
    assert by_id["a2a.market_intel"].outcome == "ok"
    assert result.outputs, "the surviving branch still produced an answer"
