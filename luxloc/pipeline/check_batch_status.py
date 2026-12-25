"""Check Gemini Batch job status and sync local job audit records."""

from __future__ import annotations

import os
import sqlite3
import sys

from google import genai
from luxloc.core import job_store


def _normalize_state(state: object) -> str:
    text = str(state).upper()
    for name in ("PENDING", "RUNNING", "CANCELLING", "CANCELLED", "SUCCEEDED", "FAILED", "EXPIRED"):
        if name in text:
            return name
    return text.split(".")[-1] if "." in text else text


def main() -> int:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("Error: GEMINI_API_KEY environment variable is not set.", file=sys.stderr)
        return 1

    client = genai.Client(api_key=api_key)
    db_path = job_store.DEFAULT_DB_PATH
    print("Listing recent Gemini Batch Jobs...")
    try:
        jobs = list(client.batches.list())
        if not jobs:
            print("No batch jobs found.")
        for job in jobs:
            state = _normalize_state(getattr(job, "state", "N/A"))
            print(f"- Job Name/ID: {job.name}")
            print(f"  Model: {getattr(job, 'model', 'N/A')}")
            print(f"  State: {getattr(job, 'state', 'N/A')}")
            print(f"  Create Time: {getattr(job, 'create_time', 'N/A')}")
            print(f"  Update Time: {getattr(job, 'update_time', 'N/A')}")
            if getattr(job, "error", None):
                print(f"  Error: {job.error}")
            tracked = job_store.get_job(db_path, job.name)
            if tracked is not None and tracked["status"] != state:
                job_store.update_job(db_path, job.name, status=state)
            print("-" * 40)
    except Exception as exc:
        print(f"Error listing batch jobs: {exc}", file=sys.stderr)
        return 1

    history = job_store.list_jobs(db_path, 10)
    if history:
        print("Local job history (SQLite):")
        for row in history:
            print(
                f"- {row['job_id']} | {row['status']} | model={row['model']} | "
                f"est=${row['estimated_cost_usd']:.4f} | actual=${row['actual_cost_usd']:.4f} | "
                f"tokens in/out={row['prompt_tokens']}/{row['output_tokens']} | "
                f"chunks ok/fail/parse={row['ok_chunks']}/{row['failed_chunks']}/{row['parse_failed_chunks']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
