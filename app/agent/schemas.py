from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

AgentIntent = Literal[
    "reattempt",
    "address_update",
    "prepaid",
    "rto",
    "opt_out",
    "close_politely",
    "redirect",
    "no_promise",
    "clarify",
]

SupportedLanguage = Literal["en", "hinglish", "hi", "ta"]


class AgentTurnOutput(BaseModel):
    """Structured JSON output contract returned by the LLM on each customer turn."""

    intent: AgentIntent
    detected_language: SupportedLanguage
    confirms_pending: bool = False
    wants_pivot: bool = False
    day_offset: int | None = None
    date_iso: str | None = None
    slot: str | None = None
    note: str | None = None
    rto_reason: str | None = None
    empathy_prefix: str = ""
    reply_text: str


# Alias matching state-machine framing terminology
LlmDecision = AgentTurnOutput


@dataclass
class LlmTurnResult:
    output: AgentTurnOutput
    tokens_in: int = 0
    tokens_out: int = 0
    cost_inr: float = 0.0
