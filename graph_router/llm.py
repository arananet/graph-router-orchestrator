"""LLM tie-breaker — the non-deterministic layer, kept on a short leash.

This is only consulted when the deterministic layers in `intent` fail to
separate the field, and it is only ever shown the shortlist the graph already
produced. It cannot introduce a capability, and `IntentRouter` re-validates the
answer against the shortlist regardless of what this returns, so a hallucinated
id degrades to a clarification rather than a misroute.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, Field

from .intent import TieBreakOption

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-sonnet-4-6"

SYSTEM_PROMPT = """\
You disambiguate a user's request against a fixed list of capabilities.

Rules:
- Choose exactly one capability_id from the numbered list, or null.
- Return null when the request is genuinely ambiguous between options, or when
  none of them fit. Declining is the correct answer more often than guessing;
  a wrong choice silently runs the wrong automation against real systems.
- Never invent a capability_id that is not in the list.
"""


class TieBreakChoice(BaseModel):
    """Structured output schema for the tie-breaker."""

    capability_id: str | None = Field(
        default=None,
        description="The chosen capability id, or null to decline.",
    )
    reason: str = Field(default="", description="One short sentence of rationale.")


class AnthropicTieBreaker:
    """A `TieBreaker` backed by Claude via LangChain structured output."""

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        *,
        temperature: float = 0.0,
        llm: Any | None = None,
    ) -> None:
        # `llm` is a seam for tests: it takes an already-structured runnable so
        # the prompt construction and answer handling can be exercised without
        # an API key or a network call.
        if llm is not None:
            self._llm = llm
            return
        from langchain_anthropic import ChatAnthropic

        self._llm = ChatAnthropic(
            model=model, temperature=temperature
        ).with_structured_output(TieBreakChoice)

    async def choose(
        self, request: str, options: Sequence[TieBreakOption]
    ) -> str | None:
        catalogue = "\n".join(
            f"{i}. {option.capability_id} — {option.title}: {option.description}"
            for i, option in enumerate(options, start=1)
        )
        response = await self._llm.ainvoke(
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": f"Request:\n{request}\n\nCapabilities:\n{catalogue}",
                },
            ]
        )
        choice = (
            response
            if isinstance(response, TieBreakChoice)
            else TieBreakChoice.model_validate(response)
        )
        logger.debug("tie-breaker chose %s (%s)", choice.capability_id, choice.reason)
        return choice.capability_id


def default_tie_breaker() -> AnthropicTieBreaker | None:
    """An Anthropic tie-breaker when the environment can support one.

    Returns None rather than raising when no API key is configured: the router
    is designed to work without a tie-breaker, and an unconfigured environment
    should fall back to asking the user, not crash at startup.
    """
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        return AnthropicTieBreaker()
    except ImportError:
        logger.info(
            "langchain-anthropic is not installed; the router will ask for "
            "clarification instead of using an LLM tie-breaker"
        )
        return None
