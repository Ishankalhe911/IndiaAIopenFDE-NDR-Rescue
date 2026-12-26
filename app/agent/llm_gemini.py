from __future__ import annotations

import asyncio
import logging
import time
from typing import Protocol

import httpx
from google import genai
from google.genai import types

from app.agent.schemas import AgentTurnOutput, LlmTurnResult
from app.settings import Settings

logger = logging.getLogger(__name__)

_MAX_RETRIES = 3
_REQUEST_TIMEOUT_SECONDS = 20.0
_COOLDOWN_SECONDS = 1800.0  # 30 minutes on daily quota exhaustion or 404
_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

# Exact per-model INR rates per 1M tokens (~₹85/USD)
MODEL_PRICING_INR_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (25.50, 212.50),  # $0.30 / $2.50 per 1M
    "gemini-3.1-flash-lite": (21.25, 127.50),  # $0.25 / $1.50 per 1M
}


class LlmClient(Protocol):
    async def generate_turn(self, *, system_prompt: str, user_prompt: str) -> LlmTurnResult: ...


def get_model_rates_inr(model_name: str, settings: Settings) -> tuple[float, float]:
    """Return (input_inr_per_1m, output_inr_per_1m) for the actual serving model."""
    rates = MODEL_PRICING_INR_PER_1M.get(model_name.strip())
    if rates is not None:
        return rates
    return (settings.gemini_input_inr_per_1m, settings.gemini_output_inr_per_1m)


def _error_code(exc: Exception) -> int | None:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    return code if isinstance(code, int) else None


def _is_not_found_error(exc: Exception) -> bool:
    if _error_code(exc) == 404:
        return True
    msg = str(exc).lower()
    return "404" in msg and "not_found" in msg


def _is_daily_quota_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    if "429" not in msg and _error_code(exc) != 429 and "resource_exhausted" not in msg:
        return False
    return any(tok in msg for tok in ("perday", "daily", "quota_exceeded", "limit: 0"))


def _is_rate_limit_error(exc: Exception) -> bool:
    if _error_code(exc) == 429:
        return True
    msg = str(exc).lower()
    return "429" in msg or "resource_exhausted" in msg


def _is_retryable_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, httpx.TransportError)):
        return True
    code = _error_code(exc)
    if code in _RETRYABLE_STATUS_CODES:
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("429", "resource_exhausted", "500", "503", "unavailable"))


class GeminiLlmClient:
    """Async Gemini client with structured JSON output, per-model INR metering, and RPD failover."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: genai.Client | None = None
        self._cooldown_until: dict[str, float] = {}

    def _get_client(self) -> genai.Client:
        if self._client is None:
            self._client = genai.Client(api_key=self._settings.gemini_api_key)
        return self._client

    def _compute_cost_inr(self, model_name: str, tokens_in: int, tokens_out: int) -> float:
        in_rate, out_rate = get_model_rates_inr(model_name, self._settings)
        in_cost = (tokens_in / 1_000_000.0) * in_rate
        out_cost = (tokens_out / 1_000_000.0) * out_rate
        return round(in_cost + out_cost, 6)

    def _candidate_models(self) -> list[str]:
        now = time.monotonic()
        chain = self._settings.gemini_model_chain
        active = [m for m in chain if self._cooldown_until.get(m, 0.0) <= now]
        # If every model is cooled down, fall back to full chain rather than hard-failing immediately.
        return active if active else chain

    async def generate_turn(self, *, system_prompt: str, user_prompt: str) -> LlmTurnResult:
        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.1,
            response_mime_type="application/json",
            response_schema=AgentTurnOutput,
        )

        candidates = self._candidate_models()
        last_exc: Exception | None = None

        for idx, model_name in enumerate(candidates):
            next_model = candidates[idx + 1] if idx + 1 < len(candidates) else None
            for attempt in range(_MAX_RETRIES + 1):
                try:
                    response = await asyncio.wait_for(
                        self._get_client().aio.models.generate_content(
                            model=model_name,
                            contents=user_prompt,
                            config=config,
                        ),
                        timeout=_REQUEST_TIMEOUT_SECONDS,
                    )
                    parsed = response.parsed
                    if isinstance(parsed, AgentTurnOutput):
                        output = parsed
                    elif isinstance(parsed, dict):
                        output = AgentTurnOutput.model_validate(parsed)
                    else:
                        output = AgentTurnOutput.model_validate_json(response.text or "{}")

                    usage = response.usage_metadata
                    tokens_in = int(getattr(usage, "prompt_token_count", 0) or 0)
                    tokens_out = int(getattr(usage, "candidates_token_count", 0) or 0)
                    cost_inr = self._compute_cost_inr(model_name, tokens_in, tokens_out)

                    logger.info(
                        "Gemini turn completed (model=%s, tokens_in=%d, tokens_out=%d, cost_inr=%.4f)",
                        model_name,
                        tokens_in,
                        tokens_out,
                        cost_inr,
                    )
                    return LlmTurnResult(
                        output=output,
                        tokens_in=tokens_in,
                        tokens_out=tokens_out,
                        cost_inr=cost_inr,
                    )
                except Exception as exc:
                    last_exc = exc
                    if _is_daily_quota_error(exc) or _is_not_found_error(exc):
                        self._cooldown_until[model_name] = time.monotonic() + _COOLDOWN_SECONDS
                        if next_model is not None:
                            logger.warning(
                                "Failing over Gemini model %s -> %s (%s)",
                                model_name,
                                next_model,
                                "daily_quota" if _is_daily_quota_error(exc) else "not_found",
                            )
                            break
                        raise

                    if attempt < _MAX_RETRIES and _is_retryable_error(exc):
                        delay = (
                            min(2.0 * (2**attempt), 8.0)
                            if _is_rate_limit_error(exc)
                            else (0.5 * (2**attempt))
                        )
                        logger.warning(
                            "Gemini transient error (model=%s, attempt %d/%d): %s — retrying in %.1fs",
                            model_name,
                            attempt + 1,
                            _MAX_RETRIES + 1,
                            type(exc).__name__,
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue

                    if next_model is not None and _is_retryable_error(exc):
                        self._cooldown_until[model_name] = time.monotonic() + _COOLDOWN_SECONDS
                        logger.warning(
                            "Failing over Gemini model %s -> %s (retries_exhausted)",
                            model_name,
                            next_model,
                        )
                        break
                    raise

        assert last_exc is not None
        raise last_exc
