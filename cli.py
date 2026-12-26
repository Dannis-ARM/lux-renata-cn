"""Unified CLI for the Lux Renata CK3 translation toolkit."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

COMMANDS = {
    "translate": "luxloc.pipeline.batch_translate",
    "pack": "luxloc.core.pack_mod",
    "link": "luxloc.core.link_mod",
    "apply-rules": "luxloc.core.apply_translation_rules",
    "quality-audit": "luxloc.quality.quality_audit",
    "quality-fix": "luxloc.quality.quality_fix",
    "quality-revert": "luxloc.quality.quality_revert",
    "scan-placeholders": "luxloc.core.scan_placeholders",
    "models": "luxloc.tools.check_models",
    "release-check": "luxloc.core.release_check",
}

HELP = """Unified CLI for Lux Renata CK3 translation.

Usage: uv run python cli.py <command> [options...]

Translation (resumable Gemini Batch pipeline):
  translate          Translate via Batch; re-running resumes the active run
                     Options: --all, --new, --status, --revert [--run-id N],
                     --dry-run, --max-chunks N, --max-cost-usd USD, --model MODEL
  models             List available Gemini models

Rules and quality:
  apply-rules        Apply deterministic rules offline (_article fragments, official reference)
  quality-audit      Offline free screening (CSV); with --gemini score a small sample and write DB
  quality-fix        Apply validated judge corrections filtered by score (--score-max N)
  quality-revert     Revert quality-fix corrections recorded in the database

Mod packaging and utilities:
  pack               Generate output/descriptor.mod
  link               Register output/ as a CK3 local mod (no file copy)
  scan-placeholders  Scan CK3 placeholder registry
  release-check      Check translation completeness and generated output before publishing

Docs: README.md, docs/
Run `uv run python cli.py <command> --help` for command-specific options.
"""

TRANSLATE_HELP = """Usage: uv run python cli.py translate [options]

Resumable Batch translation. Re-running `translate` or `translate --all` automatically
resumes the single active run; pass --new to abandon it and start a fresh run.

Options:
  --all                Translate all entries, including existing success rows
  --new                Abandon the active run and start a fresh run
  --status             Show recent runs, chunk/source progress, and active jobs
  --revert             Rollback translations overwritten by a run (also --run-id N)
  --dry-run            Scan and estimate cost without calling the API
  --max-chunks N       Only include the first N chunks (each ~40,000 source chars)
  --max-cost-usd USD   Refuse submission if estimated cost exceeds this cap (default 2.0)
  --source-char-budget Override per-chunk source character budget
  --model MODEL        Gemini model (default gemini-2.5-flash-lite)
  --source-root PATH / --output-root PATH / --db-path PATH
  --interval N         Poll interval in seconds (default 30)
  --no-watch           Submit and exit; re-run the same command to resume watching
  --no-batches         Use synchronous Gemini API calls instead of Batch API (fast for small runs)

Applied runs write directly to output/ and save a copy under output/runs/run_<id>/ for comparison.
"""


def _enable_console_ctrl_c() -> None:
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)


def _run(module: str, args: list[str]) -> int:
    _enable_console_ctrl_c()
    try:
        return subprocess.call([sys.executable, "-m", module, *args], cwd=ROOT)
    except KeyboardInterrupt:
        return 130


def _translate(args: list[str]) -> int:
    if args and args[0] in ("-h", "--help"):
        print(TRANSLATE_HELP)
        return 0
    if "--revert" in args:
        forwarded = [a for a in args if a != "--revert"]
        if any(flag in forwarded for flag in ("--all", "--new", "--no-watch")):
            print("Error: --revert cannot be combined with --all, --new, or --no-watch.", file=sys.stderr)
            return 2
        return _run("luxloc.pipeline.revert_translation", forwarded)
    return _run("luxloc.pipeline.batch_translate", args)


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
