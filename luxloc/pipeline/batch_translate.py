"""Run-centric resumable Gemini Batch translation pipeline.

A run snapshots source entries, unique source tasks, chunk attempts and results
in SQLite before calling the API. Re-running `translate` resumes the single
active run; `--new` abandons it and starts from a fresh snapshot.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from luxloc.core import db as db_module
from luxloc.core import job_store
from luxloc.core.apply_results import ENTRY_PATTERN, parse_json_payload, quote_ck3
from luxloc.core.ck3_validator import validate_translation
from luxloc.config import SOURCE_ROOT

DEFAULT_SOURCE_ROOT = SOURCE_ROOT
DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_CANONICAL_OUTPUT = Path("output/localization/simp_chinese")
DEFAULT_RUNS_ROOT = Path("output/runs")
DEFAULT_MODEL = "gemini-2.5-flash-lite"
MAX_SOURCE_CHARS_BUDGET = 40000
RETRY_SOURCE_CHARS_BUDGET = 15000
MAX_OUTPUT_TOKENS = 65536
DEFAULT_MAX_COST_USD = 2.0
DEFAULT_MAX_ATTEMPTS = 3
ACTIVE_RUN_STATUSES = ("preparing", "submitted", "watching")

TOKEN_PATTERN = re.compile(
    r'\$[A-Za-z0-9_]+\$|\[[^\]]+\]|#[A-Za-z0-9_]+|#!|@[A-Za-z0-9_]+!?'
)
SYSTEM_INSTRUCTION = (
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


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def compute_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def has_translatable_text(text: str) -> bool:
    return bool(re.search(r"[A-Za-z]", TOKEN_PATTERN.sub("", text or "")))


def pack_unique_sources(sources: list[str], max_chars: int | None = None) -> list[list[str]]:
    budget = MAX_SOURCE_CHARS_BUDGET if max_chars is None else max_chars
    chunks: list[list[str]] = []
    current: list[str] = []
    current_chars = 0
    for source in sources:
        item_chars = len(source) + 3
        if current and current_chars + item_chars > budget:
            chunks.append(current)
            current = []
            current_chars = 0
        current.append(source)
        current_chars += item_chars
    if current:
        chunks.append(current)
    return chunks


def scan_entries(source_root: Path) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for path in sorted(source_root.glob("**/*.yml")):
        rel_path = path.relative_to(source_root).as_posix()
        try:
            content = path.read_text(encoding="utf-8-sig")
        except Exception:
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
        for match in ENTRY_PATTERN.finditer(content):
            value = match.group("value")
            entries.append({
                "file_path": rel_path,
                "key": match.group("key"),
                "version": (match.group("version") or "").strip(),
                "source_text": value,
                "source_hash": compute_hash(value),
            })
    return entries


def source_snapshot_hash(entries: list[dict[str, str]]) -> str:
    digest = hashlib.sha256()
    for entry in sorted(entries, key=lambda e: (e["file_path"], e["key"])):
        digest.update(json.dumps(
            [entry["file_path"], entry["key"], entry["source_hash"]], ensure_ascii=False,
        ).encode("utf-8"))
    return digest.hexdigest()


def load_existing_translations(db_path: Path) -> dict[tuple[str, str], dict[str, str]]:
    if not db_path.is_file():
        return {}
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT file_path,key,source_hash,translated_text,status FROM translations"
            ).fetchall()
        finally:
            conn.close()
        return {(r["file_path"], r["key"]): dict(r) for r in rows}
    except sqlite3.Error:
        return {}


def plan_run(
    entries: list[dict[str, str]],
    existing: dict[tuple[str, str], dict[str, str]],
    *,
    mode: str,
    model: str,
    source_char_budget: int,
    max_chunks: int | None,
    max_cost_usd: float,
) -> dict[str, Any]:
    items: list[dict[str, str]] = []
    skipped_items: list[dict[str, str]] = []
    for entry in entries:
        ident = (entry["file_path"], entry["key"])
        old = existing.get(ident)
        same_source = old is not None and old["source_hash"] == entry["source_hash"]
        if mode != "all" and same_source and old["status"] == "success":
            continue
        if not has_translatable_text(entry["source_text"]):
            skipped_items.append(entry)
            continue
        items.append({**entry, "old_text": old["translated_text"] if same_source else "",
                      "old_status": old["status"] if same_source else ""})
    unique_sources: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item["source_text"] not in seen:
            seen.add(item["source_text"])
            unique_sources.append(item["source_text"])
    chunks = pack_unique_sources(unique_sources, source_char_budget)
    if max_chunks is not None:
        if max_chunks < 1:
            raise ValueError("--max-chunks must be >= 1.")
        chunks = chunks[:max_chunks]
        selected = {s for chunk in chunks for s in chunk}
        items = [i for i in items if i["source_text"] in selected]
        unique_sources = [s for s in unique_sources if s in selected]
    payload_chars = [
        len(json.dumps({str(i): s for i, s in enumerate(chunk)}, ensure_ascii=False))
        for chunk in chunks
    ]
    total_source_chars = sum(len(s) for s in unique_sources)
    estimate = job_store.estimate_cost(
        payload_chars, total_source_chars, model, system_prompt_chars=len(SYSTEM_INSTRUCTION),
    )
    return {
        "items": items,
        "skipped_items": skipped_items,
        "unique_sources": unique_sources,
        "chunks": chunks,
        "estimate": estimate,
        "over_budget": max_cost_usd > 0 and float(estimate["cost_usd"]) > max_cost_usd,
    }


def get_active_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    placeholders = ",".join("?" for _ in ACTIVE_RUN_STATUSES)
    return conn.execute(
        f"SELECT * FROM translation_runs WHERE status IN ({placeholders}) ORDER BY id DESC LIMIT 1",
        ACTIVE_RUN_STATUSES,
    ).fetchone()


def abandon_active_runs(conn: sqlite3.Connection) -> None:
    placeholders = ",".join("?" for _ in ACTIVE_RUN_STATUSES)
    conn.execute(
        f"UPDATE translation_runs SET status='abandoned', updated_at=? WHERE status IN ({placeholders})",
        [now_iso(), *ACTIVE_RUN_STATUSES],
    )


def create_run(
    conn: sqlite3.Connection,
    entries: list[dict[str, str]],
    plan: dict[str, Any],
    *,
    mode: str,
    model: str,
    source_root: Path,
    runs_root: Path,
    source_char_budget: int,
    canonical_output_root: Path = DEFAULT_CANONICAL_OUTPUT,
    no_batches: bool = False,
) -> int:
    now = now_iso()
    snapshot_hash = source_snapshot_hash(entries)
    # Reserve the run row first so output path has a stable run id.
    cursor = conn.execute(
        """INSERT INTO translation_runs
           (mode,status,model,source_root,output_root,canonical_output_root,params_json,
            source_snapshot_hash,created_at,updated_at)
           VALUES (?, 'preparing', ?, ?, '', ?, ?, ?, ?, ?)""",
        (mode, model, str(source_root), str(canonical_output_root), json.dumps({
            "source_char_budget": source_char_budget,
            "no_batches": no_batches,
        }), snapshot_hash, now, now),
    )
    run_id = int(cursor.lastrowid)
    output_root = runs_root / f"run_{run_id:06d}" / "localization" / "simp_chinese"
    conn.execute("UPDATE translation_runs SET output_root=? WHERE id=?", (str(output_root), run_id))

    for entry in entries:
        conn.execute(
            """INSERT OR REPLACE INTO entries (file_path,key,version,source_text,source_hash)
               VALUES (?,?,?,?,?)""",
            (entry["file_path"], entry["key"], entry["version"], entry["source_text"], entry["source_hash"]),
        )

    def insert_item(entry: dict[str, str], *, old_text: str = "", old_status: str = "",
                    status: str = "pending", translation: str | None = None) -> None:
        conn.execute(
            """INSERT INTO run_items
               (run_id,file_path,key,version,source_text,source_hash,old_text,old_status,status,translation)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (run_id, entry["file_path"], entry["key"], entry["version"], entry["source_text"],
             entry["source_hash"], old_text or None, old_status or None, status, translation),
        )

    for item in plan["items"]:
        insert_item(item, old_text=item["old_text"], old_status=item["old_status"])
    for entry in plan["skipped_items"]:
        insert_item(entry, status="skipped", translation=entry["source_text"])

    for source in plan["unique_sources"]:
        conn.execute(
            """INSERT INTO run_sources (run_id,source_text,chunk_index,item_id,status)
               VALUES (?,?,-1,-1,'pending')""",
            (run_id, source),
        )
    conn.commit()
    return run_id


def _normalize_state(state: object) -> str:
    text = str(state).upper()
    for name in ("PENDING", "RUNNING", "CANCELLING", "CANCELLED", "SUCCEEDED", "FAILED", "EXPIRED"):
        if name in text:
            return name
    return text.split(".")[-1] if "." in text else text


def _estimate_submission_cost(model: str, chunks: list[list[str]]) -> dict[str, Any]:
    payload_chars = [
        len(json.dumps({str(i): s for i, s in enumerate(chunk)}, ensure_ascii=False))
        for chunk in chunks
    ]
    total_chars = sum(len(s) for chunk in chunks for s in chunk)
    return job_store.estimate_cost(
        payload_chars, total_chars, model, system_prompt_chars=len(SYSTEM_INSTRUCTION),
    )


def submit_pending_sources(
    conn: sqlite3.Connection,
    client: Any,
    run: sqlite3.Row,
    *,
    max_cost_usd: float,
    max_attempts: int,
) -> tuple[str | None, str]:
    run_id = int(run["id"])
    model = run["model"]
    params = json.loads(run["params_json"])
    base_budget = int(params.get("source_char_budget") or MAX_SOURCE_CHARS_BUDGET)
    pending = conn.execute(
        "SELECT source_text, attempts FROM run_sources WHERE run_id=? AND status='pending' ORDER BY rowid",
        (run_id,),
    ).fetchall()
    # Exhausted sources are recorded as invalid and never sent again.
    exhausted = [(row["source_text"],) for row in pending if int(row["attempts"] or 0) >= max_attempts]
    if exhausted:
        conn.executemany(
            "UPDATE run_sources SET status='invalid', error=? WHERE run_id=? AND source_text=?",
            [("max attempts exhausted", *item) for item in exhausted],
        )
        conn.commit()
        pending = conn.execute(
            "SELECT source_text, attempts FROM run_sources WHERE run_id=? AND status='pending' ORDER BY rowid",
            (run_id,),
        ).fetchall()
    if not pending:
        return None, ""
    retrying = any(int(row["attempts"] or 0) > 0 for row in pending)
    budget = min(base_budget, RETRY_SOURCE_CHARS_BUDGET) if retrying else base_budget
    sources = [row["source_text"] for row in pending]
    chunks = pack_unique_sources(sources, budget)
    estimate = _estimate_submission_cost(model, chunks)
    if max_cost_usd > 0 and float(estimate["cost_usd"]) > max_cost_usd:
        raise RuntimeError(
            f"estimated cost ${estimate['cost_usd']:.4f} exceeds --max-cost-usd ${max_cost_usd:.2f}"
        )
    max_chunk_row = conn.execute(
        "SELECT COALESCE(MAX(chunk_index), -1) AS max_index FROM run_chunks WHERE run_id=?", (run_id,),
    ).fetchone()
    next_index = int(max_chunk_row["max_index"]) + 1
    request_dir = Path("batch_runs") / f"run_{run_id:06d}"
    request_dir.mkdir(parents=True, exist_ok=True)
    requests_path = request_dir / f"attempt_{next_index}_{uuid.uuid4().hex[:8]}.requests.jsonl"

    lines: list[str] = []
    chunk_indices: list[int] = []
    assignments: list[tuple[int, int, str]] = []
    for offset, chunk in enumerate(chunks):
        chunk_index = next_index + offset
        custom_id = f"chunk_{chunk_index}"
        chunk_indices.append(chunk_index)
        id_map = {str(i): source for i, source in enumerate(chunk)}
        for item_id, source in enumerate(chunk):
            assignments.append((chunk_index, item_id, source))
        request_obj = {
            "custom_id": custom_id,
            "request": {
                "contents": [{"role": "user", "parts": [{"text": json.dumps(id_map, ensure_ascii=False)}]}],
                "system_instruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
                "generation_config": {
                    "response_mime_type": "application/json",
                    "response_schema": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"id": {"type": "string"}, "text": {"type": "string"}},
                            "required": ["id", "text"],
                        },
                    },
                    "max_output_tokens": MAX_OUTPUT_TOKENS,
                    "thinking_config": {"thinking_budget": 0},
                },
            },
        }
        lines.append(json.dumps(request_obj, ensure_ascii=False))
    requests_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    uploaded = client.files.upload(
        file=requests_path,
        config=dict(mime_type="application/jsonl", display_name=f"lux_renata_run_{run_id}.jsonl"),
    )
    job = client.batches.create(model=model, src=uploaded.name)
    state = _normalize_state(getattr(job, "state", "PENDING"))
    now = now_iso()
    conn.execute(
        """INSERT INTO batch_jobs
           (job_id,run_id,model,status,chunk_indexes_json,uploaded_file,requests_path,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (job.name, run_id, model, state, json.dumps(chunk_indices), uploaded.name,
         str(requests_path), now, now),
    )
    for chunk_index in chunk_indices:
        conn.execute(
            """INSERT INTO run_chunks
               (run_id,chunk_index,custom_id,batch_job_id,attempts,status,updated_at)
               VALUES (?,?,?, ?,1,'submitted',?)""",
            (run_id, chunk_index, f"chunk_{chunk_index}", job.name, now),
        )
    for chunk_index, item_id, source in assignments:
        conn.execute(
            """UPDATE run_sources
               SET chunk_index=?, item_id=?, attempts=attempts+1, status='pending', error=NULL
               WHERE run_id=? AND source_text=?""",
            (chunk_index, item_id, run_id, source),
        )
    conn.execute(
        "UPDATE translation_runs SET status='submitted', updated_at=? WHERE id=?", (now, run_id),
    )
    conn.commit()
    print(
        f"Submitted Batch job {job.name}: {len(chunks)} chunk(s), {len(sources)} source(s), "
        f"estimated ${float(estimate['cost_usd']):.4f}"
    )
    return job.name, job.name


def process_direct_pending(
    conn: sqlite3.Connection,
    client: Any,
    run: sqlite3.Row,
    *,
    max_attempts: int,
) -> dict[str, int]:
    """Call Gemini synchronously (no Batch API) for all pending sources in this run."""
    run_id = int(run["id"])
    model = run["model"]
    params = json.loads(run["params_json"])
    base_budget = int(params.get("source_char_budget") or MAX_SOURCE_CHARS_BUDGET)
    pending = conn.execute(
        "SELECT source_text, attempts FROM run_sources WHERE run_id=? AND status='pending' ORDER BY rowid",
        (run_id,),
    ).fetchall()
    exhausted = [(row["source_text"],) for row in pending if int(row["attempts"] or 0) >= max_attempts]
    if exhausted:
        conn.executemany(
            "UPDATE run_sources SET status='invalid', error='max attempts exhausted' "
            "WHERE run_id=? AND source_text=?",
            [(run_id, row[0]) for row in exhausted],
        )
        conn.commit()
        pending = conn.execute(
            "SELECT source_text, attempts FROM run_sources WHERE run_id=? AND status='pending' ORDER BY rowid",
            (run_id,),
        ).fetchall()
    if not pending:
        return {"chunks": 0, "done": 0, "invalid": 0}
    retrying = any(int(row["attempts"] or 0) > 0 for row in pending)
    budget = min(base_budget, RETRY_SOURCE_CHARS_BUDGET) if retrying else base_budget
    sources = [row["source_text"] for row in pending]
    chunks = pack_unique_sources(sources, budget)
    max_chunk_row = conn.execute(
        "SELECT COALESCE(MAX(chunk_index), -1) AS max_index FROM run_chunks WHERE run_id=?", (run_id,),
    ).fetchone()
    next_index = int(max_chunk_row["max_index"]) + 1
    done = invalid = 0
    schema = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "text": {"type": "string"}},
            "required": ["id", "text"],
        },
    }
    for offset, chunk in enumerate(chunks):
        chunk_index = next_index + offset
        custom_id = f"direct_{chunk_index}"
        now = now_iso()
        conn.execute(
            """INSERT INTO run_chunks
               (run_id,chunk_index,custom_id,attempts,status,updated_at)
               VALUES (?,?,?,1,'submitted',?)""",
            (run_id, chunk_index, custom_id, now),
        )
        for item_id, source in enumerate(chunk):
            conn.execute(
                "UPDATE run_sources SET chunk_index=?, item_id=?, attempts=attempts+1, "
                "status='pending', error=NULL WHERE run_id=? AND source_text=?",
                (chunk_index, item_id, run_id, source),
            )
        conn.execute(
            "UPDATE translation_runs SET status='watching', updated_at=? WHERE id=?", (now, run_id),
        )
        conn.commit()
        id_map = {str(i): source for i, source in enumerate(chunk)}
        payload_text = json.dumps(id_map, ensure_ascii=False)
        try:
            response = client.models.generate_content(
                model=model,
                contents=payload_text,
                config={
                    "system_instruction": SYSTEM_INSTRUCTION,
                    "response_mime_type": "application/json",
                    "response_schema": schema,
                    "max_output_tokens": MAX_OUTPUT_TOKENS,
                    "thinking_config": {"thinking_budget": 0},
                },
            )
        except Exception as exc:
            conn.execute(
                "UPDATE run_chunks SET status='failed', error=?, updated_at=? "
                "WHERE run_id=? AND chunk_index=?",
                (str(exc)[:1000], now_iso(), run_id, chunk_index),
            )
            conn.commit()
            print(f"[run {run_id:06d}] direct chunk {chunk_index} failed: {exc}", file=sys.stderr)
            continue
        usage = getattr(response, "usage_metadata", None)
        prompt_tokens = int(getattr(usage, "prompt_token_count", 0) or 0) if usage else 0
        output_tokens = int(getattr(usage, "candidates_token_count", 0) or 0) if usage else 0
        parsed = parse_json_payload(response.text or "")
        answers: dict[str, str] = {}
        if isinstance(parsed, list):
            answers = {
                str(rec.get("id", "")): rec.get("text")
                for rec in parsed if isinstance(rec, dict) and isinstance(rec.get("text"), str)
            }
        elif isinstance(parsed, dict):
            answers = {str(k): v for k, v in parsed.items() if isinstance(v, str)}
        pending_in_chunk = 0
        for item_id, source in enumerate(chunk):
            text = answers.get(str(item_id))
            if text is None:
                pending_in_chunk += 1
                continue
            valid, reason = validate_translation(source, text)
            if valid:
                conn.execute(
                    "UPDATE run_sources SET status='done', translation=?, error=NULL "
                    "WHERE run_id=? AND source_text=?",
                    (text, run_id, source),
                )
                done += 1
            else:
                conn.execute(
                    "UPDATE run_sources SET status='invalid', translation=NULL, error=? "
                    "WHERE run_id=? AND source_text=?",
                    (reason or "validation failed", run_id, source),
                )
                invalid += 1
        conn.execute(
            "UPDATE run_chunks SET status=?, prompt_tokens=?, output_tokens=?, updated_at=? "
            "WHERE run_id=? AND chunk_index=?",
            ("succeeded" if pending_in_chunk == 0 else "failed", prompt_tokens, output_tokens,
             now_iso(), run_id, chunk_index),
        )
        conn.commit()
        print(
            f"[run {run_id:06d}] direct chunk {chunk_index}: {len(chunk) - pending_in_chunk}/{len(chunk)} "
            f"answered, tokens in={prompt_tokens} out={output_tokens}"
        )
    return {"chunks": len(chunks), "done": done, "invalid": invalid}


def _download_job_results(client: Any, job: Any, job_id: str) -> Path:
    dest = getattr(job, "dest", None)
    output_file_name = getattr(dest, "file_name", None) if dest else None
    if not output_file_name:
        output_info = getattr(job, "output", None)
        output_file_name = getattr(output_info, "file", None) or getattr(output_info, "guri", None)
    if not output_file_name:
        raise RuntimeError("Output file name missing in job.dest.")
    content = client.files.download(file=output_file_name)
    results_dir = Path("batch_runs") / "_results"
    results_dir.mkdir(parents=True, exist_ok=True)
    path = results_dir / f"{job_id.replace('/', '_')}.results.jsonl"
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(str(content), encoding="utf-8")
    return path


def _parse_results_file(conn: sqlite3.Connection, run_id: int, job_id: str, results_path: Path) -> dict[str, int]:
    chunks = conn.execute(
        "SELECT * FROM run_chunks WHERE run_id=? AND batch_job_id=?", (run_id, job_id),
    ).fetchall()
    lines = results_path.read_text(encoding="utf-8").splitlines()
    parsed_by_id: dict[str, Any] = {}
    prompt_tokens = output_tokens = 0
    for line in lines:
        if not line.strip():
            continue
        obj = json.loads(line)
        custom_id = str(obj.get("custom_id", ""))
        response = obj.get("response") or {}
        usage = response.get("usageMetadata") or {}
        prompt_tokens += int(usage.get("promptTokenCount") or 0)
        output_tokens += int(usage.get("candidatesTokenCount") or 0)
        candidates = response.get("candidates") or []
        text = "".join(
            part.get("text", "")
            for part in (candidates[0].get("content", {}).get("parts", []) if candidates else [])
        )
        parsed_by_id[custom_id] = parse_json_payload(text) if text else None
    done = invalid = failed_chunks = 0
    total_prompt_tokens = prompt_tokens
    total_output_tokens = output_tokens
    for chunk in chunks:
        chunk_index = int(chunk["chunk_index"])
        parsed = parsed_by_id.get(chunk["custom_id"])
        answers: dict[str, str] = {}
        if isinstance(parsed, list):
            answers = {
                str(item.get("id", "")): item.get("text")
                for item in parsed if isinstance(item, dict) and isinstance(item.get("text"), str)
            }
        elif isinstance(parsed, dict):
            answers = {str(k): v for k, v in parsed.items() if isinstance(v, str)}
        sources = conn.execute(
            "SELECT source_text, item_id FROM run_sources WHERE run_id=? AND chunk_index=?",
            (run_id, chunk_index),
        ).fetchall()
        pending_in_chunk = 0
        for row in sources:
            source = row["source_text"]
            text = answers.get(str(row["item_id"]))
            if text is None:
                pending_in_chunk += 1
                continue
            valid, reason = validate_translation(source, text)
            if valid:
                conn.execute(
                    "UPDATE run_sources SET status='done', translation=?, error=NULL "
                    "WHERE run_id=? AND source_text=?",
                    (text, run_id, source),
                )
                done += 1
            else:
                conn.execute(
                    "UPDATE run_sources SET status='invalid', translation=NULL, error=? "
                    "WHERE run_id=? AND source_text=?",
                    (reason or "validation failed", run_id, source),
                )
                invalid += 1
        chunk_status = "succeeded" if pending_in_chunk == 0 else "failed"
        if pending_in_chunk:
            failed_chunks += 1
        conn.execute(
            "UPDATE run_chunks SET status=?, prompt_tokens=?, output_tokens=?, updated_at=? "
            "WHERE run_id=? AND chunk_index=?",
            (chunk_status, prompt_tokens // max(len(chunks), 1), output_tokens // max(len(chunks), 1),
             now_iso(), run_id, chunk_index),
        )
    return {
        "done": done, "invalid": invalid, "failed_chunks": failed_chunks,
        "prompt_tokens": total_prompt_tokens, "output_tokens": total_output_tokens,
    }


def _handle_terminal_job_failure(conn: sqlite3.Connection, run_id: int, job_id: str, error: str) -> None:
    conn.execute(
        "UPDATE run_chunks SET status='failed', error=?, updated_at=? WHERE run_id=? AND batch_job_id=?",
        (error[:1000], now_iso(), run_id, job_id),
    )


def apply_run(conn: sqlite3.Connection, run: sqlite3.Row, *, db_path: Path) -> dict[str, int]:
    from luxloc.core.export_yaml import export_yaml
    from luxloc.core.translation_rules import default_reference, forced_translation

    run_id = int(run["id"])
    source_root = Path(run["source_root"])
    output_root = Path(run["output_root"])
    canonical_output_root = Path(run["canonical_output_root"])
    reference = default_reference()
    sources = {
        row["source_text"]: (row["status"], row["translation"], row["error"])
        for row in conn.execute(
            "SELECT source_text,status,translation,error FROM run_sources WHERE run_id=?", (run_id,),
        )
    }
    latest_job = conn.execute(
        "SELECT job_id FROM batch_jobs WHERE run_id=? ORDER BY created_at DESC, job_id DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    job_id = str(latest_job["job_id"]) if latest_job else ""
    model = run["model"]
    timestamp = now_iso()
    counts = {"applied": 0, "fallback": 0, "preserved": 0, "overwritten_logged": 0, "skipped": 0}
    items = conn.execute("SELECT * FROM run_items WHERE run_id=? ORDER BY file_path,key", (run_id,)).fetchall()
    for item in items:
        file_path, key = item["file_path"], item["key"]
        source_text = item["source_text"]
        source_hash = item["source_hash"]
        old_text = item["old_text"]
        old_status = item["old_status"]
        if item["status"] == "skipped" and item["translation"] is not None:
            final_text, final_status, origin = item["translation"], "success", "rule"
            counts["skipped"] += 1
        else:
            source_status, candidate, source_error = sources.get(source_text, ("pending", None, None))
            forced = forced_translation(key, source_text, reference)
            if forced is not None:
                final_text, final_status, origin = forced, "success", "rule"
            elif source_status == "done" and candidate is not None and validate_translation(source_text, candidate)[0]:
                final_text, final_status, origin = candidate, "success", "batch"
            elif old_text and old_status == "success":
                final_text, final_status, origin = old_text, "success", origin_from_old(old_text, old_status)
                counts["preserved"] += 1
            else:
                final_text, final_status, origin = source_text, "fallback", "batch"
                counts["fallback"] += 1
        if old_text and old_status == "success" and old_text != final_text and final_status == "success":
            conn.execute(
                """INSERT OR REPLACE INTO translation_overwrite_log
                   (file_path,key,source_hash,run_id,job_id,model,old_text,old_status,new_text,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (file_path, key, source_hash, run_id, job_id, model, old_text, old_status, final_text, timestamp),
            )
            counts["overwritten_logged"] += 1
        conn.execute(
            """INSERT INTO translations
               (file_path,key,version,source_text,source_hash,translated_text,status,origin,run_id,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(file_path,key) DO UPDATE SET
                   version=excluded.version, source_text=excluded.source_text, source_hash=excluded.source_hash,
                   translated_text=excluded.translated_text, status=excluded.status, origin=excluded.origin,
                   run_id=excluded.run_id, updated_at=excluded.updated_at""",
            (file_path, key, item["version"], source_text, source_hash, final_text, final_status,
             origin, run_id, timestamp),
        )
        conn.execute(
            "UPDATE run_items SET status=?, translation=?, error=? WHERE run_id=? AND file_path=? AND key=?",
            ("applied" if final_status == "success" else "invalid", final_text,
             None if final_status == "success" else source_error, run_id, file_path, key),
        )
        counts["applied"] += 1
    conn.commit()
    summary = export_yaml(db_path, source_root, canonical_output_root)
    mirror_output_tree(canonical_output_root, output_root, source_root)
    conn.execute(
        "UPDATE translation_runs SET status='applied', applied_at=?, updated_at=? WHERE id=?",
        (timestamp, timestamp, run_id),
    )
    conn.commit()
    return {**counts, "yaml_files": int(summary["files"]), "rows_exported": int(summary["total_entries"])}


def origin_from_old(old_text: str, old_status: str) -> str:
    return "batch" if old_status == "success" else "batch"


def mirror_output_tree(source_output: Path, snapshot_output: Path, source_root: Path) -> int:
    """Copy generated YAML into the per-run snapshot directory for comparison."""
    from luxloc.core.pack_mod import write_descriptor
    snapshot_output.mkdir(parents=True, exist_ok=True)
    copied = 0
    for source_file in source_output.glob("**/*.yml"):
        target = snapshot_output / source_file.relative_to(source_output)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_file, target)
        copied += 1
    write_descriptor(snapshot_output, source_root)
    return copied


def drive_run(
    conn: sqlite3.Connection,
    run_id: int,
    client: Any,
    *,
    interval: int,
    no_watch: bool,
    max_cost_usd: float,
    max_attempts: int,
    no_batches: bool = False,
    sleep: Any = time.sleep,
) -> int:
    while True:
        run = conn.execute("SELECT * FROM translation_runs WHERE id=?", (run_id,)).fetchone()
        if run is None:
            print(f"Error: run {run_id} not found.", file=sys.stderr)
            return 1
        if run["status"] == "applied":
            counts = conn.execute(
                "SELECT status, COUNT(*) AS n FROM run_items WHERE run_id=? GROUP BY status", (run_id,),
            ).fetchall()
            summary = {row["status"]: row["n"] for row in counts}
            print(f"Run {run_id:06d} already applied: {summary}; output: {run['output_root']}")
            return 0
        job = conn.execute(
            "SELECT * FROM batch_jobs WHERE run_id=? AND status <> 'PROCESSED' "
            "ORDER BY created_at DESC, job_id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        if job is not None:
            job_id = job["job_id"]
            try:
                remote = client.batches.get(name=job_id)
            except Exception as exc:
                print(f"[run {run_id:06d}] query failed for {job_id}: {exc}", file=sys.stderr)
                sleep(interval)
                continue
            state = _normalize_state(getattr(remote, "state", "UNKNOWN"))
            print(f"[run {run_id:06d}] {job_id}: {state}")
            conn.execute(
                "UPDATE batch_jobs SET status=?, updated_at=? WHERE job_id=?",
                (state, now_iso(), job_id),
            )
            if state in ("PENDING", "RUNNING", "CANCELLING"):
                conn.commit()
                sleep(interval)
                continue
            if state == "SUCCEEDED":
                try:
                    results_path = _download_job_results(client, remote, job_id)
                except Exception as exc:
                    print(f"[run {run_id:06d}] download failed: {exc}", file=sys.stderr)
                    conn.commit()
                    sleep(interval)
                    continue
                counts = _parse_results_file(conn, run_id, job_id, results_path)
                actual = job_store.actual_cost(
                    int(counts.get("prompt_tokens", 0)), int(counts.get("output_tokens", 0)), job["model"],
                )
                conn.execute(
                    "UPDATE batch_jobs SET status='PROCESSED', results_path=?, prompt_tokens=?, "
                    "output_tokens=?, actual_cost_usd=?, updated_at=? WHERE job_id=?",
                    (str(results_path), counts.get("prompt_tokens", 0), counts.get("output_tokens", 0),
                     actual, now_iso(), job_id),
                )
                conn.commit()
                print(f"[run {run_id:06d}] parsed job {job_id}: {counts}")
                continue
            error = str(getattr(remote, "error", "") or state)
            _handle_terminal_job_failure(conn, run_id, job_id, error)
            conn.execute(
                "UPDATE batch_jobs SET status='PROCESSED', error=?, updated_at=? WHERE job_id=?",
                (error[:1000], now_iso(), job_id),
            )
            conn.commit()
            continue
        pending = conn.execute(
            "SELECT source_text, attempts FROM run_sources WHERE run_id=? AND status='pending' ORDER BY rowid",
            (run_id,),
        ).fetchall()
        if not pending:
            run = conn.execute("SELECT * FROM translation_runs WHERE id=?", (run_id,)).fetchone()
            try:
                result = apply_run(conn, run, db_path=Path(conn.execute("PRAGMA database_list").fetchone()[2]))
            except Exception as exc:
                conn.execute(
                    "UPDATE translation_runs SET status='watching', updated_at=? WHERE id=?",
                    (now_iso(), run_id),
                )
                conn.commit()
                print(f"Error: apply run {run_id} failed (re-run to retry): {exc}", file=sys.stderr)
                return 1
            print(f"Run {run_id:06d} applied: {result}")
            print(f"Official output: {run['canonical_output_root']}")
            print(f"Run snapshot: {run['output_root']}")
            return 0
        if no_batches:
            process_direct_pending(conn, client, run, max_attempts=max_attempts)
            continue
        exhausted = [r for r in pending if int(r["attempts"] or 0) >= max_attempts]
        if exhausted:
            conn.executemany(
                "UPDATE run_sources SET status='invalid', error='max attempts exhausted' "
                "WHERE run_id=? AND source_text=?",
                [(run_id, row["source_text"]) for row in exhausted],
            )
            conn.commit()
            continue
        try:
            job_name, _ = submit_pending_sources(
                conn, client, run, max_cost_usd=max_cost_usd, max_attempts=max_attempts,
            )
        except Exception as exc:
            print(f"Error: submit failed for run {run_id}: {exc}", file=sys.stderr)
            return 3
        if job_name is None:
            continue
        if no_watch:
            print(f"Submitted job {job_name}; re-run the same command to resume watching.")
            return 0


def print_status(db_path: Path, limit: int = 20) -> int:
    if not db_path.is_file():
        print("No database yet.")
        return 0
    conn = db_module.connect(db_path)
    try:
        runs = conn.execute(
            "SELECT * FROM translation_runs ORDER BY id DESC LIMIT ?", (limit,),
        ).fetchall()
        if not runs:
            print("No translation runs yet.")
            return 0
        for run in runs:
            run_id = int(run["id"])
            source_counts = {
                row["status"]: row["n"]
                for row in conn.execute(
                    "SELECT status, COUNT(*) AS n FROM run_sources WHERE run_id=? GROUP BY status", (run_id,),
                )
            }
            item_counts = {
                row["status"]: row["n"]
                for row in conn.execute(
                    "SELECT status, COUNT(*) AS n FROM run_items WHERE run_id=? GROUP BY status", (run_id,),
                )
            }
            job = conn.execute(
                "SELECT job_id,status FROM batch_jobs WHERE run_id=? ORDER BY created_at DESC, job_id DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            print(
                f"run {run_id:06d}  mode={run['mode']}  status={run['status']}  model={run['model']}\n"
                f"  sources={source_counts or {}}  items={item_counts or {}}\n"
                f"  job={(job['job_id'] + ' (' + job['status'] + ')') if job else '-'}\n"
                f"  output={run['output_root']}\n"
                f"  updated={run['updated_at']}"
            )
    finally:
        conn.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Resumable Gemini Batch translation. Re-running the same command resumes the active run; "
            "use --new to abandon it and start a fresh run; --status shows run progress. "
            "Applied runs write directly to the official output directory and keep a per-run snapshot."
        )
    )
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--all", dest="translate_all", action="store_true",
                        help="Translate all entries, including existing success rows.")
    parser.add_argument("--new", action="store_true",
                        help="Abandon any active run and start a fresh one.")
    parser.add_argument("--status", action="store_true", help="Show recent translation runs.")
    parser.add_argument("--output-root", type=Path, default=DEFAULT_CANONICAL_OUTPUT,
                        help="Official output root written directly by applied runs.")
    parser.add_argument("--runs-root", type=Path, default=DEFAULT_RUNS_ROOT,
                        help="Base directory for per-run outputs (default output/runs).")
    parser.add_argument("--max-chunks", dest="max_chunks", type=int, default=None,
                        help="Only include the first N chunks in a new run (not rows/jobs).")
    parser.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST_USD,
                        help="Refuse submission if the next API call estimate exceeds this USD cap.")
    parser.add_argument("--source-char-budget", type=int, default=None)
    parser.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    parser.add_argument("--interval", type=int, default=30, help="Poll interval in seconds (default 30).")
    parser.add_argument("--no-watch", action="store_true", help="Submit and exit without polling.")
    parser.add_argument(
        "--no-batches", action="store_true",
        help="Use synchronous Gemini API calls instead of Batch API (faster for small runs).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Scan and estimate without calling the API.")
    args = parser.parse_args(argv)

    if args.status:
        return print_status(args.db_path)

    if not args.source_root.is_dir():
        print(f"Error: source root does not exist: {args.source_root}", file=sys.stderr)
        return 1
    mode = "all" if args.translate_all else "missing"
    entries = scan_entries(args.source_root)
    existing = load_existing_translations(args.db_path)
    budget = args.source_char_budget if args.source_char_budget is not None else MAX_SOURCE_CHARS_BUDGET
    if args.dry_run:
        if args.max_chunks is not None and args.max_chunks < 1:
            print("Error: --max-chunks must be >= 1.", file=sys.stderr)
            return 2
        plan = plan_run(
            entries, existing, mode=mode, model=args.model, source_char_budget=budget,
            max_chunks=args.max_chunks, max_cost_usd=args.max_cost_usd,
        )
        print(f"Sources scanned: {len(entries)} entries; mode={mode}")
        if mode == "all":
            print(f"All mode: {len(plan['items'])} translatable rows selected; "
                  f"{len(plan['skipped_items'])} non-translatable rows skipped")
        else:
            print(f"Missing mode: {len(plan['items'])} rows need translation")
        print(f"Unique source texts: {len(plan['unique_sources'])} -> {len(plan['chunks'])} chunks "
              "(one Batch job)")
        if args.max_chunks is not None:
            print(f"--max-chunks {args.max_chunks}: first {len(plan['chunks'])} chunk(s) selected")
        est = plan["estimate"]
        print(
            f"Estimated usage: input_tokens~{est['prompt_tokens']}, output_tokens~{est['output_tokens']}, "
            f"cost~${float(est['cost_usd']):.4f} (limit ${args.max_cost_usd:.2f}; cap is not actual spend)"
        )
        print("Dry run requested. Exiting without calling API.")
        return 0

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("Error: GEMINI_API_KEY environment variable is not set.", file=sys.stderr)
        return 2
    conn = db_module.connect(args.db_path)
    try:
        if args.new:
            abandon_active_runs(conn)
            conn.commit()
        active = None if args.new else get_active_run(conn)
        if active is not None:
            run_id = int(active["id"])
            print(f"Resuming active run {run_id:06d} (status={active['status']}, model={active['model']}).")
            run = active
            no_batches = bool(json.loads(run["params_json"]).get("no_batches", False))
        else:
            if args.max_chunks is not None and args.max_chunks < 1:
                print("Error: --max-chunks must be >= 1.", file=sys.stderr)
                return 2
            plan = plan_run(
                entries, existing, mode=mode, model=args.model, source_char_budget=budget,
                max_chunks=args.max_chunks, max_cost_usd=args.max_cost_usd,
            )
            if not plan["items"] and not plan["skipped_items"]:
                print("No entries to translate.")
                return 0
            if plan["over_budget"]:
                est = plan["estimate"]
                print(
                    f"Error: estimated cost ${float(est['cost_usd']):.4f} exceeds "
                    f"--max-cost-usd ${args.max_cost_usd:.2f}. No API request was made.",
                    file=sys.stderr,
                )
                return 3
            run_id = create_run(
                conn, entries, plan, mode=mode, model=args.model, source_root=args.source_root,
                runs_root=args.runs_root, source_char_budget=budget,
                canonical_output_root=args.output_root,
                no_batches=args.no_batches,
            )
            run = conn.execute("SELECT * FROM translation_runs WHERE id=?", (run_id,)).fetchone()
            no_batches = bool(json.loads(run["params_json"]).get("no_batches", False))
            print(
                f"Created run {run_id:06d}: {len(plan['items'])} translatable rows, "
                f"{len(plan['unique_sources'])} unique sources, {len(plan['chunks'])} chunks, "
                f"estimated ${float(plan['estimate']['cost_usd']):.4f}"
            )
        from google import genai

        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        return drive_run(
            conn, run_id, client, interval=args.interval, no_watch=args.no_watch,
            max_cost_usd=args.max_cost_usd, max_attempts=args.max_attempts,
            no_batches=no_batches,
        )
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
