"""Print a compact status table of translation repairs and remaining QA work.

Read-only: combines the translations table, the rule layer, retranslation_log,
quality_fix_log and the quality_audit / quality_fix output files.

Usage:
    uv run python cli.py quality-status
"""

from __future__ import annotations

import csv
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from luxloc.core.apply_results import compute_hash  # noqa: F401  (kept for symmetry with other tools)
from luxloc.core.translation_rules import (
    ARTICLE_BLANK,
    DEFAULT_VANILLA_ROOT,
    ReferenceIndex,
    forced_translation,
    is_structural_key,
    load_reference_index,
)

DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_AUDIT_DIR = Path(".scratch/quality_audit")
DEFAULT_FIX_DIR = Path(".scratch/quality_fix")


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _keys_from_log(conn: sqlite3.Connection, table: str) -> set[tuple[str, str]]:
    if not _table_exists(conn, table):
        return set()
    return {(row[0], row[1]) for row in conn.execute(f"SELECT file_path, key FROM {table}")}


def _csv_keys(path: Path) -> set[tuple[str, str]]:
    if not path.exists():
        return set()
    keys: set[tuple[str, str]] = set()
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for record in csv.DictReader(handle):
            keys.add((record.get("file_path", ""), record.get("key", "")))
    return keys


def _judged_keys(audit_dir: Path) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for path in sorted(audit_dir.glob("judge_*.jsonl")):
        if path.name.endswith(".journal.jsonl"):
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except Exception:
                continue
            if isinstance(record, dict) and "score" in record:
                keys.add((record.get("file_path", ""), record.get("key", "")))
    return keys


def collect_status(
    db_path: Path = DEFAULT_DB_PATH,
    audit_dir: Path = DEFAULT_AUDIT_DIR,
    fix_dir: Path = DEFAULT_FIX_DIR,
    reference: ReferenceIndex | None = None,
) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT file_path, key, source_text, translated_text, status FROM translations"
        ).fetchall()
        retranslation_keys = _keys_from_log(conn, "retranslation_log")
        quality_fix_keys = _keys_from_log(conn, "quality_fix_log")
    finally:
        conn.close()

    if reference is None:
        reference = load_reference_index(DEFAULT_VANILLA_ROOT)

    article_keys: set[tuple[str, str]] = set()
    official_keys: set[tuple[str, str]] = set()
    success = fallback = 0
    for file_path, key, source_text, translated_text, status in rows:
        if status == "success":
            success += 1
        elif status == "fallback":
            fallback += 1
        text = translated_text or ""
        if key.endswith("_article") and text == ARTICLE_BLANK:
            article_keys.add((file_path, key))
            continue
        if reference is not None and is_structural_key(key):
            forced = forced_translation(key, source_text, reference)
            if forced is not None and text == forced:
                official_keys.add((file_path, key))

    # Overlaps between categories are counted once in the unique total.
    fixed_unique = article_keys | official_keys | retranslation_keys | quality_fix_keys

    high_suspicion = _csv_keys(audit_dir / "high_suspicion_rows.csv")
    judged = _judged_keys(audit_dir)
    judged_high = high_suspicion & judged
    pending_review_csv = fix_dir / "pending_review.csv"
    pending_review = 0
    if pending_review_csv.exists():
        with pending_review_csv.open("r", encoding="utf-8-sig", newline="") as handle:
            pending_review = sum(1 for _ in csv.DictReader(handle))
    reverted = 0
    reverted_path = fix_dir / "reverted.jsonl"
    if reverted_path.exists():
        reverted = sum(1 for line in reverted_path.read_text(encoding="utf-8").splitlines() if line.strip())

    return {
        "db_total": len(rows),
        "db_success": success,
        "db_fallback": fallback,
        "article_rule": len(article_keys),
        "official_reference_rule": len(official_keys),
        "retranslation": len(retranslation_keys),
        "quality_fix": len(quality_fix_keys),
        "fixed_unique": len(fixed_unique),
        "high_suspicion_rows": len(high_suspicion),
        "high_suspicion_judged": len(judged_high),
        "high_suspicion_unjudged": len(high_suspicion) - len(judged_high),
        "pending_review": pending_review,
        "reverted": reverted,
    }


def print_status(status: dict[str, Any]) -> None:
    rows = [
        ("fixed: _article rule rows", f"{status['article_rule']:,}"),
        ("fixed: official reference rows", f"{status['official_reference_rule']:,}"),
        ("fixed: retranslate-unresolved-shared", f"{status['retranslation']:,}"),
        ("fixed: quality-fix (judge score<=2)", f"{status['quality_fix']:,}"),
        ("fixed: total unique rows", f"{status['fixed_unique']:,}"),
        ("pending: high-suspicion rows", f"{status['high_suspicion_rows']:,}"),
        ("pending:  - judged", f"{status['high_suspicion_judged']:,}"),
        ("pending:  - not judged yet", f"{status['high_suspicion_unjudged']:,}"),
        ("pending: review suggestions (score>2)", f"{status['pending_review']:,}"),
        ("reverted: wrong auto-fixes", f"{status['reverted']:,}"),
        ("database rows: success / fallback", f"{status['db_success']:,} / {status['db_fallback']:,}"),
    ]
    label_width = max(len(label) for label, _ in rows)
    value_width = max(len(value) for _, value in rows)
    border = "+-" + "-" * label_width + "-+-" + "-" * value_width + "-+"
    print("REPAIR STATUS")
    print(border)
    print(f"| {'item'.ljust(label_width)} | {'value'.ljust(value_width)} |")
    print(border)
    for label, value in rows:
        print(f"| {label.ljust(label_width)} | {value.ljust(value_width)} |")
    print(border)


def main() -> int:
    db_path = DEFAULT_DB_PATH
    parser_args = sys.argv[1:]
    if parser_args:
        import argparse

        parser = argparse.ArgumentParser(description="Show translation repair status.")
        parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
        parser.add_argument("--audit-dir", type=Path, default=DEFAULT_AUDIT_DIR)
        parser.add_argument("--fix-dir", type=Path, default=DEFAULT_FIX_DIR)
        parser.add_argument("--vanilla-root", type=Path, default=None)
        args = parser.parse_args(parser_args)
        db_path, audit_dir, fix_dir = args.db_path, args.audit_dir, args.fix_dir
        reference = load_reference_index(args.vanilla_root) if args.vanilla_root else None
    else:
        audit_dir, fix_dir, reference = DEFAULT_AUDIT_DIR, DEFAULT_FIX_DIR, None
    if not db_path.exists():
        print(f"Error: database not found: {db_path}", file=sys.stderr)
        return 1
    print_status(collect_status(db_path, audit_dir, fix_dir, reference))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
