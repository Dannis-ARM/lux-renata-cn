"""SQLite batch-job audit helpers and cost estimation."""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path("translation_cache.db")

# Gemini Batch API prices in USD per 1M tokens (input, output).
MODEL_PRICING: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-3.1-flash-lite": (0.125, 0.75),
    "gemini-3.5-flash-lite": (0.15, 1.25),
}
DEFAULT_PRICING = (0.125, 0.75)
ACTIVE_STATES = ("PENDING", "RUNNING", "CANCELLING")

JOB_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS batch_jobs (
    job_id TEXT PRIMARY KEY,
    model TEXT,
    status TEXT,
    created_at TEXT,
    updated_at TEXT,
    chunk_count INTEGER DEFAULT 0,
    unique_source_count INTEGER DEFAULT 0,
    row_count INTEGER DEFAULT 0,
    estimated_prompt_tokens INTEGER DEFAULT 0,
    estimated_output_tokens INTEGER DEFAULT 0,
    estimated_cost_usd REAL DEFAULT 0,
    prompt_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    thought_tokens INTEGER DEFAULT 0,
    actual_cost_usd REAL DEFAULT 0,
    ok_chunks INTEGER DEFAULT 0,
    failed_chunks INTEGER DEFAULT 0,
    parse_failed_chunks INTEGER DEFAULT 0,
    result_path TEXT,
    error TEXT
)
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute(JOB_TABLE_SQL)
    conn.commit()
    return conn


def get_active_jobs(db_path: Path = DEFAULT_DB_PATH) -> list[sqlite3.Row]:
    conn = connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        placeholders = ",".join("?" for _ in ACTIVE_STATES)
        return conn.execute(
            f"SELECT * FROM batch_jobs WHERE status IN ({placeholders}) ORDER BY created_at", ACTIVE_STATES
        ).fetchall()
    finally:
        conn.close()


def create_job(
    db_path: Path,
    job_id: str,
    model: str,
    *,
    chunk_count: int = 0,
    unique_source_count: int = 0,
    row_count: int = 0,
    estimated_prompt_tokens: int = 0,
    estimated_output_tokens: int = 0,
    estimated_cost_usd: float = 0.0,
    status: str = "PENDING",
) -> None:
    now = utc_now()
    conn = connect(db_path)
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO batch_jobs
            (job_id, model, status, created_at, updated_at, chunk_count, unique_source_count, row_count,
             estimated_prompt_tokens, estimated_output_tokens, estimated_cost_usd)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id, model, status, now, now, chunk_count, unique_source_count, row_count,
                estimated_prompt_tokens, estimated_output_tokens, estimated_cost_usd,
            ),
        )
        conn.commit()
    finally:
        conn.close()


JOB_UPDATABLE = {
    "status", "chunk_count", "unique_source_count", "row_count",
    "estimated_prompt_tokens", "estimated_output_tokens", "estimated_cost_usd",
    "prompt_tokens", "output_tokens", "thought_tokens", "actual_cost_usd",
    "ok_chunks", "failed_chunks", "parse_failed_chunks", "result_path", "error",
}


def update_job(db_path: Path, job_id: str, **fields: Any) -> None:
    updates = {k: v for k, v in fields.items() if k in JOB_UPDATABLE}
    if not updates:
        return
    updates["updated_at"] = utc_now()
    assignments = ", ".join(f"{k} = ?" for k in updates)
    conn = connect(db_path)
    try:
        conn.execute(
            f"UPDATE batch_jobs SET {assignments} WHERE job_id = ?",
            [*updates.values(), job_id],
        )
        conn.commit()
    finally:
        conn.close()


def get_job(db_path: Path, job_id: str) -> sqlite3.Row | None:
    conn = connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM batch_jobs WHERE job_id = ?", (job_id,)).fetchone()
    finally:
        conn.close()


def list_jobs(db_path: Path = DEFAULT_DB_PATH, limit: int = 20) -> list[sqlite3.Row]:
    conn = connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM batch_jobs ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    finally:
        conn.close()


def estimate_cost(
    chunk_payload_chars: list[int],
    total_source_chars: int,
    model: str,
    system_prompt_chars: int = 800,
) -> dict[str, float | int]:
    """Estimate tokens/cost from measured ratios (conservative)."""
    input_chars = sum(chunk_payload_chars) + len(chunk_payload_chars) * system_prompt_chars
    # Measured: ~3 source/payload chars per input token; ~0.36 output tokens per source char.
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
