"""Key-level contextual retranslation for unresolved shared-source rows.

Scope: rows whose English source is shared by multiple keys, that belong to
the five high-priority triage buckets (article_fragment, name_particle,
whitespace_fragment, affix_key, function_word_homonym), that are not already
resolved by deterministic rules, and that are not logged in retranslation_log.
Low-priority buckets, phrases, placeholders and single-use sources are out of
scope.

Each target is sent to Gemini with its key name, file path, category, current
translation, official Simplified Chinese value (when present) and sibling keys
sharing the same English source. Results are validated, written back to the
single (file_path, key) row, logged, and patched into the output YAML files.

Usage:
    uv run python cli.py retranslate-unresolved-shared --dry-run
    uv run python cli.py retranslate-unresolved-shared --limit 40
    uv run python cli.py retranslate-unresolved-shared --buckets name_particle,affix_key
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from luxloc.core.apply_results import compute_hash, parse_json_payload
from luxloc.core.apply_translation_rules import output_path_for, patch_yaml_text
from luxloc.core.ck3_validator import validate_translation
from luxloc.core import job_store
from luxloc.quality import triage_shared_sources as triage
from luxloc.core.translation_rules import (
    DEFAULT_VANILLA_ROOT,
    NAME_PARTICLE_RE,
    ReferenceIndex,
    default_reference,
    forced_translation,
    is_structural_key,
    load_reference_index,
)

DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_OUTPUT_ROOT = Path("output/localization/simp_chinese")
DEFAULT_REPORT_DIR = Path(".scratch/contextual_retranslation")
DEFAULT_MODEL = "gemini-3.1-flash-lite"
DEFAULT_CHUNK_SIZE = 20
DEFAULT_MAX_COST_USD = 0.5

LOG_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS retranslation_log (
    file_path TEXT NOT NULL,
    key TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    old_text TEXT,
    new_text TEXT,
    bucket TEXT,
    model TEXT,
    created_at TEXT,
    PRIMARY KEY (file_path, key, source_hash)
)
"""

SYSTEM_INSTRUCTION = """You are a Simplified Chinese reviewer for a Crusader Kings III mod.
Each item is one localization key. Its English `source` is shared by several keys and was translated out of context, so `current_translation` may be wrong. Translate `source` for THIS key using `key`, `file`, `category`, `official_cn` (official CK3 Simplified Chinese for the same key, if present) and `same_source_keys`. Do not blindly reuse `current_translation`.

Rules:
1. Preserve CK3 tokens exactly: $...$, [...], #...#, #!, @...!; keep \\n.
2. Use `official_cn` when present unless it clearly does not fit `source`.
3. Culture/people/dynasty names: standard Chinese names. `language_*_name` usually ends with 语. Name particles (`dynnpat_*`/`dynnp_*`): transliteration plus middle dot and trailing space as appropriate, e.g. "阿普· "; suffixes: the particle only.
4. Never return `source` unchanged unless it is an established Latin proper noun or untranslatable.
5. Preserve leading/trailing spaces of `source`.
Return one {"id","text"} per input id; no markdown or explanations.
"""


def _logged_keys(db_path: Path) -> set[tuple[str, str, str]]:
    conn = sqlite3.connect(db_path)
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retranslation_log'"
        ).fetchone()
        if not exists:
            return set()
        rows = conn.execute("SELECT file_path, key, source_hash FROM retranslation_log").fetchall()
        return {(row[0], row[1], row[2]) for row in rows}
    finally:
        conn.close()


def collect_targets(
    db_path: Path,
    reference: ReferenceIndex | None,
    buckets: list[str] | None = None,
    limit: int | None = None,
    force: bool = False,
    include_untranslated_structural: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Return (targets, skipped_logged). Targets are sorted by bucket priority."""
    rows = triage.load_rows(db_path)
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[row["source_text"]].append(row)
    shared = {source: entries for source, entries in groups.items() if len(entries) > 1}

    logged = set() if force else _logged_keys(db_path)
    allowed = set(buckets) if buckets else set(triage.SUSPICIOUS_BUCKETS)
    targets: list[dict[str, Any]] = []
    skipped_logged = 0
    for record in triage.build_records(shared, reference):
        if record["bucket"] not in allowed or record["bucket"] not in triage.SUSPICIOUS_BUCKETS:
            continue
        source = record["source_text"]
        source_hash = compute_hash(source)
        group_entries = sorted(shared[source], key=lambda e: (e["file_path"], e["key"]))
        for entry in record["keys"]:
            if (entry["file_path"], entry["key"], source_hash) in logged:
                skipped_logged += 1
                continue
            siblings = [
                f"{other['key']}={other['translated_text']}"
                for other in group_entries
                if other["key"] != entry["key"]
            ][:6]
            targets.append(
                {
                    "file_path": entry["file_path"],
                    "key": entry["key"],
                    "source_text": source,
                    "source_hash": source_hash,
                    "current": entry["translated_text"] or "",
                    "bucket": record["bucket"],
                    "official_cn": (reference.cn.get(entry["key"]) if reference else None),
                    "siblings": siblings,
                }
            )
            if limit is not None and len(targets) >= limit:
                return targets, skipped_logged

    if include_untranslated_structural:
        seen = {(target["file_path"], target["key"]) for target in targets}
        for row in rows:
            key = row["key"]
            source = row["source_text"]
            if not is_structural_key(key) or not triage.has_natural_language(source):
                continue
            if (row["translated_text"] or "") != source:
                continue
            if (row["file_path"], key) in seen:
                continue
            source_hash = compute_hash(source)
            if not force and (row["file_path"], key, source_hash) in logged:
                skipped_logged += 1
                continue
            if forced_translation(key, source, reference) is not None:
                continue
            bucket = "name_particle" if NAME_PARTICLE_RE.match(key) else "affix_key"
            if bucket not in allowed:
                continue
            group_entries = sorted(groups.get(source, []), key=lambda e: (e["file_path"], e["key"]))
            siblings = [
                f"{other['key']}={other['translated_text']}"
                for other in group_entries
                if not (other["file_path"] == row["file_path"] and other["key"] == key)
            ][:6]
            targets.append(
                {
                    "file_path": row["file_path"],
                    "key": key,
                    "source_text": source,
                    "source_hash": source_hash,
                    "current": row["translated_text"] or "",
                    "bucket": bucket,
                    "official_cn": (reference.cn.get(key) if reference else None),
                    "siblings": siblings,
                }
            )
            if limit is not None and len(targets) >= limit:
                return targets, skipped_logged
    return targets, skipped_logged


def payload_item(index: int, target: dict[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": str(index),
        "key": target["key"],
        "file": target["file_path"],
        "category": target["bucket"],
        "source": target["source_text"],
        "current_translation": target["current"],
    }
    if target.get("official_cn"):
        item["official_cn"] = target["official_cn"]
    if target.get("siblings"):
        item["same_source_keys"] = target["siblings"]
    return item


def chunk_targets(targets: list[dict[str, Any]], chunk_size: int) -> list[list[tuple[int, dict[str, Any]]]]:
    """Pack targets into requests without splitting rows that share a source.

    `collect_targets` emits rows of the same source_text contiguously, so a new
    request only starts at a source boundary once `chunk_size` is reached.
    Sibling keys therefore stay in the same request and get consistent answers;
    a single source group larger than `chunk_size` becomes one larger request.
    """
    chunks: list[list[tuple[int, dict[str, Any]]]] = []
    current: list[tuple[int, dict[str, Any]]] = []
    for index, target in enumerate(targets):
        if current and len(current) >= chunk_size and target["source_text"] != current[-1][1]["source_text"]:
            chunks.append(current)
            current = []
        current.append((index, target))
    if current:
        chunks.append(current)
    return chunks


def normalize_spacing(source: str, translated: str) -> str:
    """Mirror leading/trailing whitespace of the source (concatenation fragments)."""
    core = translated.strip()
    if not core:
        return translated
    lead = source[: len(source) - len(source.lstrip())]
    trail = source[len(source.rstrip()):]
    return f"{lead}{core}{trail}"


def apply_retranslation_results(
    db_path: Path,
    output_root: Path,
    accepted: list[dict[str, Any]],
    model: str,
) -> dict[str, Any]:
    """Write accepted key-level results to the DB/log and patch output YAML files."""
    result: dict[str, Any] = {"rows_updated": 0, "files_patched": 0, "missing_files": [], "missing_keys": []}
    if not accepted:
        return result
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(LOG_TABLE_SQL)
        for item in accepted:
            conn.execute(
                "UPDATE translations SET translated_text = ?, status = 'success' "
                "WHERE file_path = ? AND key = ? AND source_hash = ?",
                (item["new_text"], item["file_path"], item["key"], item["source_hash"]),
            )
            conn.execute(
                "INSERT OR REPLACE INTO retranslation_log "
                "(file_path, key, source_hash, old_text, new_text, bucket, model, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item["file_path"],
                    item["key"],
                    item["source_hash"],
                    item["current"],
                    item["new_text"],
                    item["bucket"],
                    model,
                    now,
                ),
            )
            result["rows_updated"] += 1
        conn.commit()
    finally:
        conn.close()

    by_file: dict[str, dict[str, str]] = defaultdict(dict)
    for item in accepted:
        by_file[item["file_path"]][item["key"]] = item["new_text"]
    for file_path, replacements in by_file.items():
        out_path = output_path_for(output_root, file_path)
        if not out_path.exists():
            result["missing_files"].append(str(out_path))
            continue
        content = out_path.read_text(encoding="utf-8-sig")
        new_content, missing_keys = patch_yaml_text(content, replacements)
        out_path.write_text(new_content, encoding="utf-8-sig")
        result["files_patched"] += 1
        result["missing_keys"].extend(f"{out_path.name}:{key}" for key in missing_keys)
    return result


def call_gemini(client: Any, model: str, payload_text: str) -> tuple[str, int, int]:
    schema = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "text": {"type": "string"}},
            "required": ["id", "text"],
        },
    }
    response = client.models.generate_content(
        model=model,
        contents=payload_text,
        config={
            "system_instruction": SYSTEM_INSTRUCTION,
            "response_mime_type": "application/json",
            "response_schema": schema,
            "max_output_tokens": 8192,
            "thinking_config": {"thinking_budget": 0},
        },
    )
    usage = getattr(response, "usage_metadata", None)
    prompt_tokens = int(getattr(usage, "prompt_token_count", 0) or 0) if usage else 0
    output_tokens = int(getattr(usage, "candidates_token_count", 0) or 0) if usage else 0
    return response.text or "", prompt_tokens, output_tokens


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Key-level contextual retranslation via Gemini for shared-source rows left unresolved "
            "after triage and deterministic rules (high-priority buckets only)."
        )
    )
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--vanilla-root", type=Path, default=None)
    parser.add_argument("--no-reference", action="store_true")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE)
    parser.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST_USD)
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N targets.")
    parser.add_argument(
        "--buckets",
        default=None,
        help="Comma-separated bucket names (default: all high-priority buckets).",
    )
    parser.add_argument("--force", action="store_true", help="Ignore retranslation_log and redo logged rows.")
    parser.add_argument(
        "--include-untranslated-structural",
        action="store_true",
        help=(
            "Also include structural keys (dynnpat_/dynnp_ particles, *_prefix/*_suffix/*_postfix affixes) "
            "whose translation is still the raw English source, even when the source is not shared."
        ),
    )
    parser.add_argument("--dry-run", action="store_true", help="Show targets and estimated cost without calling API.")
    parser.add_argument("--report-dir", type=Path, default=DEFAULT_REPORT_DIR)
    args = parser.parse_args(argv)

    if not args.db_path.exists():
        print(f"Error: database not found: {args.db_path}", file=sys.stderr)
        return 1
    if args.chunk_size < 1:
        print("Error: --chunk-size must be >= 1.", file=sys.stderr)
        return 2
    if args.limit is not None and args.limit < 1:
        print("Error: --limit must be >= 1.", file=sys.stderr)
        return 2

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key and not args.dry_run:
        print("Error: GEMINI_API_KEY environment variable is not set.", file=sys.stderr)
        return 2

    reference = None
    if not args.no_reference:
        reference = load_reference_index(args.vanilla_root) if args.vanilla_root else default_reference()

    buckets = [b.strip() for b in args.buckets.split(",") if b.strip()] if args.buckets else None
    unknown = [b for b in (buckets or []) if b not in triage.SUSPICIOUS_BUCKETS]
    if unknown:
        print(
            f"Error: unknown bucket(s): {', '.join(unknown)}. Valid: {', '.join(triage.SUSPICIOUS_BUCKETS)}",
            file=sys.stderr,
        )
        return 2

    targets, skipped_logged = collect_targets(
        args.db_path,
        reference,
        buckets=buckets,
        limit=args.limit,
        force=args.force,
        include_untranslated_structural=args.include_untranslated_structural,
    )
    chunks = chunk_targets(targets, args.chunk_size)
    payloads = [
        json.dumps([payload_item(index, target) for index, target in chunk], ensure_ascii=False)
        for chunk in chunks
    ]
    payload_chars = [len(payload) for payload in payloads]
    source_chars = sum(len(t["source_text"]) + len(t["current"]) + 8 for t in targets)
    estimate = job_store.estimate_cost(payload_chars, source_chars, args.model, len(SYSTEM_INSTRUCTION))

    by_bucket = Counter(t["bucket"] for t in targets)
    print(f"Targets: {len(targets)} rows ({len(chunks)} request(s), chunk size {args.chunk_size})")
    for name in triage.SUSPICIOUS_BUCKETS:
        if by_bucket.get(name):
            print(f"  {name}: {by_bucket[name]}")
    print(f"Skipped (already in retranslation_log): {skipped_logged}")
    print(
        f"Estimated: input~{estimate['prompt_tokens']} tokens, output~{estimate['output_tokens']} tokens, "
        f"cost~${estimate['cost_usd']:.4f} (limit ${args.max_cost_usd:.2f}, model {args.model})"
    )
    if not targets:
        print("No targets. Nothing to do.")
        return 0

    if args.dry_run:
        print("--- sample payload item ---")
        print(json.dumps(payload_item(0, targets[0]), ensure_ascii=False, indent=2))
        print("Dry run requested. Exiting without calling API.")
        return 0

    if args.max_cost_usd > 0 and float(estimate["cost_usd"]) > args.max_cost_usd:
        print(
            f"Error: estimated cost ${estimate['cost_usd']:.4f} exceeds --max-cost-usd ${args.max_cost_usd:.2f}. "
            "No API request was made.",
            file=sys.stderr,
        )
        return 3

    from google import genai

    # v1beta supports system_instruction for every Gemini model (v1 rejects it for 2.5-*).
    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
    args.report_dir.mkdir(parents=True, exist_ok=True)
    run_log_path = args.report_dir / "last_run.jsonl"
    accepted: list[dict[str, Any]] = []
    run_rows: list[dict[str, Any]] = []
    rejected: list[tuple[dict[str, Any], str]] = []
    prompt_tokens = output_tokens = 0
    chunk_errors = 0
    missing_answers = 0

    for chunk, payload in zip(chunks, payloads):
        try:
            text, p_tokens, o_tokens = call_gemini(client, args.model, payload)
            prompt_tokens += p_tokens
            output_tokens += o_tokens
        except Exception as exc:
            chunk_errors += 1
            print(f"Error: request failed for chunk starting at id {chunk[0][0]}: {exc}", file=sys.stderr)
            for _, target in chunk:
                run_rows.append({**{k: target[k] for k in ("file_path", "key", "source_text", "current", "bucket")}, "new_text": "", "accepted": False, "reason": f"chunk_error: {exc}"})
            continue
        parsed = parse_json_payload(text)
        answers: dict[str, str] = {}
        if isinstance(parsed, list):
            for record in parsed:
                if isinstance(record, dict) and isinstance(record.get("text"), str):
                    answers[str(record.get("id", ""))] = record["text"]
        for index, target in chunk:
            answer = answers.get(str(index))
            if answer is None:
                missing_answers += 1
                run_rows.append({**{k: target[k] for k in ("file_path", "key", "source_text", "current", "bucket")}, "new_text": "", "accepted": False, "reason": "missing_answer"})
                continue
            new_text = normalize_spacing(target["source_text"], answer)
            valid, reason = validate_translation(target["source_text"], new_text)
            run_rows.append({**{k: target[k] for k in ("file_path", "key", "source_text", "current", "bucket")}, "new_text": new_text, "accepted": valid, "reason": reason})
            if valid:
                accepted.append({**target, "new_text": new_text})
            else:
                rejected.append((target, f"{reason}: {new_text!r}"))

    with run_log_path.open("w", encoding="utf-8") as handle:
        for row in run_rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    applied = apply_retranslation_results(args.db_path, args.output_root, accepted, args.model)
    actual_cost = job_store.actual_cost(prompt_tokens, output_tokens, args.model)
    print(
        f"Done: accepted={len(accepted)}, rejected={len(rejected)}, missing_answers={missing_answers}, "
        f"chunk_errors={chunk_errors}"
    )
    print(f"Tokens: input={prompt_tokens}, output={output_tokens}, est. cost=${actual_cost:.4f}")
    print(f"DB rows updated: {applied['rows_updated']}; YAML files patched: {applied['files_patched']}")
    for path in applied["missing_files"]:
        print(f"Warning: output file not found: {path}", file=sys.stderr)
    for item in applied["missing_keys"]:
        print(f"Warning: entry not found in output: {item}", file=sys.stderr)
    for target, reason in rejected[:10]:
        print(f"  rejected {target['key']}: {reason}", file=sys.stderr)
    print(f"Run log: {run_log_path}")
    return 0 if (chunk_errors == 0 or accepted) else 1


if __name__ == "__main__":
    raise SystemExit(main())
