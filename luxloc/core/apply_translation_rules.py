"""Apply deterministic translation rules to the cache DB and output YAML.

Offline and idempotent: no API calls. Rules are defined in translation_rules.py
and are also enforced inside apply_results.apply_results() for future runs.

Usage:
    uv run python cli.py apply-rules --dry-run
    uv run python cli.py apply-rules
    uv run python cli.py apply-rules --rebuild-output   # regenerate all YAML from DB
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from luxloc.core.apply_results import apply_results, quote_ck3
from luxloc.core.translation_rules import (
    ARTICLE_BLANK,
    ARTICLE_KEY_SUFFIX,
    ReferenceIndex,
    default_reference,
    forced_translation,
    load_reference_index,
)

DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_OUTPUT_ROOT = Path("output/localization/simp_chinese")
DEFAULT_SOURCE_ROOT = Path(
    r"E:\Platform\Steam\steamapps\workshop\content\1158310\3637096776\localization\english"
)


def compute_rule_updates(
    conn: sqlite3.Connection,
    reference: ReferenceIndex | None = None,
) -> tuple[int, list[tuple[str, str, str, str]]]:
    """Return (matched_rows, updates) where update = (file_path, key, old_text, new_text)."""
    matched = 0
    updates: list[tuple[str, str, str, str]] = []
    rows = conn.execute(
        "SELECT file_path, key, source_text, translated_text, status FROM translations"
    ).fetchall()
    for file_path, key, source_text, translated_text, status in rows:
        forced = forced_translation(key, source_text, reference)
        if forced is None:
            continue
        matched += 1
        if translated_text == forced and status == "success":
            continue
        updates.append((file_path, key, translated_text or "", forced))
    return matched, updates


def _entry_line_pattern(key: str) -> re.Pattern[str]:
    # Tolerates both canonical ` KEY:0 "..."` and legacy ` KEY:0: "..."` output.
    return re.compile(
        r'^(?P<prefix> ' + re.escape(key) + r'(?::(?P<version>\d+))?:? )"(?:\\.|[^"\\])*"',
        re.MULTILINE,
    )


def patch_yaml_text(content: str, replacements: dict[str, str]) -> tuple[str, list[str]]:
    """Replace entry values in YAML content. Returns (new_content, missing_keys)."""
    missing: list[str] = []
    for key, value in sorted(replacements.items()):
        pattern = _entry_line_pattern(key)

        def repl(match: re.Match[str]) -> str:
            version = match.group("version")
            head = f"{key}:{version}" if version else f"{key}:"
            return f' {head} "{quote_ck3(value)}"'

        content, count = pattern.subn(repl, content, count=1)
        if count != 1:
            missing.append(key)
    return content, missing


def output_path_for(output_root: Path, file_path: str) -> Path:
    return output_root / file_path.replace("l_english.yml", "l_simp_chinese.yml")


def apply_rules(
    db_path: Path = DEFAULT_DB_PATH,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
    *,
    dry_run: bool = False,
    rebuild_output: bool = False,
    source_root: Path | None = None,
    reference: ReferenceIndex | None = None,
    use_reference: bool = True,
) -> dict[str, Any]:
    if reference is None and use_reference:
        reference = default_reference()
    conn = sqlite3.connect(db_path)
    try:
        matched, updates = compute_rule_updates(conn, reference)
        by_rule = Counter(
            "article_blank"
            if new == ARTICLE_BLANK and key.endswith(ARTICLE_KEY_SUFFIX)
            else "official_reference"
            for _, key, _, new in updates
        )
        summary: dict[str, Any] = {
            "reference_loaded": reference is not None,
            "matched_rows": matched,
            "changed_rows": len(updates),
            "unchanged_rows": matched - len(updates),
            "by_rule": dict(by_rule),
            "by_new_text": dict(Counter(new for _, _, _, new in updates)),
            "files_patched": 0,
            "missing_files": [],
            "missing_keys": [],
            "dry_run": dry_run,
            "rebuild_output": rebuild_output,
        }
        if dry_run or not updates:
            return summary

        conn.executemany(
            "UPDATE translations SET translated_text = ?, status = 'success' WHERE file_path = ? AND key = ?",
            [(new, file_path, key) for file_path, key, _, new in updates],
        )
        conn.commit()
    finally:
        conn.close()

    by_file: dict[str, dict[str, str]] = {}
    for file_path, key, _, new_text in updates:
        by_file.setdefault(file_path, {})[key] = new_text

    for file_path, replacements in by_file.items():
        out_path = output_path_for(output_root, file_path)
        if not out_path.exists():
            summary["missing_files"].append(str(out_path))
            continue
        content = out_path.read_text(encoding="utf-8-sig")
        new_content, missing_keys = patch_yaml_text(content, replacements)
        summary["missing_keys"].extend(f"{out_path.name}:{key}" for key in missing_keys)
        out_path.write_text(new_content, encoding="utf-8-sig")
        summary["files_patched"] += 1

    if rebuild_output:
        if source_root is None or not source_root.exists():
            raise RuntimeError(f"Source root not found for --rebuild-output: {source_root}")
        with tempfile.TemporaryDirectory() as tmp:
            empty_results = Path(tmp) / "empty_results.jsonl"
            empty_results.write_text("", encoding="utf-8")
            rebuild = apply_results(
                results_path=empty_results,
                source_root=source_root,
                db_path=db_path,
                output_root=output_root,
                chunk_map_path=Path(tmp) / "no_chunk_map.json",
                reference=reference,
            )
        summary["rebuild"] = {
            "success_count": rebuild.get("success_count", 0),
            "fallback_count": rebuild.get("fallback_count", 0),
            "missing_count": rebuild.get("missing_count", 0),
            "total_entries": rebuild.get("total_entries", 0),
        }
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Apply deterministic translation rules to translation_cache.db and output YAML."
    )
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument(
        "--vanilla-root",
        type=Path,
        default=None,
        help="Official CK3 localization root containing english/ and simp_chinese/ (default: built-in path or CK3_VANILLA_LOC_ROOT).",
    )
    parser.add_argument(
        "--no-reference",
        action="store_true",
        help="Disable official-translation rules; only pure rules (article fragments) apply.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report changes without writing anything.")
    parser.add_argument(
        "--rebuild-output",
        action="store_true",
        help="Regenerate every output YAML from the DB after applying rules (no API calls).",
    )
    args = parser.parse_args(argv)

    if not args.db_path.exists():
        print(f"Error: database not found: {args.db_path}", file=sys.stderr)
        return 1

    reference = None
    if not args.no_reference:
        reference = load_reference_index(args.vanilla_root) if args.vanilla_root else default_reference()
        if reference is None:
            print(
                "Warning: official localization not found; reference rules disabled "
                "(set CK3_VANILLA_LOC_ROOT or pass --vanilla-root).",
                file=sys.stderr,
            )

    summary = apply_rules(
        db_path=args.db_path,
        output_root=args.output_root,
        dry_run=args.dry_run,
        rebuild_output=args.rebuild_output,
        source_root=args.source_root,
        reference=reference,
        use_reference=not args.no_reference,
    )
    mode = "dry-run" if args.dry_run else "applied"
    print(f"Official reference: {'loaded' if summary['reference_loaded'] else 'not used'}")
    print(
        f"Rule-matched rows: {summary['matched_rows']}, changed: {summary['changed_rows']}, "
        f"already correct: {summary['unchanged_rows']} ({mode})"
    )
    for rule_name, count in summary["by_rule"].items():
        print(f"  rule {rule_name}: {count} rows changed")
    if not args.dry_run:
        print(f"YAML files patched: {summary['files_patched']}")
        for path in summary["missing_files"]:
            print(f"Warning: output file not found: {path}", file=sys.stderr)
        for item in summary["missing_keys"]:
            print(f"Warning: entry not found in output: {item}", file=sys.stderr)
        if "rebuild" in summary:
            rebuild = summary["rebuild"]
            print(
                f"Output rebuilt: total={rebuild['total_entries']}, success={rebuild['success_count']}, "
                f"fallback={rebuild['fallback_count']}, missing={rebuild['missing_count']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
