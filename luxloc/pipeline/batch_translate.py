"""Batch Translation Pipeline for Lux Renata using official Gemini Batch API.

Cost-saving features:
- Translates only missing/fallback rows (SQLite SHA-256 cache).
- Deduplicates identical source strings (translates each unique text once).
- Skips strings with no natural-language text (pure placeholders/empty).
- Array-in / array-out prompts: keys are not echoed, JSON is compact.
- Dynamic chunking sized by measured output-token budget.
- thinking_budget=0 to avoid thought token billing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

from luxloc.core import job_store

DEFAULT_SOURCE_ROOT = Path(
    r"E:\Platform\Steam\steamapps\workshop\content\1158310\3637096776\localization\english"
)
DEFAULT_OUTPUT_ROOT = Path("output/localization/simp_chinese")
DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_MODEL = "gemini-3.1-flash-lite"
# Large ID-map outputs (~25k tokens) occasionally produce malformed JSON.
# 40k source chars (~10k output tokens) keeps the remaining 1,068 rows at 5 requests.
MAX_SOURCE_CHARS_BUDGET = 40000
MAX_OUTPUT_TOKENS = 65536
DEFAULT_MAX_COST_USD = 1.0
DEFAULT_MAX_ATTEMPTS = 3
CHUNK_MAP_PATH = Path("batch_chunk_map.json")

ENTRY_PATTERN = re.compile(
    r'^\s*(?P<key>[A-Za-z0-9_]+)\s*:\s*(?P<version>\d+\s*)?'
    r'"(?P<value>(?:\\.|[^"\\])*)"',
    re.MULTILINE,
)

# CK3 control tokens stripped before checking whether any natural language remains.
TOKEN_PATTERN = re.compile(
    r'\$[A-Za-z0-9_]+\$|\[[^\]]+\]|#[A-Za-z0-9_]+|#!|@[A-Za-z0-9_]+!?'
)


def compute_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def has_translatable_text(text: str) -> bool:
    stripped = TOKEN_PATTERN.sub("", text)
    return bool(re.search(r"[A-Za-z]", stripped))


def quote_ck3(value: str) -> str:
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\\n", "\n")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return escaped.replace("\n", r"\n")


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
            retry_count INTEGER DEFAULT 0,
            PRIMARY KEY (file_path, key)
        )
        """
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(translations)")}
    if "retry_count" not in columns:
        conn.execute("ALTER TABLE translations ADD COLUMN retry_count INTEGER DEFAULT 0")
    conn.commit()
    return conn


def prune_db(conn: sqlite3.Connection, active_keys: set[tuple[str, str]]) -> int:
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


def pack_unique_sources(
    sources: list[str],
    max_chars: int | None = None,
) -> list[list[str]]:
    budget = MAX_SOURCE_CHARS_BUDGET if max_chars is None else max_chars
    chunks: list[list[str]] = []
    current: list[str] = []
    current_chars = 0
    for source in sources:
        item_chars = len(source) + 3  # JSON quotes/comma overhead
        if current and current_chars + item_chars > budget:
            chunks.append(current)
            current = []
            current_chars = 0
        current.append(source)
        current_chars += item_chars
    if current:
        chunks.append(current)
    return chunks


def main() -> int:
    parser = argparse.ArgumentParser(description="Gemini Batch API translation pipeline for Lux Renata.")
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument(
        "--max-requests",
        type=int,
        default=None,
        help="Only submit the first N batch requests (e.g. 1 to test the water).",
    )
    parser.add_argument(
        "--max-cost-usd",
        type=float,
        default=DEFAULT_MAX_COST_USD,
        help=f"Refuse submission when estimated cost exceeds this USD amount (default {DEFAULT_MAX_COST_USD}).",
    )
    parser.add_argument("--force", action="store_true", help="Submit even if an active batch job is tracked.")
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=DEFAULT_MAX_ATTEMPTS,
        help=f"Skip items already retried this many times (default {DEFAULT_MAX_ATTEMPTS}).",
    )
    parser.add_argument(
        "--source-char-budget",
        type=int,
        default=None,
        help="Override per-request source character budget (smaller = safer retry chunks).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Scan and estimate without calling API")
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

    conn = init_db(args.db_path)
    pruned_count = prune_db(conn, active_keys)
    if pruned_count > 0:
        print(f"Pruned {pruned_count} orphaned keys from SQLite cache.")

    cursor = conn.cursor()
    items_to_translate: list[tuple[str, str, str, str, str]] = []
    nontranslatable_count = 0
    exhausted_count = 0

    for rel_path, entries in file_entries.items():
        for entry in entries:
            key = entry["key"]
            source_text = entry["source_text"]
            s_hash = entry["source_hash"]
            cursor.execute(
                "SELECT translated_text, status, retry_count FROM translations WHERE file_path = ? AND key = ? AND source_hash = ?",
                (rel_path, key, s_hash),
            )
            row = cursor.fetchone()
            if row is not None and row[1] == "success":
                continue
            if not has_translatable_text(source_text):
                cursor.execute(
                    """
                    INSERT OR REPLACE INTO translations
                    (file_path, key, version, source_text, source_hash, translated_text, status, retry_count)
                    VALUES (?, ?, ?, ?, ?, ?, 'success', 0)
                    """,
                    (rel_path, key, entry["version"], source_text, s_hash, source_text),
                )
                nontranslatable_count += 1
                continue
            retry_count = int(row[2] or 0) if row is not None else 0
            if retry_count >= args.max_attempts:
                exhausted_count += 1
                continue
            items_to_translate.append((rel_path, key, entry["version"], source_text, s_hash))

    conn.commit()
    print(f"Items requiring translation (new or modified): {len(items_to_translate)}")
    if nontranslatable_count:
        print(f"Non-translatable placeholder entries skipped: {nontranslatable_count}")
    if exhausted_count:
        print(f"Items skipped due to max attempts ({args.max_attempts}): {exhausted_count}")

    # Unique source texts drive API cost (dedupe duplicates).
    unique_sources: list[str] = []
    seen_sources: set[str] = set()
    for _, _, _, source_text, _ in items_to_translate:
        if source_text not in seen_sources:
            seen_sources.add(source_text)
            unique_sources.append(source_text)
    budget = args.source_char_budget if args.source_char_budget is not None else MAX_SOURCE_CHARS_BUDGET
    chunks = pack_unique_sources(unique_sources, max_chars=budget)
    print(f"Unique source texts: {len(unique_sources)} -> {len(chunks)} batch requests")

    if not items_to_translate:
        print("No pending items. Exiting.")
        conn.close()
        return 0

    if args.max_requests is not None:
        if args.max_requests < 1:
            print("Error: --max-requests must be >= 1.", file=sys.stderr)
            conn.close()
            return 2
        chunks_to_send = chunks[:args.max_requests]
        selected_sources = {source for chunk in chunks_to_send for source in chunk}
        selected_items = [item for item in items_to_translate if item[3] in selected_sources]
        print(
            f"--max-requests {args.max_requests}: submitting {len(chunks_to_send)}/{len(chunks)} requests "
            f"({len(selected_sources)} unique sources, {len(selected_items)} rows)."
        )
    else:
        chunks_to_send = chunks
        selected_sources = set(unique_sources)
        selected_items = items_to_translate

    system_instruction = (
        "You are an expert CK3 (Crusader Kings 3) mod localization translator. "
        "The input is a JSON object mapping short numeric IDs to English localization strings. "
        "Translate every value into Simplified Chinese. "
        "CRITICAL RULES:\n"
        "1. Preserve every CK3 control token exactly as-is: variables ($...$), "
        "script commands/getters ([...]), formatting tags (#...# and #!), icons (@...! or @...), and newlines (\\n).\n"
        "2. Do not translate variable names or command expressions inside $...$ or [...].\n"
        "3. Return a JSON array with one object per input ID, in the form "
        '{"id": "<numeric id>", "text": "<translated string>"}. Do not skip, merge, add, or rename any ID. '
        "No markdown or explanation."
    )

    jsonl_lines = []
    chunk_map: dict[str, dict[str, str]] = {}
    payload_chars: list[int] = []
    total_source_chars = 0
    for chunk_idx, chunk in enumerate(chunks_to_send):
        custom_id = f"chunk_{chunk_idx}"
        id_map = {str(i): source for i, source in enumerate(chunk)}
        chunk_map[custom_id] = id_map
        payload_text = json.dumps(id_map, ensure_ascii=False)
        payload_chars.append(len(payload_text))
        total_source_chars += sum(len(source) for source in chunk)
        request_obj = {
            "custom_id": custom_id,
            "request": {
                "contents": [{"role": "user", "parts": [{"text": payload_text}]}],
                "system_instruction": {"parts": [{"text": system_instruction}]},
                "generation_config": {
                    "response_mime_type": "application/json",
                    "response_schema": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "text": {"type": "string"},
                            },
                            "required": ["id", "text"],
                        },
                    },
                    "max_output_tokens": MAX_OUTPUT_TOKENS,
                    "thinking_config": {"thinking_budget": 0},
                },
            },
        }
        jsonl_lines.append(json.dumps(request_obj, ensure_ascii=False))

    estimate = job_store.estimate_cost(
        payload_chars, total_source_chars, args.model, system_prompt_chars=len(system_instruction)
    )
    print(
        f"Estimated usage: requests={len(chunks_to_send)}, input_tokens~{estimate['prompt_tokens']}, "
        f"output_tokens~{estimate['output_tokens']}, cost~${estimate['cost_usd']:.4f} "
        f"(limit ${args.max_cost_usd:.2f})"
    )

    if args.dry_run:
        print("Dry run requested. Exiting without calling API.")
        conn.close()
        return 0

    if args.max_cost_usd > 0 and estimate["cost_usd"] > args.max_cost_usd:
        print(
            f"Error: estimated cost ${estimate['cost_usd']:.4f} exceeds --max-cost-usd ${args.max_cost_usd:.2f}. "
            "No API request was made.",
            file=sys.stderr,
        )
        conn.close()
        return 3

    active_jobs = job_store.get_active_jobs(args.db_path)
    if active_jobs and not args.force:
        names = ", ".join(row["job_id"] for row in active_jobs)
        print(
            f"Error: active batch job already tracked ({names}). Cancel it or pass --force to resubmit.",
            file=sys.stderr,
        )
        conn.close()
        return 4

    # Seed pending rows only for selected items; increment retry_count on resubmission.
    for rel_path, key, version, source_text, s_hash in selected_items:
        cursor.execute(
            """
            INSERT INTO translations
            (file_path, key, version, source_text, source_hash, translated_text, status, retry_count)
            VALUES (?, ?, ?, ?, ?, ?, 'pending', 1)
            ON CONFLICT(file_path, key) DO UPDATE SET
                version = excluded.version,
                source_text = excluded.source_text,
                source_hash = excluded.source_hash,
                translated_text = excluded.translated_text,
                status = 'pending',
                retry_count = COALESCE(translations.retry_count, 0) + 1
            """,
            (rel_path, key, version, source_text, s_hash, source_text),
        )
    conn.commit()

    jsonl_path = Path("batch_requests.jsonl")
    jsonl_path.write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")
    CHUNK_MAP_PATH.write_text(json.dumps(chunk_map, ensure_ascii=False), encoding="utf-8")
    print(f"Wrote {jsonl_path} and {CHUNK_MAP_PATH}")

    from google import genai

    client = genai.Client(api_key=api_key)
    print("Uploading batch requests file to Gemini API...")
    uploaded_file = client.files.upload(
        file=jsonl_path,
        config=dict(mime_type="application/jsonl", display_name="lux_renata_batch_translation.jsonl"),
    )
    print(f"File uploaded successfully. File name/URI: {uploaded_file.name}")

    print(f"Submitting Batch Job using model {args.model}...")
    job = client.batches.create(model=args.model, src=uploaded_file.name)
    job_store.create_job(
        args.db_path,
        job.name,
        args.model,
        chunk_count=len(chunks_to_send),
        unique_source_count=len(selected_sources),
        row_count=len(selected_items),
        estimated_prompt_tokens=int(estimate["prompt_tokens"]),
        estimated_output_tokens=int(estimate["output_tokens"]),
        estimated_cost_usd=float(estimate["cost_usd"]),
    )
    print(f"Batch job created successfully! Job ID/Name: {job.name}")
    print("Batch job is running asynchronously on Google servers.")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
