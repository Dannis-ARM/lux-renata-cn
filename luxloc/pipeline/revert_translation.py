"""Rollback translations overwritten by a translation run, then re-export YAML."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from luxloc.core import db as db_module
from luxloc.core.export_yaml import export_yaml

DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_CANONICAL_OUTPUT = Path("output/localization/simp_chinese")


def revert_run(
    db_path: Path,
    *,
    run_id: int | None = None,
    dry_run: bool = False,
    canonical_output_root: Path = DEFAULT_CANONICAL_OUTPUT,
) -> dict[str, int | str]:
    conn = db_module.connect(db_path)
    try:
        if run_id is None:
            row = conn.execute(
                "SELECT run_id FROM translation_overwrite_log ORDER BY created_at DESC, run_id DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return {"run_id": "", "reverted": 0, "skipped_changed": 0, "missing_rows": 0}
            run_id = int(row[0])
        records = conn.execute(
            "SELECT file_path,key,source_hash,old_text,old_status,new_text "
            "FROM translation_overwrite_log WHERE run_id=? ORDER BY created_at DESC",
            (run_id,),
        ).fetchall()
        changes: list[tuple[str, str, str, str, str]] = []
        skipped_changed = 0
        missing_rows = 0
        for rec in records:
            current = conn.execute(
                "SELECT translated_text, source_hash FROM translations WHERE file_path=? AND key=?",
                (rec["file_path"], rec["key"]),
            ).fetchone()
            if current is None or current["source_hash"] != rec["source_hash"]:
                missing_rows += 1
            elif current["translated_text"] != rec["new_text"]:
                skipped_changed += 1
            else:
                changes.append((rec["file_path"], rec["key"], rec["old_text"] or "",
                                rec["old_status"] or "success", rec["source_hash"]))
        run = conn.execute("SELECT * FROM translation_runs WHERE id=?", (run_id,)).fetchone()
        if not dry_run:
            from datetime import datetime, timezone
            timestamp = datetime.now(timezone.utc).isoformat()
            for file_path, key, old_text, old_status, _ in changes:
                conn.execute(
                    "UPDATE translations SET translated_text=?, status=?, origin='rollback', updated_at=? "
                    "WHERE file_path=? AND key=?",
                    (old_text, old_status, timestamp, file_path, key),
                )
            conn.commit()
        else:
            conn.rollback()
    finally:
        conn.close()
    if not dry_run and changes:
        if run is not None:
            from luxloc.pipeline.batch_translate import mirror_output_tree
            source_root = Path(run["source_root"])
            run_output = Path(run["output_root"])
            official_output = Path(run["canonical_output_root"] or canonical_output_root)
            export_yaml(db_path, source_root, official_output)
            mirror_output_tree(official_output, run_output, source_root)
    return {
        "run_id": int(run_id),
        "reverted": len(changes),
        "skipped_changed": skipped_changed,
        "missing_rows": missing_rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rollback translations overwritten by a translation run.")
    parser.add_argument("--run-id", type=int, default=None, help="Run id to rollback (default: latest logged run).")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_CANONICAL_OUTPUT)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.db_path.is_file():
        print(f"Error: database not found: {args.db_path}", file=sys.stderr)
        return 2
    try:
        result = revert_run(
            args.db_path, run_id=args.run_id, dry_run=args.dry_run,
            canonical_output_root=args.output_root,
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(
        f"Run rollback ({result['run_id'] or 'none'}): reverted={result['reverted']}, "
        f"skipped_changed={result['skipped_changed']}, missing_rows={result['missing_rows']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
