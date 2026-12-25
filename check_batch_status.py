"""Check the status of active or recent Gemini Batch translation jobs."""

from __future__ import annotations

import os
import sys
from google import genai


def main() -> int:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("Error: GEMINI_API_KEY environment variable is not set.", file=sys.stderr)
        return 1

    client = genai.Client(api_key=api_key)
    print("Listing recent Gemini Batch Jobs...")
    try:
        jobs = list(client.batches.list())
        if not jobs:
            print("No batch jobs found.")
            return 0

        for job in jobs:
            print(f"- Job Name/ID: {job.name}")
            print(f"  Model: {getattr(job, 'model', 'N/A')}")
            print(f"  State: {getattr(job, 'state', 'N/A')}")
            print(f"  Create Time: {getattr(job, 'create_time', 'N/A')}")
            print(f"  Update Time: {getattr(job, 'update_time', 'N/A')}")
            if hasattr(job, 'error') and job.error:
                print(f"  Error: {job.error}")
            print("-" * 40)
    except Exception as exc:
        print(f"Error listing batch jobs: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
