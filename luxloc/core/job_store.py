"""Gemini model pricing and token/cost estimation helpers."""

from __future__ import annotations

import math
from datetime import datetime, timezone

# Gemini API prices in USD per 1M tokens (input, output).
MODEL_PRICING: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-3.1-flash-lite": (0.125, 0.75),
    "gemini-3.5-flash-lite": (0.15, 1.25),
}
DEFAULT_PRICING = (0.125, 0.75)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def estimate_cost(
    chunk_payload_chars: list[int],
    total_source_chars: int,
    model: str,
    system_prompt_chars: int = 800,
) -> dict[str, float | int]:
    """Estimate tokens/cost from measured ratios (conservative)."""
    input_chars = sum(chunk_payload_chars) + len(chunk_payload_chars) * system_prompt_chars
    prompt_tokens = math.ceil(input_chars / 3.0)
    output_tokens = math.ceil(total_source_chars * 0.38)
    price_in, price_out = MODEL_PRICING.get(model, DEFAULT_PRICING)
    cost = prompt_tokens * price_in / 1_000_000 + output_tokens * price_out / 1_000_000
    return {
        "prompt_tokens": prompt_tokens,
        "output_tokens": output_tokens,
        "cost_usd": round(cost, 6),
        "price_in": price_in,
        "price_out": price_out,
    }


def actual_cost(prompt_tokens: int, output_tokens: int, model: str) -> float:
    price_in, price_out = MODEL_PRICING.get(model, DEFAULT_PRICING)
    return round(prompt_tokens * price_in / 1_000_000 + output_tokens * price_out / 1_000_000, 6)
