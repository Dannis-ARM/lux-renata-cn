"""Apply validated Gemini QA corrections from quality_audit judge files.

Reads `judge_*.jsonl` files (from `quality_audit.py --judge-sample/--judge-csv`),
keeps only high-confidence corrections (score <= --max-score, validator-passed,
changed text, source still matching the DB), writes them to the single
(file_path, key) row, logs them in `quality_fix_log` and patches the output YAML.
Score 3+ suggestions are written to pending_review.csv instead of being applied.

Idempotent: re-running the same judge file applies nothing new.

Usage:
    uv run python cli.py quality-fix --dry-run
    uv run python cli.py quality-fix
    uv run python cli.py quality-fix .scratch/quality_audit/judge_sample200_seed42_gemini-2.5-flash-lite.jsonl --max-score 2
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from luxloc.core.apply_results import compute_hash
from luxloc.core.apply_translation_rules import output_path_for, patch_yaml_text
from luxloc.core.ck3_validator import normalize_newlines, validate_translation

DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_OUTPUT_ROOT = Path("output/localization/simp_chinese")
DEFAULT_AUDIT_DIR = Path(".scratch/quality_audit")
DEFAULT_REPORT_DIR = Path(".scratch/quality_fix")

LOG_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS quality_fix_log (
    file_path TEXT NOT NULL,
    key TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    old_text TEXT,
    old_status TEXT,
    new_text TEXT,
    score INTEGER,
    issues TEXT,
    model TEXT,
    created_at TEXT,
    PRIMARY KEY (file_path, key, source_hash)
)
"""


def mirror_spacing(source: str, translated: str) -> str:
    """Mirror source leading/trailing whitespace on the corrected text."""
    core = translated.strip()
    if not core:
        return translated
    lead = source[: len(source) - len(source.lstrip())]
    trail = source[len(source.rstrip()):]
    return f"{lead}{core}{trail}"


def load_judgements(paths: list[Path]) -> list[dict[str, Any]]:
    """Load combined judge records; skip journals and non-judgement events."""
    items: list[dict[str, Any]] = []
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except Exception:
                continue
            if not isinstance(record, dict):
                continue
            if record.get("type") in ("detect", "fix"):
                continue  # checkpoint journal events are not combined judge records
            if "score" not in record or "file_path" not in record or "key" not in record:
                continue
            items.append(record)
    return items


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def apply_fixes(
    db_path: Path,
    output_root: Path,
    items: list[dict[str, Any]],
    *,
    max_score: int = 2,
    model: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    counts: dict[str, int] = defaultdict(int)
    planned: list[dict[str, Any]] = []
    pending_review: list[dict[str, Any]] = []
    try:
        if not dry_run:
            conn.execute("BEGIN IMMEDIATE")
        logged: set[tuple[str, str, str]] = set()
        if _table_exists(conn, "quality_fix_log"):
            logged = {
                (row[0], row[1], row[2])
                for row in conn.execute("SELECT file_path, key, source_hash FROM quality_fix_log")
            }
        for item in items:
            file_path = item.get("file_path", "")
            key = item.get("key", "")
            row = conn.execute(
                "SELECT source_text, translated_text, status FROM translations WHERE file_path = ? AND key = ?",
                (file_path, key),
            ).fetchone()
            if row is None:
                counts["skipped_missing_row"] += 1
                continue
            source_text = row["source_text"]
            current = row["translated_text"] or ""
            if source_text != item.get("source_text"):
                counts["skipped_stale_source"] += 1
                continue
            score = int(item.get("score") or 0)
            issues = [str(tag) for tag in (item.get("issues") or [])]
            corrected_raw = item.get("corrected") or ""
            corrected = mirror_spacing(source_text, corrected_raw)
            if score > max_score:
                counts["skipped_score"] += 1
                if corrected.strip() and corrected.strip() != current.strip():
                    valid, _ = validate_translation(source_text, corrected)
                    if valid:
                        pending_review.append(
                            {
                                "file_path": file_path,
                                "key": key,
                                "source_text": source_text,
                                "current_translation": current,
                                "suggested_translation": corrected,
                                "score": score,
                                "issues": ";".join(issues),
                            }
                        )
                continue
            if not corrected.strip():
                counts["skipped_empty_correction"] += 1
                continue
            if corrected.strip() == current.strip():
                counts["skipped_unchanged"] += 1
                continue
            valid, _ = validate_translation(source_text, corrected)
            if not valid:
                counts["skipped_invalid"] += 1
                continue
            source_hash = compute_hash(source_text)
            if (file_path, key, source_hash) in logged and current.strip() == corrected.strip():
                counts["skipped_already_applied"] += 1
                continue
            planned.append(
                {
                    "file_path": file_path,
                    "key": key,
                    "source_hash": source_hash,
                    "old_text": current,
                    "old_status": row["status"],
                    "new_text": corrected,
                    "score": score,
                    "issues": issues,
                }
            )

        counts["to_apply"] = len(planned)
        counts["pending_review"] = len(pending_review)
        if dry_run or not planned:
            if not dry_run:
                conn.commit()
            return {"counts": dict(counts), "planned": planned, "pending_review": pending_review}

        conn.execute(LOG_TABLE_SQL)
        log_columns = {row[1] for row in conn.execute("PRAGMA table_info(quality_fix_log)")}
        if "old_status" not in log_columns:
            conn.execute("ALTER TABLE quality_fix_log ADD COLUMN old_status TEXT")
        now = datetime.now(timezone.utc).isoformat()
        for fix in planned:
            new_text = normalize_newlines(fix["new_text"])
            conn.execute(
                "UPDATE translations SET translated_text = ?, status = 'success' "
                "WHERE file_path = ? AND key = ?",
                (new_text, fix["file_path"], fix["key"]),
            )
            conn.execute(
                "INSERT OR REPLACE INTO quality_fix_log "
                "(file_path, key, source_hash, old_text, old_status, new_text, score, issues, model, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    fix["file_path"],
                    fix["key"],
                    fix["source_hash"],
                    fix["old_text"],
                    fix["old_status"],
                    new_text,
                    fix["score"],
                    ",".join(fix["issues"]),
                    model,
                    now,
                ),
            )
        conn.commit()
    finally:
        conn.close()

    by_file: dict[str, dict[str, str]] = defaultdict(dict)
    for fix in planned:
        by_file[fix["file_path"]][fix["key"]] = fix["new_text"]
    files_patched = 0
    missing_files: list[str] = []
    missing_keys: list[str] = []
    for file_path, replacements in by_file.items():
        out_path = output_path_for(output_root, file_path)
        if not out_path.exists():
            missing_files.append(str(out_path))
            continue
        content = out_path.read_text(encoding="utf-8-sig")
        new_content, missing = patch_yaml_text(content, replacements)
        out_path.write_text(new_content, encoding="utf-8-sig")
        files_patched += 1
        missing_keys.extend(f"{out_path.name}:{key}" for key in missing)
    counts["files_patched"] = files_patched
    return {
        "counts": dict(counts),
        "planned": planned,
        "pending_review": pending_review,
        "missing_files": missing_files,
        "missing_keys": missing_keys,
    }


def write_pending_review(path: Path, items: list[dict[str, Any]]) -> None:
    fields = [
        "file_path",
        "key",
        "source_text",
        "current_translation",
        "suggested_translation",
        "score",
        "issues",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for item in items:
            writer.writerow(item)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Apply validated judge corrections to translations and output YAML, filtered by AI score. "
            "AI scores use 1-5 where 5 = accurate/complete (best) and 1 = wrong/untranslated (worst). "
            "Only corrections with score <= --max-score are applied (default 2); higher-score suggestions go to pending_review.csv."
        )
    )
    parser.add_argument("judge_files", nargs="*", type=Path, help="judge_*.jsonl files (default: all in --audit-dir).")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--audit-dir", type=Path, default=DEFAULT_AUDIT_DIR)
    parser.add_argument("--report-dir", type=Path, default=DEFAULT_REPORT_DIR)
    parser.add_argument(
        "--max-score",
        "--score-max",
        dest="max_score",
        type=int,
        default=2,
        help="Auto-apply corrections with score <= this; 5=best, 1=worst (default 2; try 3 to include minor issues).",
    )
    parser.add_argument("--model", default="", help="Model name recorded in quality_fix_log.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if not args.db_path.exists():
        print(f"Error: database not found: {args.db_path}", file=sys.stderr)
        return 1
    paths = args.judge_files or sorted(args.audit_dir.glob("judge_*.jsonl"))
    paths = [
        p for p in paths
        if p.exists() and p.stat().st_size > 0 and not p.name.endswith(".journal.jsonl")
    ]
    if not paths:
        print("No non-empty judge_*.jsonl files found. Run quality-audit --judge-sample/--judge-csv first.", file=sys.stderr)
        return 1
    items = load_judgements(paths)
    result = apply_fixes(
        args.db_path,
        args.output_root,
        items,
        max_score=args.max_score,
        model=args.model,
        dry_run=args.dry_run,
    )
    counts = result["counts"]
    print(f"Judge files: {', '.join(p.name for p in paths)} ({len(items)} items)")
    print(
        f"Max score to auto-apply: {args.max_score} (scores: 5=best, 1=worst); "
        f"mode: {'dry-run' if args.dry_run else 'apply'}"
    )
    print("Counts: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    for fix in result["planned"][:10]:
        print(f"  fix [{fix['score']}] {fix['key']}: {fix['old_text'][:36]!r} -> {fix['new_text'][:40]!r}")
    if not args.dry_run:
        args.report_dir.mkdir(parents=True, exist_ok=True)
        write_pending_review(args.report_dir / "pending_review.csv", result["pending_review"])
        print(f"Pending review (score > {args.max_score}): {args.report_dir / 'pending_review.csv'}")
        for path in result.get("missing_files", []):
            print(f"Warning: output file not found: {path}", file=sys.stderr)
        for item in result.get("missing_keys", []):
            print(f"Warning: entry not found in output: {item}", file=sys.stderr)
        changed = counts.get("to_apply", 0)
        if changed:
            print(
                f"Re-score {changed} changed row(s) for regression: "
                "uv run python cli.py quality-audit --gemini --regrade-changed"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
