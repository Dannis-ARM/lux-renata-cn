"""Revert corrections recorded by quality-fix, without overwriting newer edits."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from luxloc.core.apply_translation_rules import output_path_for, patch_yaml_text

DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_OUTPUT_ROOT = Path("output/localization/simp_chinese")


def revert_fixes(
    db_path: Path,
    output_root: Path,
    *,
    file_path: str | None = None,
    key: str | None = None,
) -> dict[str, int]:
    if (file_path is None) != (key is None):
        raise ValueError("--file-path and --key must be supplied together")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='quality_fix_log'"
        ).fetchone() is None:
            return {"reverted": 0, "skipped_changed": 0, "missing_rows": 0}
        columns = {row[1] for row in conn.execute("PRAGMA table_info(quality_fix_log)")}
        old_status_select = "old_status" if "old_status" in columns else "'success'"
        query = f"SELECT file_path, key, source_hash, old_text, new_text, {old_status_select} FROM quality_fix_log"
        params: tuple[str, ...] = ()
        if file_path is not None and key is not None:
            query += " WHERE file_path = ? AND key = ?"
            params = (file_path, key)
        records = conn.execute(query, params).fetchall()
        changes: list[tuple[str, str, str, str]] = []
        skipped_changed = 0
        missing_rows = 0
        for rel_path, entry_key, source_hash, old_text, new_text, old_status in records:
            current = conn.execute(
                "SELECT translated_text, source_hash FROM translations WHERE file_path = ? AND key = ?",
                (rel_path, entry_key),
            ).fetchone()
            if current is None or current[1] != source_hash:
                missing_rows += 1
            elif current[0] != new_text:
                skipped_changed += 1
            else:
                changes.append((rel_path, entry_key, old_text or "", old_status or "success"))

        by_file: dict[str, dict[str, str]] = {}
        for rel_path, entry_key, old_text, old_status in changes:
            conn.execute(
                "UPDATE translations SET translated_text = ?, status = ? WHERE file_path = ? AND key = ?",
                (old_text, old_status, rel_path, entry_key),
            )
            by_file.setdefault(rel_path, {})[entry_key] = old_text
        conn.commit()
    finally:
        conn.close()

    for rel_path, replacements in by_file.items():
        output_file = output_path_for(output_root, rel_path)
        if output_file.is_file():
            text = output_file.read_text(encoding="utf-8-sig")
            updated, _ = patch_yaml_text(text, replacements)
            output_file.write_text(updated, encoding="utf-8-sig")
    return {"reverted": len(changes), "skipped_changed": skipped_changed, "missing_rows": missing_rows}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Revert quality-fix corrections recorded in the database.")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--file-path", help="Localization path relative to the source root.")
    parser.add_argument("--key", help="Localization key; requires --file-path.")
    args = parser.parse_args(argv)
    if not args.db_path.is_file():
        print(f"Error: database not found: {args.db_path}", file=sys.stderr)
        return 2
    try:
        result = revert_fixes(args.db_path, args.output_root, file_path=args.file_path, key=args.key)
    except (ValueError, sqlite3.Error, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print("Rollback: " + ", ".join(f"{name}={count}" for name, count in result.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
