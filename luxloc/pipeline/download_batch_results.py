"""Download a completed Gemini Batch translation job and regenerate CK3 YAML files."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from luxloc.core.apply_results import apply_results
from luxloc.pipeline.retry_failed import RETRY_SOURCE_CHAR_BUDGET, submit_retry

DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_OUTPUT_ROOT = Path("output/localization/simp_chinese")
DEFAULT_SOURCE_ROOT = Path(
    r"E:\Platform\Steam\steamapps\workshop\content\1158310\3637096776\localization\english"
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download completed Gemini batch translation results and apply them."
    )
    parser.add_argument("--job-name", required=True, help="Batch job name/ID (e.g. batches/...)")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--no-auto-retry", action="store_true", help="Do not auto-submit retry for missing/fallback items.")
    parser.add_argument("--retry-budget-usd", type=float, default=1.0)
    parser.add_argument("--retry-chunk-budget", type=int, default=RETRY_SOURCE_CHAR_BUDGET)
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("Error: GEMINI_API_KEY environment variable is not set.", file=sys.stderr)
        return 2

    from google import genai

    client = genai.Client(api_key=api_key)
    print(f"Checking status for batch job: {args.job_name}...")
    job = client.batches.get(name=args.job_name)
    print(f"Job state: {job.state}")

    if "SUCCEEDED" not in str(job.state).upper():
        print(f"Batch job is not finished. Current state: {job.state}")
        if getattr(job, "error", None):
            print(f"Job error: {job.error}")
        return 1

    dest = getattr(job, "dest", None)
    output_file_name = getattr(dest, "file_name", None) if dest else None
    if not output_file_name:
        output_info = getattr(job, "output", None)
        output_file_name = getattr(output_info, "file", None) or getattr(output_info, "guri", None)
    if not output_file_name:
        print(f"Output dest info: {dest}", file=sys.stderr)
        print("Error: Could not determine output file name.", file=sys.stderr)
        return 1

    print(f"Downloading output file: {output_file_name}...")
    try:
        content_bytes = client.files.download(file=output_file_name)
    except Exception as exc:
        print(f"Failed to download batch output: {exc}", file=sys.stderr)
        return 1

    results_path = Path("batch_results_downloaded.jsonl")
    if isinstance(content_bytes, bytes):
        results_path.write_bytes(content_bytes)
    else:
        results_path.write_text(str(content_bytes), encoding="utf-8")
    print(f"Downloaded results saved to {results_path}")

    job_model = str(getattr(job, "model", "") or "").split("/")[-1] or "gemini-3.1-flash-lite"
    summary = apply_results(
        results_path=results_path,
        source_root=args.source_root,
        db_path=args.db_path,
        output_root=args.output_root,
        job_id=args.job_name,
        model=job_model,
    )
    if not args.no_auto_retry and (summary.get("missing_count", 0) + summary.get("fallback_count", 0)) > 0:
        print("Auto-retrying remaining failed/missing items in smaller chunks...")
        retry_result = submit_retry(
            model=job_model,
            max_cost_usd=args.retry_budget_usd,
            chunk_budget=args.retry_chunk_budget,
            source_root=args.source_root,
            output_root=args.output_root,
            db_path=args.db_path,
        )
        if retry_result.stdout:
            print(retry_result.stdout, end="")
        if retry_result.stderr:
            print(retry_result.stderr, end="", file=sys.stderr)
        summary["auto_retry_returncode"] = retry_result.returncode
        summary["auto_retry_submitted"] = "Batch job created successfully" in (retry_result.stdout or "")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
