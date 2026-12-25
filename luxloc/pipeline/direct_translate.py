"""Synchronously translate remaining failed/missing entries without Batch API."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from luxloc.core.apply_results import apply_results
from luxloc.pipeline import batch_translate as bt

DEFAULT_SOURCE_ROOT = bt.DEFAULT_SOURCE_ROOT
DEFAULT_OUTPUT_ROOT = bt.DEFAULT_OUTPUT_ROOT
DEFAULT_DB_PATH = bt.DEFAULT_DB_PATH
DEFAULT_MODEL = bt.DEFAULT_MODEL


def main() -> int:
    parser = argparse.ArgumentParser(description="Synchronous direct API translation for remaining entries.")
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--source-char-budget", type=int, default=bt.MAX_SOURCE_CHARS_BUDGET)
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("Error: GEMINI_API_KEY environment variable is not set.", file=sys.stderr)
        return 2
    if not args.source_root.exists():
        print(f"Error: source root not found: {args.source_root}", file=sys.stderr)
        return 1

    yml_files = list(args.source_root.glob("**/*.yml"))
    file_entries: dict[str, list[dict[str, str]]] = {}
    active_keys: set[tuple[str, str]] = set()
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
        for match in bt.ENTRY_PATTERN.finditer(content):
            entries.append({
                "key": match.group("key"),
                "version": (match.group("version") or "").strip(),
                "source_text": match.group("value"),
                "source_hash": bt.compute_hash(match.group("value")),
            })
            active_keys.add((rel_path, match.group("key")))
        if entries:
            file_entries[rel_path] = entries

    conn = bt.init_db(args.db_path)
    bt.prune_db(conn, active_keys)
    cursor = conn.cursor()
    items_to_translate: list[tuple[str, str, str, str, str]] = []
    for rel_path, entries in file_entries.items():
        for entry in entries:
            key = entry["key"]
            source_text = entry["source_text"]
            s_hash = entry["source_hash"]
            cursor.execute(
                "SELECT status FROM translations WHERE file_path = ? AND key = ? AND source_hash = ?",
                (rel_path, key, s_hash),
            )
            row = cursor.fetchone()
            if row is not None and row[0] == "success":
                continue
            if not bt.has_translatable_text(source_text):
                continue
            items_to_translate.append((rel_path, key, entry["version"], source_text, s_hash))

    conn.close()
    if not items_to_translate:
        print("No pending/fallback items.")
        return 0

    unique_sources = list(dict.fromkeys(item[3] for item in items_to_translate))
    chunks = bt.pack_unique_sources(unique_sources, max_chars=args.source_char_budget)
    print(
        f"Direct sync translate: {len(items_to_translate)} rows, {len(unique_sources)} unique sources, "
        f"{len(chunks)} chunk(s), model={args.model}"
    )

    from google import genai

    client = genai.Client(api_key=api_key)
    system_instruction = (
        "You are an expert CK3 (Crusader Kings 3) mod localization translator. "
        "The input is a JSON object mapping short numeric IDs to English localization strings. "
        "Translate every value into Simplified Chinese. "
        "CRITICAL RULES:\n"
        "1. Preserve every CK3 control token exactly as-is: variables ($...$), "
        "script commands/getters ([...]), formatting tags (#...# and #!), icons (@...! or @...), and newlines (\\n).\n"
        "2. Do not translate variable names or command expressions inside $...$ or [...].\n"
        "3. Return a JSON array with one object per input ID: "
        '{"id": "<numeric id>", "text": "<translated string>"}. No markdown or explanation.'
    )
    schema = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "text": {"type": "string"}},
            "required": ["id", "text"],
        },
    }

    lines: list[str] = []
    chunk_map: dict[str, dict[str, str]] = {}
    for idx, chunk in enumerate(chunks):
        custom_id = f"chunk_{idx}"
        id_map = {str(i): source for i, source in enumerate(chunk)}
        chunk_map[custom_id] = id_map
        print(f"  Calling API for {custom_id} ({len(chunk)} strings)...")
        response = client.models.generate_content(
            model=args.model,
            contents=json.dumps(id_map, ensure_ascii=False),
            config={
                "system_instruction": system_instruction,
                "response_mime_type": "application/json",
                "response_schema": schema,
                "max_output_tokens": bt.MAX_OUTPUT_TOKENS,
                "thinking_config": {"thinking_budget": 0},
            },
        )
        text = response.text or ""
        usage = getattr(response, "usage_metadata", None)
        prompt_tokens = int(getattr(usage, "prompt_token_count", 0) or 0) if usage else 0
        output_tokens = int(getattr(usage, "candidates_token_count", 0) or 0) if usage else 0
        line = {
            "custom_id": custom_id,
            "response": {
                "candidates": [{"content": {"parts": [{"text": text}]}}],
                "usageMetadata": {
                    "promptTokenCount": prompt_tokens,
                    "candidatesTokenCount": output_tokens,
                },
            },
        }
        lines.append(json.dumps(line, ensure_ascii=False))

    results_path = Path("batch_results_downloaded.jsonl")
    results_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    bt.CHUNK_MAP_PATH.write_text(json.dumps(chunk_map, ensure_ascii=False), encoding="utf-8")
    summary = apply_results(
        results_path=results_path,
        source_root=args.source_root,
        db_path=args.db_path,
        output_root=args.output_root,
        chunk_map_path=bt.CHUNK_MAP_PATH,
        model=args.model,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
