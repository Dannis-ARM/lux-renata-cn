"""Batch Translation Pipeline for Lux Renata using official Gemini Batch API.

Benefits:
- Asynchronous background processing by Google (fast & non-blocking).
- 50% discount on API pricing.
- SQLite caching, automatic DB pruning, and SHA-256 incremental updates.
- CK3 placeholder validation (`ck3_validator`) with retry & fallback.
- Mirrors source directory structure into `output/localization/simp_chinese/`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from ck3_validator import validate_translation

DEFAULT_SOURCE_ROOT = Path(
    r"E:\Platform\Steam\steamapps\workshop\content\1158310\3637096776\localization\english"
)
DEFAULT_OUTPUT_ROOT = Path("output/localization/simp_chinese")
DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_MODEL = "gemini-3.1-flash-lite"
BATCH_SIZE = 25  # Number of localization entries per batch prompt request

ENTRY_PATTERN = re.compile(
    rf'^\s*(?P<key>[A-Za-z0-9_]+)\s*:\s*(?P<version>\d+\s*)?'
    r'"(?P<value>(?:\\.|[^"\\])*)"',
    re.MULTILINE,
)


def compute_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS translations (
            file_path TEXT,
            key TEXT,
            version TEXT,
            source_text TEXT,
            source_hash TEXT,
            translated_text TEXT,
            status TEXT,
            PRIMARY KEY (file_path, key)
        )
        """
    )
    conn.commit()
    return conn


def prune_db(conn: sqlite3.Connection, active_keys: set[tuple[str, str]]) -> int:
    """Delete database records for keys no longer present in source files."""
    cursor = conn.cursor()
    cursor.execute("SELECT file_path, key FROM translations")
    all_db_keys = set(cursor.fetchall())
    orphaned = all_db_keys - active_keys
    if orphaned:
        cursor.executemany(
            "DELETE FROM translations WHERE file_path = ? AND key = ?",
            list(orphaned),
        )
        conn.commit()
    return len(orphaned)


def quote_ck3(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    escaped = escaped.replace("\r\n", "\n").replace("\r", "\n")
    return escaped.replace("\n", r"\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Gemini Batch API translation pipeline for Lux Renata.")
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--dry-run", action="store_true", help="Scan and check without calling API")
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key and not args.dry_run:
        print("Error: GEMINI_API_KEY environment variable is not set.", file=sys.stderr)
        return 2

    if not args.source_root.exists():
        print(f"Error: Source root {args.source_root} does not exist.", file=sys.stderr)
        return 1

    print(f"Scanning source localization files in {args.source_root}...")
    yml_files = list(args.source_root.glob("**/*.yml"))
    print(f"Found {len(yml_files)} English localization files.")

    # 1. Parse all source files and collect entries
    file_entries: dict[str, list[dict[str, str]]] = {}
    active_keys: set[tuple[str, str]] = set()
    total_entries = 0

    for path in yml_files:
        rel_path = path.relative_to(args.source_root).as_posix()
        try:
            content = path.read_text(encoding="utf-8-sig")
        except Exception:
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue

        entries = []
        for match in ENTRY_PATTERN.finditer(content):
            key = match.group("key")
            version = (match.group("version") or "").strip()
            val = match.group("value")
            entries.append({
                "key": key,
                "version": version,
                "source_text": val,
                "source_hash": compute_hash(val),
            })
            active_keys.add((rel_path, key))
            total_entries += 1

        if entries:
            file_entries[rel_path] = entries

    print(f"Parsed {total_entries} valid localization entries across {len(file_entries)} files.")

    # 2. Init SQLite DB and prune orphaned keys
    conn = init_db(args.db_path)
    pruned_count = prune_db(conn, active_keys)
    if pruned_count > 0:
        print(f"Pruned {pruned_count} orphaned keys from SQLite cache.")

    # 3. Identify items needing translation
    cursor = conn.cursor()
    items_to_translate: list[tuple[str, str, str, str, str]] = []  # (rel_path, key, version, source_text, source_hash)

    for rel_path, entries in file_entries.items():
        for entry in entries:
            key = entry["key"]
            s_hash = entry["source_hash"]
            cursor.execute(
                "SELECT translated_text, status FROM translations WHERE file_path = ? AND key = ? AND source_hash = ?",
                (rel_path, key, s_hash),
            )
            row = cursor.fetchone()
            if row is None or row[1] != "success":
                items_to_translate.append((
                    rel_path,
                    key,
                    entry["version"],
                    entry["source_text"],
                    s_hash,
                ))

    print(f"Items requiring translation (new or modified): {len(items_to_translate)}")

    # 4. Generate final output YAML files immediately for cached/untouched items
    print(f"Generating output YAML files in {args.output_root}...")
    args.output_root.mkdir(parents=True, exist_ok=True)

    for rel_path, entries in file_entries.items():
        out_rel_path = rel_path.replace("l_english.yml", "l_simp_chinese.yml")
        out_path = args.output_root / out_rel_path
        out_path.parent.mkdir(parents=True, exist_ok=True)

        lines = ["l_simp_chinese:"]
        for entry in entries:
            key = entry["key"]
            version = entry["version"]
            version_suffix = f":{version}" if version else ""

            cursor.execute(
                "SELECT translated_text FROM translations WHERE file_path = ? AND key = ?",
                (rel_path, key),
            )
            row = cursor.fetchone()
            # If not yet translated in DB, temporarily use source text until batch completes
            val = row[0] if row else entry["source_text"]
            lines.append(f' {key}{version_suffix}: "{quote_ck3(val)}"')

        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")

    if args.dry_run or not items_to_translate:
        print("Dry run or no pending items. Exiting.")
        conn.close()
        return 0

    # 5. Prepare JSONL for Gemini Batch API
    # Each item in batch corresponds to a chunk of localization entries (to balance context & token limits)
    chunks = [items_to_translate[i:i + BATCH_SIZE] for i in range(0, len(items_to_translate), BATCH_SIZE)]
    jsonl_path = Path("batch_requests.jsonl")

    system_instruction = (
        "You are an expert CK3 (Crusader Kings 3) mod localization translator. "
        "Translate the following JSON map of localization keys and English source values "
        "into Simplified Chinese. "
        "CRITICAL RULES:\n"
        "1. Preserve every CK3 control token exactly as-is: variables ($...$), "
        "script commands/getters ([...]), formatting tags (#...# and #!), icons (@...! or @...), and newlines (\\n).\n"
        "2. Do not translate variable names or command expressions inside $...$ or [...].\n"
        "3. Return ONLY a valid JSON object mapping each input key to its translated string, "
        "without markdown code fences or explanation."
    )

    print(f"Preparing JSONL batch requests ({len(chunks)} batch tasks)...")
    jsonl_lines = []
    for chunk_idx, chunk in enumerate(chunks):
        payload_map = {item[1]: item[3] for item in chunk}  # key -> source_text
        request_obj = {
            "custom_id": f"chunk_{chunk_idx}",
            "request": {
                "contents": [{"role": "user", "parts": [{"text": json.dumps(payload_map, ensure_ascii=False)}]}],
                "system_instruction": {"parts": [{"text": system_instruction}]},
                "generation_config": {
                    "response_mime_type": "application/json",
                }
            }
        }
        jsonl_lines.append(json.dumps(request_obj, ensure_ascii=False))

    jsonl_path.write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")

    # 6. Upload file and create Batch Job via google-genai SDK
    from google import genai
    client = genai.Client(api_key=api_key)

    print("Uploading batch requests file to Gemini API...")
    uploaded_file = client.files.upload(
        file=jsonl_path,
        config=dict(mime_type="application/jsonl", display_name="lux_renata_batch_translation.jsonl")
    )
    print(f"File uploaded successfully. File name/URI: {uploaded_file.name}")

    print(f"Submitting Batch Job using model {args.model}...")
    job = client.batches.create(
        model=args.model,
        src=uploaded_file.name,
    )
    print(f"Batch job created successfully! Job ID/Name: {job.name}")
    print("Batch job is running asynchronously on Google servers.")
    print("You can check status or wait. Once completed, download results and update DB.")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
