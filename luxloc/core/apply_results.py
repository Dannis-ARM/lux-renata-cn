"""Apply downloaded Gemini Batch results to SQLite and regenerate CK3 YAML files.

Supports both result formats:
- Legacy: JSON object mapping localization key -> translation.
- New: JSON array of translations, mapped back via batch_chunk_map.json.
Also preserves previously successful rows when applying incremental batch runs.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from luxloc.core.ck3_validator import validate_translation
from luxloc.core.pack_mod import write_descriptor
from luxloc.core.translation_rules import ReferenceIndex, default_reference, forced_translation
from luxloc.core import job_store

CHUNK_MAP_PATH = Path("batch_chunk_map.json")

ENTRY_PATTERN = re.compile(
    r'^\s*(?P<key>[A-Za-z0-9_]+)\s*:\s*(?P<version>\d+\s*)?'
    r'"(?P<value>(?:\\.|[^"\\])*)"',
    re.MULTILINE,
)


def compute_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def quote_ck3(value: str) -> str:
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\\n", "\n")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return escaped.replace("\n", r"\n")


def parse_json_payload(text: str) -> Any | None:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*`*\s*$", "", cleaned)
    candidates = [cleaned]
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start, end = cleaned.find(open_ch), cleaned.rfind(close_ch)
        if start != -1 and end > start:
            candidates.append(cleaned[start:end + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except Exception:
            continue
    try:
        return _repair_id_map_object(cleaned)
    except Exception:
        return None


def _repair_id_map_object(text: str) -> dict[str, str] | None:
    """Best-effort parser for ID-keyed objects with missing opening quotes/trailing commas."""
    decoder = json.JSONDecoder()
    start = text.find("{")
    if start == -1:
        return None
    n = len(text)
    i = start + 1
    result: dict[str, str] = {}
    while i < n:
        while i < n and text[i] in " \t\r\n,":
            i += 1
        if i >= n or text[i] == "}":
            break
        if text[i] != '"':
            return None
        try:
            key, i = decoder.raw_decode(text, i)
        except Exception:
            return None
        while i < n and text[i] in " \t\r\n":
            i += 1
        if i >= n or text[i] != ":":
            return None
        i += 1
        while i < n and text[i] in " \t\r\n":
            i += 1
        if i < n and text[i] == '"':
            try:
                value, i = decoder.raw_decode(text, i)
            except Exception:
                return None
        else:
            value_start = i
            j = i
            while j < n:
                if text[j] == ",":
                    k = j + 1
                    while k < n and text[k] in " \t\r\n":
                        k += 1
                    if k < n and text[k] == '"':
                        m = k + 1
                        while m < n and text[m].isdigit():
                            m += 1
                        if m > k + 1 and m < n and text[m] == '"':
                            m += 1
                            while m < n and text[m] in " \t\r\n":
                                m += 1
                            if m < n and text[m] == ":":
                                break
                elif text[j] == "}":
                    break
                j += 1
            value = text[value_start:j].strip()
            i = j
        result[str(key)] = str(value)
    return result or None


def load_chunk_map(path: Path = CHUNK_MAP_PATH) -> dict[str, list[str] | dict[str, str]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, list[str] | dict[str, str]] = {}
    for key, value in data.items():
        if isinstance(value, list):
            result[str(key)] = [str(x) for x in value]
        elif isinstance(value, dict):
            result[str(key)] = {str(k): str(v) for k, v in value.items()}
    return result


def load_results(
    results_path: Path,
    chunk_map_path: Path = CHUNK_MAP_PATH,
) -> tuple[dict[str, str], dict[str, str], dict[str, int]]:
    """Load results.

    Returns:
        (source_translations, key_translations, stats)
    """
    chunk_map = load_chunk_map(chunk_map_path)
    source_translations: dict[str, str] = {}
    key_translations: dict[str, str] = {}
    stats: dict[str, Any] = {
        "lines": 0,
        "ok_chunks": 0,
        "failed_chunks": 0,
        "parse_failed_chunks": 0,
        "prompt_tokens": 0,
        "output_tokens": 0,
        "thought_tokens": 0,
        "error_details": [],
    }
    errors: list[dict[str, Any]] = stats["error_details"]

    def add_error(custom_id: str, reason: str, detail: str, **extra: Any) -> None:
        entry: dict[str, Any] = {"custom_id": custom_id, "reason": reason, "detail": detail}
        entry.update(extra)
        errors.append(entry)

    for line in results_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        stats["lines"] += 1
        try:
            obj = json.loads(line)
        except Exception as exc:
            stats["parse_failed_chunks"] += 1
            add_error("", "result_line_json", str(exc))
            continue
        custom_id = str(obj.get("custom_id", ""))
        response = obj.get("response") or {}
        usage = response.get("usageMetadata") or response.get("usage_metadata") or {}
        stats["prompt_tokens"] += int(usage.get("promptTokenCount") or usage.get("prompt_token_count") or 0)
        stats["output_tokens"] += int(usage.get("candidatesTokenCount") or usage.get("candidates_token_count") or 0)
        stats["thought_tokens"] += int(usage.get("thoughtsTokenCount") or usage.get("thoughts_token_count") or 0)
        if "error" in obj and not response:
            stats["failed_chunks"] += 1
            add_error(custom_id, "api_error", json.dumps(obj["error"], ensure_ascii=False))
            continue
        candidates = response.get("candidates") or []
        if not candidates:
            stats["failed_chunks"] += 1
            add_error(custom_id, "no_candidates", f"response keys={list(response.keys())}")
            continue
        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(part.get("text", "") for part in parts)
        parsed = parse_json_payload(text)
        if isinstance(parsed, dict):
            sources = chunk_map.get(custom_id)
            if isinstance(sources, dict):
                matched = 0
                missing_ids: list[str] = []
                for item_id, source in sources.items():
                    translation = parsed.get(item_id)
                    if isinstance(translation, str):
                        source_translations[source] = translation
                        matched += 1
                    else:
                        missing_ids.append(item_id)
                if missing_ids:
                    add_error(
                        custom_id,
                        "missing_ids",
                        f"model omitted {len(missing_ids)}/{len(sources)} IDs",
                        missing_count=len(missing_ids),
                        sample_missing=missing_ids[:10],
                    )
                if matched:
                    stats["ok_chunks"] += 1
                else:
                    stats["parse_failed_chunks"] += 1
                    add_error(custom_id, "no_matching_ids", "no ID in model response matched chunk map")
            else:
                for k, v in parsed.items():
                    if isinstance(v, str):
                        key_translations[str(k)] = v
                stats["ok_chunks"] += 1
        elif isinstance(parsed, list):
            sources = chunk_map.get(custom_id)
            if isinstance(sources, dict):
                # Structured-output format: [{"id": "0", "text": "..."}, ...]
                matched = 0
                missing_ids = []
                for record in parsed:
                    if not isinstance(record, dict):
                        continue
                    item_id = str(record.get("id", ""))
                    translation = record.get("text")
                    source = sources.get(item_id)
                    if isinstance(translation, str) and source is not None:
                        source_translations[source] = translation
                        matched += 1
                for item_id in sources:
                    if not any(isinstance(r, dict) and str(r.get("id", "")) == item_id for r in parsed):
                        missing_ids.append(item_id)
                if missing_ids:
                    add_error(
                        custom_id,
                        "missing_ids",
                        f"model omitted {len(missing_ids)}/{len(sources)} IDs",
                        missing_count=len(missing_ids),
                        sample_missing=missing_ids[:10],
                    )
                if matched:
                    stats["ok_chunks"] += 1
                else:
                    stats["parse_failed_chunks"] += 1
                    add_error(custom_id, "no_matching_ids", "no ID in model response matched chunk map")
            elif not isinstance(sources, list) or len(sources) != len(parsed):
                stats["parse_failed_chunks"] += 1
                add_error(
                    custom_id,
                    "array_length_mismatch",
                    f"expected {len(sources) if isinstance(sources, list) else 'n/a'} entries, got {len(parsed)}",
                )
                continue
            else:
                for source, translation in zip(sources, parsed):
                    if isinstance(translation, str):
                        source_translations[source] = translation
                stats["ok_chunks"] += 1
        else:
            stats["parse_failed_chunks"] += 1
            detail = "not JSON object/array"
            try:
                json.loads(text)
            except json.JSONDecodeError as exc:
                detail = f"{exc.msg} at pos {exc.pos} (line {exc.lineno} col {exc.colno})"
            add_error(custom_id, "json_parse_error", detail, sample=text[:200])
    return source_translations, key_translations, stats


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


def apply_results(
    results_path: Path,
    source_root: Path,
    db_path: Path,
    output_root: Path,
    chunk_map_path: Path = CHUNK_MAP_PATH,
    job_id: str | None = None,
    model: str | None = None,
    reference: ReferenceIndex | None = None,
) -> dict[str, Any]:
    """Merge results into existing SQLite cache and write output YAML.

    `reference` enables official-translation rules for structural keys; when
    omitted, the cached default official index is used if available.
    """
    if reference is None:
        reference = default_reference()
    source_translations, key_translations, chunk_stats = load_results(results_path, chunk_map_path)
    conn = init_db(db_path)
    cursor = conn.cursor()

    existing: dict[tuple[str, str], tuple[str, str, str, int]] = {}
    for file_path, key, source_hash, translated_text, status, retry_count in cursor.execute(
        "SELECT file_path, key, source_hash, translated_text, status, retry_count FROM translations"
    ):
        existing[(file_path, key)] = (source_hash, translated_text, status, int(retry_count or 0))

    yml_files = list(source_root.glob("**/*.yml"))
    output_root.mkdir(parents=True, exist_ok=True)

    success_count = 0
    fallback_count = 0
    missing_count = 0
    total_entries = 0
    active: set[tuple[str, str]] = set()

    for path in yml_files:
        rel_path = path.relative_to(source_root).as_posix()
        try:
            content = path.read_text(encoding="utf-8-sig")
        except Exception:
            continue

        entries = []
        for match in ENTRY_PATTERN.finditer(content):
            entries.append((
                match.group("key"),
                (match.group("version") or "").strip(),
                match.group("value"),
            ))
        if not entries:
            continue

        out_rel_path = rel_path.replace("l_english.yml", "l_simp_chinese.yml")
        out_path = output_root / out_rel_path
        out_path.parent.mkdir(parents=True, exist_ok=True)

        yml_lines = ["l_simp_chinese:"]
        for key, version, source_text in entries:
            total_entries += 1
            active.add((rel_path, key))
            s_hash = compute_hash(source_text)
            candidate = source_translations.get(source_text)
            if candidate is None:
                candidate = key_translations.get(key)

            forced = forced_translation(key, source_text, reference)
            if forced is not None:
                # Deterministic rule wins over model output (e.g. `_article` fragments).
                status, final_text = "success", forced
            elif candidate is not None:
                valid, _ = validate_translation(source_text, candidate)
                if valid:
                    status, final_text = "success", candidate
                else:
                    status, final_text = "fallback", source_text
            else:
                prev = existing.get((rel_path, key))
                if prev and prev[0] == s_hash and prev[2] == "success":
                    status, final_text = "success", prev[1]
                elif prev and prev[0] == s_hash and prev[2] in ("fallback", "missing"):
                    status, final_text = prev[2], prev[1]
                elif prev and prev[0] == s_hash and prev[2] == "pending":
                    status, final_text = "missing", source_text
                else:
                    status, final_text = "missing", source_text

            prev = existing.get((rel_path, key))
            retry_count = prev[3] if prev else 0
            if status == "success":
                success_count += 1
            elif status == "fallback":
                fallback_count += 1
            else:
                missing_count += 1

            cursor.execute(
                """
                INSERT OR REPLACE INTO translations
                (file_path, key, version, source_text, source_hash, translated_text, status, retry_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (rel_path, key, version, source_text, s_hash, final_text, status, retry_count),
            )
            key_head = f"{key}:{version}" if version else f"{key}:"
            yml_lines.append(f' {key_head} "{quote_ck3(final_text)}"')

        out_path.write_text("\n".join(yml_lines) + "\n", encoding="utf-8-sig")

    # Remove rows for keys no longer in source files.
    stale = set(existing) - active
    if stale:
        cursor.executemany("DELETE FROM translations WHERE file_path = ? AND key = ?", list(stale))

    descriptor_path = write_descriptor(output_root, source_root)

    conn.commit()
    conn.close()

    summary = {
        "total_entries": total_entries,
        "unique_source_translations": len(source_translations),
        "unique_key_translations": len(key_translations),
        "success_count": success_count,
        "fallback_count": fallback_count,
        "missing_count": missing_count,
        "descriptor": str(descriptor_path),
        **chunk_stats,
    }
    if job_id:
        job = job_store.get_job(db_path, job_id)
        job_model = model or (job["model"] if job else None) or "gemini-3.1-flash-lite"
        job_model = str(job_model).split("/")[-1]
        actual = job_store.actual_cost(
            int(chunk_stats["prompt_tokens"]),
            int(chunk_stats["output_tokens"]),
            job_model,
        )
        summary["actual_cost_usd"] = actual
        if job is not None:
            job_store.update_job(
                db_path,
                job_id,
                status="SUCCEEDED",
                prompt_tokens=int(chunk_stats["prompt_tokens"]),
                output_tokens=int(chunk_stats["output_tokens"]),
                thought_tokens=int(chunk_stats["thought_tokens"]),
                actual_cost_usd=actual,
                ok_chunks=int(chunk_stats["ok_chunks"]),
                failed_chunks=int(chunk_stats["failed_chunks"]),
                parse_failed_chunks=int(chunk_stats["parse_failed_chunks"]),
                result_path=str(results_path),
            )
    error_details = summary.get("error_details") or []
    if error_details:
        Path("apply_errors.log").write_text(
            "\n".join(json.dumps(err, ensure_ascii=False) for err in error_details) + "\n",
            encoding="utf-8",
        )
    return summary
