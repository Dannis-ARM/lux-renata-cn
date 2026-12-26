"""Check that generated localization output is complete enough to publish."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from luxloc.core.apply_results import ENTRY_PATTERN, quote_ck3
from luxloc.core.apply_translation_rules import output_path_for
from luxloc.config import SOURCE_ROOT

DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_OUTPUT_ROOT = Path("output/localization/simp_chinese")


def check_release(db_path: Path, source_root: Path, output_root: Path) -> dict[str, object]:
    if not source_root.is_dir():
        raise FileNotFoundError(f"Source localization directory not found: {source_root}")
    if not db_path.is_file():
        raise FileNotFoundError(f"Translation database not found: {db_path}")

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT file_path, key, status, COALESCE(translated_text, source_text) "
            "FROM translations ORDER BY file_path, key"
        ).fetchall()
    finally:
        conn.close()

    status_counts: dict[str, int] = {}
    database_keys = {(str(file_path), str(key)) for file_path, key, _, _ in rows}
    for _, _, status, _ in rows:
        status_counts[str(status)] = status_counts.get(str(status), 0) + 1

    output_entries: dict[str, dict[str, str]] = {}
    missing_files: list[str] = []
    source_keys: set[tuple[str, str]] = set()
    for source_file in source_root.glob("**/*.yml"):
        rel_path = source_file.relative_to(source_root).as_posix()
        text = source_file.read_text(encoding="utf-8-sig")
        source_keys.update((rel_path, match.group("key")) for match in ENTRY_PATTERN.finditer(text))
    missing_db_keys = sorted(source_keys - database_keys)
    for file_path, _, _, _ in rows:
        output_file = output_path_for(output_root, str(file_path))
        if str(output_file) in output_entries or str(output_file) in missing_files:
            continue
        if not output_file.is_file():
            missing_files.append(str(output_file))
            continue
        text = output_file.read_text(encoding="utf-8-sig")
        entries = {m.group("key"): m.group("value") for m in ENTRY_PATTERN.finditer(text)}
        output_entries[str(output_file)] = entries

    missing_keys = []
    stale_output = []
    for file_path, key, _, translated in rows:
        generated = output_entries.get(str(output_path_for(output_root, str(file_path))), {}).get(key)
        if generated is None:
            missing_keys.append(f"{file_path}:{key}")
        elif generated != quote_ck3(translated or ""):
            stale_output.append(f"{file_path}:{key}")
    errors: list[str] = []
    if stale_output:
        errors.append(f"{len(stale_output)} cached translation(s) differ from the output. Regenerate YAML")
    if missing_files:
        errors.append(f"{len(missing_files)} output file(s) are missing")
    if missing_keys:
        errors.append(f"{len(missing_keys)} translation key(s) are missing from output")
    if missing_db_keys:
        errors.append(f"{len(missing_db_keys)} source key(s) are missing from the translation database")
    incomplete = status_counts.get("missing", 0) + status_counts.get("fallback", 0)
    if incomplete:
        errors.append(f"{incomplete} row(s) are missing or fallback translations")
    return {
        "total_rows": len(rows),
        "status_counts": status_counts,
        "missing_files": missing_files,
        "missing_keys": missing_keys,
        "missing_db_keys": missing_db_keys,
        "stale_output": stale_output,
        "errors": errors,
        "ready": not errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check generated localization output before publishing.")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--source-root", type=Path, default=SOURCE_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    args = parser.parse_args(argv)
    try:
        result = check_release(args.db_path, args.source_root, args.output_root)
    except (OSError, sqlite3.Error) as exc:
        print(f"Release check failed: {exc}", file=sys.stderr)
        return 2
    print(f"Rows: {result['total_rows']}; statuses: {result['status_counts']}")
    if result["ready"]:
        print("Release check passed.")
        return 0
    for error in result["errors"]:
        print(f"Release check failed: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
