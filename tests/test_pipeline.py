"""Offline coverage for the run-centric translation pipeline and helpers."""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace

from luxloc.core import apply_results, ck3_validator, db, job_store, release_check, translation_rules
from luxloc.pipeline import batch_translate, revert_translation
from luxloc.quality import quality_audit, quality_fix


def _source(tmp_path: Path) -> Path:
    source_root = tmp_path / "src"
    source_root.mkdir()
    (source_root / "test_l_english.yml").write_text(
        'l_english:\n KEY_ONE:0 "Hello $NAME$"\n KEY_TWO:0 "World"\n KEY_REF:0 "$VALUE$"\n',
        encoding="utf-8-sig",
    )
    return source_root


def _plan(source_root: Path, db_path: Path, mode: str = "all") -> dict:
    entries = batch_translate.scan_entries(source_root)
    existing = batch_translate.load_existing_translations(db_path)
    return batch_translate.plan_run(
        entries, existing, mode=mode, model="gemini-2.5-flash-lite",
        source_char_budget=40000, max_chunks=None, max_cost_usd=2.0,
    )


class FakeFiles:
    def __init__(self):
        self.content = ""

    def upload(self, file, config=None):
        return SimpleNamespace(name=f"files/{Path(file).name}")

    def download(self, file):
        return self.content


class FakeBatches:
    def __init__(self, state="PENDING", job_name="batches/run_test"):
        self.state = state
        self.job_name = job_name
        self.created = 0

    def create(self, model, src):
        self.created += 1
        return SimpleNamespace(name=self.job_name, state="PENDING", model=model)

    def get(self, name):
        return SimpleNamespace(
            name=name, state=self.state, model="gemini-2.5-flash-lite",
            dest=SimpleNamespace(file_name="files/results"), error=None,
        )


class FakeClient:
    def __init__(self, state="PENDING", content=""):
        self.files = FakeFiles()
        self.files.content = content
        self.batches = FakeBatches(state=state)


def test_schema_is_clean_and_has_no_review_tables(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "cache.db")
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"entries", "translations", "translation_runs", "run_items", "run_sources", "run_chunks",
            "batch_jobs", "translation_overwrite_log", "quality_judgements"} <= tables
    assert not any(name.startswith("review_") for name in tables)


def test_dry_run_reports_chunk_and_cost_without_creating_db(tmp_path: Path) -> None:
    source_root = _source(tmp_path)
    db_path = tmp_path / "cache.db"
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        rc = batch_translate.main([
            "--source-root", str(source_root), "--db-path", str(db_path), "--all", "--dry-run",
        ])
    assert rc == 0
    output = buffer.getvalue()
    assert "All mode: 2 translatable rows selected" in output
    assert "1 chunks" in output
    assert not db_path.exists()


def test_run_apply_preserves_old_on_invalid_and_revert(tmp_path: Path) -> None:
    source_root = _source(tmp_path)
    db_path = tmp_path / "cache.db"
    runs_root = tmp_path / "runs"
    official_root = tmp_path / "canonical"
    conn = db.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO translations VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("test_l_english.yml", "KEY_ONE", "0", "Hello $NAME$", batch_translate.compute_hash("Hello $NAME$"),
             "旧译 $NAME$", "success", "batch", None, "2026-01-01"),
        )
        conn.commit()
        plan = _plan(source_root, db_path)
        run_id = batch_translate.create_run(
            conn, batch_translate.scan_entries(source_root), plan, mode="all",
            model="gemini-2.5-flash-lite", source_root=source_root, runs_root=runs_root,
            source_char_budget=40000, canonical_output_root=official_root,
        )
        conn.execute("UPDATE run_sources SET status='done', translation=? WHERE run_id=? AND source_text=?",
                     ("你好 $NAME$", run_id, "Hello $NAME$"))
        conn.execute("UPDATE run_sources SET status='invalid', translation=NULL WHERE run_id=? AND source_text=?",
                     (run_id, "World"))
        conn.commit()
        run = conn.execute("SELECT * FROM translation_runs WHERE id=?", (run_id,)).fetchone()
        summary = batch_translate.apply_run(conn, run, db_path=db_path)
        assert summary["applied"] == 3
        assert summary["overwritten_logged"] == 1
        assert summary["fallback"] == 1
        rows = dict(conn.execute("SELECT key, translated_text FROM translations").fetchall())
        statuses = dict(conn.execute("SELECT key, status FROM translations").fetchall())
        assert rows["KEY_ONE"] == "你好 $NAME$"
        assert rows["KEY_REF"] == "$VALUE$"
        assert statuses["KEY_TWO"] == "fallback"
        run_output = runs_root / f"run_{run_id:06d}" / "localization" / "simp_chinese"
        assert (run_output / "test_l_simp_chinese.yml").is_file()
        assert (official_root / "test_l_simp_chinese.yml").is_file()
        assert "你好 $NAME$" in (official_root / "test_l_simp_chinese.yml").read_text(encoding="utf-8-sig")
        assert (runs_root / f"run_{run_id:06d}" / "descriptor.mod").is_file()
        rolled = revert_translation.revert_run(db_path, run_id=run_id)
        assert rolled["reverted"] == 1
        restored = conn.execute("SELECT translated_text FROM translations WHERE key='KEY_ONE'").fetchone()[0]
        assert restored == "旧译 $NAME$"
        assert "旧译 $NAME$" in (run_output / "test_l_simp_chinese.yml").read_text(encoding="utf-8-sig")
        assert "旧译 $NAME$" in (official_root / "test_l_simp_chinese.yml").read_text(encoding="utf-8-sig")
        assert revert_translation.revert_run(db_path, run_id=run_id)["reverted"] == 0
    finally:
        conn.close()


def test_submit_then_resume_parses_results_and_applies(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    source_root = _source(tmp_path)
    db_path = tmp_path / "cache.db"
    runs_root = tmp_path / "runs"
    official_root = tmp_path / "official"
    conn = db.connect(db_path)
    try:
        plan = _plan(source_root, db_path)
        run_id = batch_translate.create_run(
            conn, batch_translate.scan_entries(source_root), plan, mode="all",
            model="gemini-2.5-flash-lite", source_root=source_root, runs_root=runs_root,
            source_char_budget=40000, canonical_output_root=official_root,
        )
        client = FakeClient(state="PENDING", content="")
        assert batch_translate.drive_run(
            conn, run_id, client, interval=0, no_watch=True, max_cost_usd=2.0, max_attempts=3,
        ) == 0
        job = conn.execute("SELECT * FROM batch_jobs WHERE run_id=?", (run_id,)).fetchone()
        assert job["status"] in ("PENDING", "RUNNING")
        chunk = conn.execute(
            "SELECT chunk_index, custom_id FROM run_chunks WHERE run_id=? AND batch_job_id=?",
            (run_id, job["job_id"]),
        ).fetchone()
        sources = conn.execute(
            "SELECT source_text, item_id FROM run_sources WHERE run_id=? AND chunk_index=?",
            (run_id, chunk["chunk_index"]),
        ).fetchall()
        answers = []
        for row in sources:
            text = "你好 $NAME$" if row["source_text"] == "Hello $NAME$" else "世界"
            answers.append({"id": str(row["item_id"]), "text": text})
        payload = json.dumps(answers, ensure_ascii=False)
        result_line = json.dumps({
            "custom_id": chunk["custom_id"],
            "response": {
                "candidates": [{"content": {"parts": [{"text": payload}]}}],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
            },
        }, ensure_ascii=False)
        client = FakeClient(state="SUCCEEDED", content=result_line + "\n")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            rc = batch_translate.drive_run(
                conn, run_id, client, interval=0, no_watch=False, max_cost_usd=2.0, max_attempts=3,
            )
        assert rc == 0
        assert client.batches.created == 0
        run = conn.execute("SELECT * FROM translation_runs WHERE id=?", (run_id,)).fetchone()
        assert run["status"] == "applied"
        rows = dict(conn.execute("SELECT key, translated_text FROM translations").fetchall())
        assert rows == {"KEY_ONE": "你好 $NAME$", "KEY_TWO": "世界", "KEY_REF": "$VALUE$"}
    finally:
        conn.close()


def test_direct_mode_runs_without_batch_api(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    source_root = _source(tmp_path)
    db_path = tmp_path / "cache.db"
    runs_root = tmp_path / "runs"
    official_root = tmp_path / "official"
    conn = db.connect(db_path)
    try:
        plan = _plan(source_root, db_path)
        run_id = batch_translate.create_run(
            conn, batch_translate.scan_entries(source_root), plan, mode="all",
            model="gemini-2.5-flash-lite", source_root=source_root, runs_root=runs_root,
            source_char_budget=40000, canonical_output_root=official_root, no_batches=True,
        )

        class FakeModels:
            def generate_content(self, model, contents, config=None):
                id_map = json.loads(contents)
                answers = [
                    {"id": key, "text": "你好 $NAME$" if value.startswith("Hello") else "世界"}
                    for key, value in id_map.items()
                ]
                return SimpleNamespace(
                    text=json.dumps(answers, ensure_ascii=False),
                    usage_metadata=SimpleNamespace(prompt_token_count=10, candidates_token_count=5),
                )

        class DirectClient:
            def __init__(self):
                self.models = FakeModels()
                self.batches = FakeBatches()

        client = DirectClient()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            rc = batch_translate.drive_run(
                conn, run_id, client, interval=0, no_watch=False, max_cost_usd=2.0,
                max_attempts=3, no_batches=True,
            )
        assert rc == 0
        assert client.batches.created == 0
        run = conn.execute("SELECT * FROM translation_runs WHERE id=?", (run_id,)).fetchone()
        assert run["status"] == "applied"
        rows = dict(conn.execute("SELECT key, translated_text FROM translations").fetchall())
        assert rows == {"KEY_ONE": "你好 $NAME$", "KEY_TWO": "世界", "KEY_REF": "$VALUE$"}
    finally:
        conn.close()


def test_validator_and_parsing_helpers() -> None:
    assert ck3_validator.validate_translation("Hello $NAME$", "你好 $NAME$")[0]
    assert not ck3_validator.validate_translation("Hello #EMP all#!", "你好 全部")[0]
    assert apply_results.parse_json_payload('```json\n{"0": "你好", "1": "世界",}\n```') == {"0": "你好", "1": "世界"}
    assert batch_translate.has_translatable_text("Hello")
    assert not batch_translate.has_translatable_text("$VALUE$")
    assert job_store.estimate_cost([1000], 1000, "gemini-2.5-flash-lite")["cost_usd"] > 0


def test_deterministic_rules() -> None:
    assert translation_rules.forced_translation("key_article", "the ") == translation_rules.ARTICLE_BLANK
    ref = translation_rules.ReferenceIndex(en={"dynnp_ap": "ap "}, cn={"dynnp_ap": "阿普· "})
    assert translation_rules.forced_translation("dynnp_ap", "ap ", ref) == "阿普· "


def test_offline_audit_flags_suspicious_rows() -> None:
    rows = [
        {"file_path": "t.yml", "key": "k1", "source_text": "Isaurian", "translated_text": "非常非常长的错误译文内容添加了很多很多字", "status": "success"},
        {"file_path": "t.yml", "key": "k2", "source_text": "Hello", "translated_text": "你好", "status": "success"},
    ]
    audit = quality_audit.offline_audit(rows, None)
    assert audit["misaligned_rows"] == 1
    assert audit["success_rows"] == 2


def test_quality_fix_applies_scored_correction(tmp_path: Path) -> None:
    db_path = tmp_path / "cache.db"
    conn = db.connect(db_path)
    conn.execute(
        "INSERT INTO translations VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("t.yml", "k", "0", "Count", batch_translate.compute_hash("Count"), "伯爵领", "success", "batch", None, "2026-01-01"),
    )
    conn.commit()
    conn.close()
    output_root = tmp_path / "out"
    output_root.mkdir()
    (output_root / "t_l_simp_chinese.yml").write_text('l_simp_chinese:\n k:0 "伯爵领"\n', encoding="utf-8-sig")
    items = [{"file_path": "t.yml", "key": "k", "source_text": "Count", "translated_text": "伯爵领",
              "score": 2, "issues": ["term"], "corrected": "伯爵"}]
    result = quality_fix.apply_fixes(db_path, output_root, items, max_score=2, model="test")
    assert result["counts"]["to_apply"] == 1
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT translated_text FROM translations WHERE key='k'").fetchone()[0] == "伯爵"
    conn.close()


def test_release_check_passes_when_db_and_output_match(tmp_path: Path) -> None:
    source_root = tmp_path / "src"
    output_root = tmp_path / "out"
    source_root.mkdir()
    output_root.mkdir()
    (source_root / "a_l_english.yml").write_text('l_english:\n hello:0 "Hello"\n', encoding="utf-8-sig")
    (output_root / "a_l_simp_chinese.yml").write_text('l_simp_chinese:\n hello:0 "你好"\n', encoding="utf-8-sig")
    db_path = tmp_path / "cache.db"
    conn = db.connect(db_path)
    conn.execute(
        "INSERT INTO translations VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("a_l_english.yml", "hello", "0", "Hello", batch_translate.compute_hash("Hello"), "你好", "success", "batch", None, "2026-01-01"),
    )
    conn.commit()
    conn.close()
    result = release_check.check_release(db_path, source_root, output_root)
    assert result["ready"] is True
