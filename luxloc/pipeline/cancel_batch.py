"""Cancel active Gemini Batch translation jobs for Lux Renata."""

from __future__ import annotations

import argparse
import os
import sys

from google import genai

DEFAULT_JOB_NAME = "batches/3cs9otk6896vmpbvvbx8ltpj0229vywk8glr"
ACTIVE_STATE_KEYWORDS = ("PENDING", "RUNNING", "CANCELLING")


def is_active(state: object) -> bool:
    text = str(state).upper()
    return any(keyword in text for keyword in ACTIVE_STATE_KEYWORDS)


def main() -> int:
    parser = argparse.ArgumentParser(description="Cancel active Gemini batch jobs.")
    parser.add_argument(
        "--job-name",
        default=None,
        help="Specific batch job to cancel. If omitted, cancel all active jobs.",
    )
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("Error: set GEMINI_API_KEY before running this script.", file=sys.stderr)
        return 2

    client = genai.Client(api_key=api_key)

    if args.job_name:
        job_names = [args.job_name]
    else:
        job_names = []
        for job in client.batches.list():
            state = getattr(job, "state", "UNKNOWN")
            print(f"Found job {job.name} (state: {state})")
            if is_active(state) or job.name == DEFAULT_JOB_NAME:
                job_names.append(job.name)

    if not job_names:
        print("No active batch jobs found to cancel.")
        return 0

    failed = False
    for name in job_names:
        try:
            job = client.batches.get(name=name)
            print(f"Job {name} state before cancel: {job.state}")
            if not is_active(job.state):
                print(f"Skipping {name}: job is already in a terminal state ({job.state}).")
                continue
            result = client.batches.cancel(name=name)
            print(f"Cancel requested for {name}. Current state: {result.state}")
        except Exception as exc:
            failed = True
            print(f"Error cancelling {name}: {exc}", file=sys.stderr)

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
