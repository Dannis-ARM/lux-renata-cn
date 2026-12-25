"""Poll a Gemini Batch job every N seconds and auto-apply when it succeeds."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

from google import genai
from luxloc.core.apply_results import apply_results
from luxloc.core import job_store
from luxloc.pipeline.retry_failed import RETRY_SOURCE_CHAR_BUDGET, submit_retry

DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_OUTPUT_ROOT = Path("output/localization/simp_chinese")
DEFAULT_SOURCE_ROOT = Path(
    r"E:\Platform\Steam\steamapps\workshop\content\1158310\3637096776\localization\english"
)
DEFAULT_MODEL = "gemini-3.1-flash-lite"


def _normalize_state(state: object) -> str:
    text = str(state).upper()
    for name in ("PENDING", "RUNNING", "CANCELLING", "CANCELLED", "SUCCEEDED", "FAILED", "EXPIRED"):
        if name in text:
            return name
    return text.split(".")[-1] if "." in text else text


def _latest_job_name(db_path: Path) -> str | None:
    active = job_store.get_active_jobs(db_path)
    if active:
        return str(active[-1]["job_id"])
    jobs = job_store.list_jobs(db_path, 1)
    return str(jobs[0]["job_id"]) if jobs else None


def main() -> int:
    parser = argparse.ArgumentParser(description="Poll Gemini Batch job and auto-apply results.")
    parser.add_argument("--job-name", default=None, help="Batch job name/ID; default latest tracked job")
    parser.add_argument("--interval", type=int, default=30, help="Poll interval in seconds (default 30)")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--model", default=None, help="Override model name for pricing/retry")
    parser.add_argument("--no-auto-retry", action="store_true")
    parser.add_argument("--retry-budget-usd", type=float, default=1.0)
    parser.add_argument("--retry-chunk-budget", type=int, default=RETRY_SOURCE_CHAR_BUDGET)
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("Error: GEMINI_API_KEY environment variable is not set.", file=sys.stderr)
        return 2
    client = genai.Client(api_key=api_key)

    job_name = args.job_name or _latest_job_name(args.db_path)
    if not job_name:
        print("Error: no job name provided and no tracked batch job found. Pass --job-name.", file=sys.stderr)
        return 1
    if not job_name.startswith("batches/"):
        job_name = f"batches/{job_name}"

    print(f"Watching {job_name} (poll every {args.interval}s)...")
    while True:
        stamp = datetime.now().strftime("%H:%M:%S")
        try:
            job = client.batches.get(name=job_name)
        except Exception as exc:
            print(f"[{stamp}] query failed: {exc}", file=sys.stderr)
            time.sleep(args.interval)
            continue
        api_state = str(getattr(job, "state", "UNKNOWN"))
        state = _normalize_state(api_state)
        print(f"[{stamp}] {job_name}: {state}")
        tracked = job_store.get_job(args.db_path, job_name)
        if tracked is not None and tracked["status"] != state:
            job_store.update_job(args.db_path, job_name, status=state)

        if state == "SUCCEEDED":
            dest = getattr(job, "dest", None)
            output_file_name = getattr(dest, "file_name", None) if dest else None
            if not output_file_name:
                output_info = getattr(job, "output", None)
                output_file_name = getattr(output_info, "file", None) or getattr(output_info, "guri", None)
            if not output_file_name:
                print("Error: output file name missing in job.dest.", file=sys.stderr)
                return 1
            print(f"Downloading {output_file_name}...")
            content = client.files.download(file=output_file_name)
            results_path = Path("batch_results_downloaded.jsonl")
            if isinstance(content, bytes):
                results_path.write_bytes(content)
            else:
                results_path.write_text(str(content), encoding="utf-8")

            job_model = str(getattr(job, "model", "") or "").split("/")[-1] or args.model or DEFAULT_MODEL
            summary = apply_results(
                results_path=results_path,
                source_root=args.source_root,
                db_path=args.db_path,
                output_root=args.output_root,
                job_id=job_name,
                model=job_model,
            )
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            for err in summary.get("error_details") or []:
                print(f"[ERROR] {err.get('custom_id')} {err.get('reason')}: {err.get('detail')}")

            remaining = int(summary.get("missing_count", 0)) + int(summary.get("fallback_count", 0))
            if remaining > 0 and not args.no_auto_retry:
                print(f"{remaining} rows remaining; submitting smaller retry job...")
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
                match = re.search(r"Job ID/Name:\s*(batches/\S+)", retry_result.stdout or "")
                if match:
                    job_name = match.group(1)
                    print(f"Now watching retry job {job_name}...")
                    continue
            return 0
        if state in ("FAILED", "CANCELLED", "EXPIRED"):
            print(f"Job ended with {state}: {getattr(job, 'error', None)}", file=sys.stderr)
            return 1
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
