"""Shared CK3 text parsing, validation helpers, and result-file decoding."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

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


def load_results(results_path: Path, chunk_map_path: Path) -> tuple[dict[str, str], dict[str, str], dict[str, Any]]:
    chunk_map = json.loads(chunk_map_path.read_text(encoding="utf-8")) if chunk_map_path.exists() else {}
    source_translations: dict[str, str] = {}
    key_translations: dict[str, str] = {}
    stats: dict[str, Any] = {
        "ok_chunks": 0, "failed_chunks": 0, "parse_failed_chunks": 0,
        "prompt_tokens": 0, "output_tokens": 0, "error_details": [],
    }
    for line in results_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        response = obj.get("response") or {}
        usage = response.get("usageMetadata") or {}
        stats["prompt_tokens"] += int(usage.get("promptTokenCount") or 0)
        stats["output_tokens"] += int(usage.get("candidatesTokenCount") or 0)
        custom_id = str(obj.get("custom_id", ""))
        candidates = response.get("candidates") or []
        if not candidates:
            stats["failed_chunks"] += 1
            stats["error_details"].append({"custom_id": custom_id, "reason": "no_candidates"})
            continue
        text = "".join(part.get("text", "") for part in candidates[0].get("content", {}).get("parts", []))
        parsed = parse_json_payload(text)
        sources = chunk_map.get(custom_id)
        if isinstance(parsed, list) and isinstance(sources, dict):
            for record in parsed:
                if isinstance(record, dict):
                    source = sources.get(str(record.get("id", "")))
                    if source is not None and isinstance(record.get("text"), str):
                        source_translations[source] = record["text"]
            stats["ok_chunks"] += 1
        elif isinstance(parsed, dict) and isinstance(sources, dict):
            for item_id, source in sources.items():
                if isinstance(parsed.get(item_id), str):
                    source_translations[source] = parsed[item_id]
            stats["ok_chunks"] += 1
        elif isinstance(parsed, dict):
            key_translations.update({str(k): str(v) for k, v in parsed.items() if isinstance(v, str)})
            stats["ok_chunks"] += 1
        else:
            stats["parse_failed_chunks"] += 1
            stats["error_details"].append({"custom_id": custom_id, "reason": "json_parse_error"})
    return source_translations, key_translations, stats
