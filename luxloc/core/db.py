"""Clean run-centric SQLite schema for the translation pipeline."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS entries (
    file_path   TEXT NOT NULL,
    key         TEXT NOT NULL,
    version     TEXT NOT NULL DEFAULT '',
    source_text TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    PRIMARY KEY (file_path, key)
);

CREATE TABLE IF NOT EXISTS translations (
    file_path       TEXT NOT NULL,
    key             TEXT NOT NULL,
    version         TEXT NOT NULL DEFAULT '',
    source_text     TEXT NOT NULL,
    source_hash     TEXT NOT NULL,
    translated_text TEXT NOT NULL,
    status          TEXT NOT NULL,              -- success | fallback
    origin          TEXT NOT NULL DEFAULT 'batch', -- batch | rule | manual
    run_id          INTEGER,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (file_path, key)
);

CREATE TABLE IF NOT EXISTS translation_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mode        TEXT NOT NULL,                  -- all | missing
    status      TEXT NOT NULL,                  -- preparing | submitted | watching | applied | failed | abandoned
    model       TEXT NOT NULL,
    source_root TEXT NOT NULL,
    output_root TEXT NOT NULL,           -- per-run comparison snapshot under output/runs/
    canonical_output_root TEXT NOT NULL, -- official output/localization/simp_chinese
    params_json TEXT NOT NULL,
    source_snapshot_hash TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    applied_at  TEXT
);

CREATE TABLE IF NOT EXISTS run_items (
    run_id      INTEGER NOT NULL,
    file_path   TEXT NOT NULL,
    key         TEXT NOT NULL,
    version     TEXT NOT NULL DEFAULT '',
    source_text TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    old_text    TEXT,
    old_status  TEXT,
    status      TEXT NOT NULL DEFAULT 'pending', -- pending | skipped | applied | invalid
    translation TEXT,
    error       TEXT,
    PRIMARY KEY (run_id, file_path, key)
);

CREATE TABLE IF NOT EXISTS run_sources (
    run_id      INTEGER NOT NULL,
    source_text TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    item_id     INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending', -- pending | done | invalid
    translation TEXT,
    error       TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, source_text)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_run_sources_chunk_item
    ON run_sources(run_id, chunk_index, item_id) WHERE chunk_index >= 0;

CREATE TABLE IF NOT EXISTS run_chunks (
    run_id       INTEGER NOT NULL,
    chunk_index  INTEGER NOT NULL,
    custom_id    TEXT NOT NULL,
    batch_job_id TEXT,
    attempts     INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'pending', -- pending | submitted | succeeded | failed
    prompt_tokens   INTEGER DEFAULT 0,
    output_tokens   INTEGER DEFAULT 0,
    error        TEXT,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (run_id, chunk_index)
);

CREATE TABLE IF NOT EXISTS batch_jobs (
    job_id             TEXT PRIMARY KEY,
    run_id             INTEGER NOT NULL,
    model              TEXT NOT NULL,
    status             TEXT NOT NULL,           -- API state, then PROCESSED
    chunk_indexes_json TEXT NOT NULL,
    uploaded_file      TEXT,
    requests_path      TEXT,
    results_path       TEXT,
    prompt_tokens      INTEGER DEFAULT 0,
    output_tokens      INTEGER DEFAULT 0,
    actual_cost_usd    REAL DEFAULT 0,
    error              TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS translation_overwrite_log (
    file_path   TEXT NOT NULL,
    key         TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    run_id      INTEGER NOT NULL,
    job_id      TEXT NOT NULL,
    model       TEXT,
    old_text    TEXT,
    old_status  TEXT,
    new_text    TEXT,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (file_path, key, source_hash, run_id)
);

CREATE TABLE IF NOT EXISTS quality_judgements (
    file_path       TEXT NOT NULL,
    key             TEXT NOT NULL,
    score           INTEGER NOT NULL,
    issues_json     TEXT NOT NULL,
    source_text     TEXT NOT NULL,
    translated_text TEXT NOT NULL,
    model           TEXT,
    judged_at       TEXT,
    PRIMARY KEY (file_path, key)
);
CREATE INDEX IF NOT EXISTS idx_judgements_score
    ON quality_judgements(score, file_path, key);

CREATE TABLE IF NOT EXISTS quality_fix_log (
    file_path   TEXT NOT NULL,
    key         TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    old_text    TEXT,
    old_status  TEXT,
    new_text    TEXT,
    score       INTEGER,
    issues      TEXT,
    model       TEXT,
    created_at  TEXT,
    PRIMARY KEY (file_path, key, source_hash)
);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn
