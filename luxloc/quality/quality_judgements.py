"""Persist AI quality judgements in the translation cache database.

`quality-audit --judge-*` writes the latest score for each `(file_path, key)`
after a successful run. Dashboard refreshes can also import existing
`judge_*.jsonl` files; both paths share the same upsert rules:
- only scores in 1..5 are stored;
- the newest `judged_at` wins per entry;
- source/translation snapshots are kept so stale scores are not shown as
  current for changed entries.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

TABLE_SQL = """
CREATE TABLE IF NOT EXISTS quality_judgements (
    file_path TEXT NOT NULL,
    key TEXT NOT NULL,
    score INTEGER NOT NULL,
    issues_json TEXT NOT NULL,
    source_text TEXT NOT NULL,
    translated_text TEXT NOT NULL,
    model TEXT,
    judged_at TEXT,
    PRIMARY KEY (file_path, key)
)
"""

INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_judgements_score "
    "ON quality_judgements(score, file_path, key)"
)

UPSERT_SQL = """
INSERT INTO quality_judgements(
    file_path, key, score, issues_json, source_text, translated_text, model, judged_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(file_path, key) DO UPDATE SET
    score = excluded.score,
    issues_json = excluded.issues_json,
    source_text = excluded.source_text,
    translated_text = excluded.translated_text,
    model = excluded.model,
    judged_at = excluded.judged_at
WHERE quality_judgements.judged_at IS NULL
   OR excluded.judged_at >= quality_judgements.judged_at
"""

MODEL_FILENAME_RE = re.compile(r"(gemini-[A-Za-z0-9._-]+)\.jsonl$")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def prepare(conn: sqlite3.Connection) -> None:
    """Create or upgrade the judgements table within the caller's transaction."""
    conn.execute(TABLE_SQL)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(quality_judgements)")}
    for column in ("model", "judged_at"):
        if column not in columns:
            conn.execute(f"ALTER TABLE quality_judgements ADD COLUMN {column} TEXT")
    conn.execute(INDEX_SQL)


def _normalize_record(item: dict[str, Any], model: str | None, judged_at: str) -> tuple | None:
    if not item.get("file_path") or not item.get("key") or "source_text" not in item:
        return None
    try:
        score = int(item.get("score"))
    except (TypeError, ValueError):
        return None
    if not 1 <= score <= 5:
        return None
    issues = item.get("issues")
    if not isinstance(issues, list):
        issues = []
    return (
        str(item["file_path"]),
        str(item["key"]),
        score,
        json.dumps([str(tag) for tag in issues], ensure_ascii=False),
        str(item["source_text"]),
        str(item.get("translated_text", "")),
        model,
        judged_at,
    )


def record_judgements(
    db_path: Path,
    items: Iterable[dict[str, Any]],
    *,
    model: str | None,
    judged_at: str | None = None,
) -> int:
    """Upsert judged rows using the same timestamp, returning changed rows."""
    timestamp = judged_at or now_iso()
    rows = [
        row
        for item in items
        if (row := _normalize_record(item, model, timestamp)) is not None
    ]
    if not rows:
        return 0
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")
        prepare(conn)
        changed = 0
        for row in rows:
            changed += conn.execute(UPSERT_SQL, row).rowcount
        conn.commit()
        return changed
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def model_from_filename(path: Path) -> str | None:
    match = MODEL_FILENAME_RE.search(path.name)
    return match.group(1) if match else None


def is_judgement_file(path: Path) -> bool:
    return path.name.startswith("judge_") and path.suffix == ".jsonl" and not path.name.endswith(".journal.jsonl")


def sync_judgement_files(db_path: Path, audit_dir: Path) -> int:
    """Import existing judge JSONL files in modification order (newest wins)."""
    if not db_path.exists():
        return 0
    files: list[tuple[Path, Any]] = []
    if audit_dir.is_dir():
        try:
            files = sorted(
                (
                    (path, path.stat())
                    for path in audit_dir.glob("judge_*.jsonl")
                    if is_judgement_file(path)
                ),
                key=lambda item: (item[1].st_mtime_ns, str(item[0])),
            )
        except OSError:
            files = []

    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("BEGIN IMMEDIATE")
        prepare(conn)
        changed = 0
        for path, stat in files:
            model = model_from_filename(path)
            judged_at = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict) or item.get("type") in ("detect", "fix"):
                    continue
                row = _normalize_record(item, model, judged_at)
                if row is None:
                    continue
                changed += conn.execute(UPSERT_SQL, row).rowcount
        conn.commit()
        return changed
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
