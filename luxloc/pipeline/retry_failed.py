"""Automatically re-queue failed/missing items in smaller Batch requests."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

DEFAULT_SOURCE_ROOT = Path(
    r"E:\Platform\Steam\steamapps\workshop\content\1158310\3637096776\localization\english"
)
DEFAULT_OUTPUT_ROOT = Path("output/localization/simp_chinese")
DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_MODEL = "gemini-3.1-flash-lite"
RETRY_SOURCE_CHAR_BUDGET = 15000


def submit_retry(
    model: str = DEFAULT_MODEL,
    max_cost_usd: float = 1.0,
    max_attempts: int = 3,
    chunk_budget: int = RETRY_SOURCE_CHAR_BUDGET,
    source_root: Path = DEFAULT_SOURCE_ROOT,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
    db_path: Path = DEFAULT_DB_PATH,
) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parents[2]
    cmd = [
        sys.executable,
        "-m", "luxloc.pipeline.batch_translate",
        "--model", model,
        "--max-cost-usd", str(max_cost_usd),
        "--max-attempts", str(max_attempts),
        "--source-char-budget", str(chunk_budget),
        "--source-root", str(source_root),
        "--output-root", str(output_root),
        "--db-path", str(db_path),
    ]
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=repo_root
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Re-queue failed items in smaller chunks.")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--max-cost-usd", type=float, default=1.0)
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--chunk-budget", type=int, default=RETRY_SOURCE_CHAR_BUDGET)
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    args = parser.parse_args()
    result = submit_retry(
        model=args.model,
        max_cost_usd=args.max_cost_usd,
        max_attempts=args.max_attempts,
        chunk_budget=args.chunk_budget,
        source_root=args.source_root,
        output_root=args.output_root,
        db_path=args.db_path,
    )
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
