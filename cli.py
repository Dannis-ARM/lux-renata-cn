"""Unified CLI for the Lux Renata CK3 translation toolkit.

Usage:
    uv run python cli.py translate [options]        # submit Batch and watch automatically
    uv run python cli.py translate --direct         # synchronous direct API, no Batch
    uv run python cli.py quality-audit              # offline quality signals
    uv run python cli.py --help                     # list all commands

Commands are implemented as modules under the `luxloc` package and executed
with `python -m <module>` from the repository root.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

COMMANDS = {
    "status": "luxloc.pipeline.check_batch_status",
    "cancel": "luxloc.pipeline.cancel_batch",
    "retry": "luxloc.pipeline.retry_failed",
    "download": "luxloc.pipeline.download_batch_results",
    "pack": "luxloc.core.pack_mod",
    "link": "luxloc.core.link_mod",
    "dashboard": "luxloc.web.dashboard_server",
    "apply-rules": "luxloc.core.apply_translation_rules",
    "triage-shared": "luxloc.quality.triage_shared_sources",
    "retranslate-unresolved-shared": "luxloc.quality.retranslate_unresolved_shared_sources",
    "quality-audit": "luxloc.quality.quality_audit",
    "quality-fix": "luxloc.quality.quality_fix",
    "quality-status": "luxloc.quality.quality_status",
    "scan-placeholders": "luxloc.core.scan_placeholders",
    "models": "luxloc.tools.check_models",
}

HELP = """Unified CLI for Lux Renata CK3 translation.

Usage: uv run python cli.py <command> [options...]

Translation (Gemini Batch pipeline):
  translate          Submit Gemini Batch job, then watch every 30s and auto-apply when done
                     (--direct for synchronous direct API; --no-watch to skip polling)
  status             Check Gemini Batch job status
  cancel             Cancel active Gemini Batch jobs
  retry              Re-queue missing/fallback items in smaller requests
  download           Download and apply a completed batch job
  models             List available Gemini models

Translation rules and quality:
  apply-rules        Apply deterministic rules offline (_article fragments, official reference)
  triage-shared      Offline triage of shared-source rows (report + candidate CSVs)
  retranslate-unresolved-shared
                     Key-level contextual retranslation via Gemini for rows left unresolved
                     after triage and deterministic rules
  quality-audit      Offline quality signals + candidate CSVs; --judge-sample / --judge-csv
                     runs a Gemini QA rubric review
  quality-fix        Apply validated judge corrections (default score <= 2) to DB/YAML
  quality-status     Show a table of applied repairs and remaining QA work

Mod packaging and utilities:
  dashboard          Optional local web dashboard (http://127.0.0.1:8080)
  pack               Generate output/descriptor.mod
  link               Register output/ as a CK3 local mod (no file copy)
  scan-placeholders  Scan CK3 placeholder registry

Docs: README.md, docs/ (database-schema.md, quality-audit.md, adr/, TODO.md)
Run `uv run python cli.py <command> --help` for command-specific options.
"""

TRANSLATE_HELP = """Usage: uv run python cli.py translate [options]

Submits Gemini Batch translation job, then automatically watches it every 30s,
downloads and applies results on SUCCEEDED, and auto-retries failed items.

Options:
  --direct             Run synchronous direct API translation (no Batch, no watch)
  --no-watch           Submit Batch job but do not poll/apply automatically
  --dry-run            Scan and estimate cost without calling API
  --max-requests N     Only submit first N batch requests
  --max-cost-usd USD   Refuse submission if estimated cost exceeds USD (default 1.0)
  --source-char-budget Override per-request source character budget
  --model MODEL        Gemini model (default gemini-3.1-flash-lite)
  --source-root PATH / --output-root PATH / --db-path PATH

For all batch options: uv run python -m luxloc.pipeline.batch_translate --help
"""


def _run(module: str, args: list[str]) -> int:
    return subprocess.call([sys.executable, "-m", module, *args], cwd=ROOT)


def _translate(args: list[str]) -> int:
    if not args or args[0] in ("-h", "--help"):
        print(TRANSLATE_HELP)
        return 0
    direct = "--direct" in args
    no_watch = "--no-watch" in args
    forwarded = [a for a in args if a not in ("--direct", "--no-watch")]

    if direct:
        return _run("luxloc.pipeline.direct_translate", forwarded)

    result = subprocess.run(
        [sys.executable, "-m", "luxloc.pipeline.batch_translate", *forwarded],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    if result.returncode != 0:
        return result.returncode
    submitted = "Batch job created successfully" in (result.stdout or "")
    if "--dry-run" in forwarded or no_watch or not submitted:
        return 0
    return _run("luxloc.pipeline.watch_batch", [])


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(HELP)
        return 0
    command = args[0]
    if command == "translate":
        return _translate(args[1:])
    module = COMMANDS.get(command)
    if module is None:
        print(f"Error: unknown command {command!r}. Use --help to list commands.", file=sys.stderr)
        return 2
    return _run(module, args[1:])


if __name__ == "__main__":
    raise SystemExit(main())
