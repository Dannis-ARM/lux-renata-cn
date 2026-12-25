"""Local Web Dashboard Server for Lux Renata Gemini Batch Translation."""

from __future__ import annotations

import http.server
import json
import os
import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from google import genai
from luxloc.core.apply_results import apply_results
from luxloc.core import job_store
from luxloc.pipeline.retry_failed import submit_retry

PORT = 8080
DB_PATH = Path("translation_cache.db")
OUTPUT_ROOT = Path("output/localization/simp_chinese")
SOURCE_ROOT = Path(
    r"E:\Platform\Steam\steamapps\workshop\content\1158310\3637096776\localization\english"
)
DASHBOARD_HTML = Path(__file__).with_name("dashboard.html")


def _normalize_state(state: object) -> str:
    text = str(state).upper()
    for name in ("PENDING", "RUNNING", "CANCELLING", "CANCELLED", "SUCCEEDED", "FAILED", "EXPIRED"):
        if name in text:
            return name
    return text.split(".")[-1] if "." in text else text


def fetch_entries(query: str, status: str, page: int, page_size: int) -> dict:
    if not DB_PATH.exists():
        return {"items": [], "total": 0, "page": page, "page_size": page_size, "stats": {}}
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_translations_status ON translations(status)")
        where: list[str] = []
        params: list[object] = []
        if status and status.lower() != "all":
            where.append("status = ?")
            params.append(status)
        if query:
            where.append("(key LIKE ? OR source_text LIKE ? OR translated_text LIKE ? OR file_path LIKE ?)")
            like = f"%{query}%"
            params.extend([like, like, like, like])
        clause = (" WHERE " + " AND ".join(where)) if where else ""

        total = conn.execute(f"SELECT COUNT(*) FROM translations{clause}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT file_path, key, source_text, translated_text, status FROM translations{clause} "
            "ORDER BY file_path, key LIMIT ? OFFSET ?",
            [*params, page_size, (page - 1) * page_size],
        ).fetchall()
        stats = {
            str(r[0]): r[1]
            for r in conn.execute("SELECT status, COUNT(*) FROM translations GROUP BY status").fetchall()
        }
        return {
            "items": [dict(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "stats": stats,
        }
    finally:
        conn.close()


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    def _send_json(self, data: dict) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(DASHBOARD_HTML.read_text(encoding="utf-8").encode("utf-8"))
            return
        if parsed.path == "/api/status":
            try:
                api_key = os.environ.get("GEMINI_API_KEY")
                if not api_key:
                    self._send_json({"error": "GEMINI_API_KEY environment variable is not set."})
                    return
                client = genai.Client(api_key=api_key)
                jobs = []
                for job in client.batches.list():
                    state = _normalize_state(getattr(job, "state", "N/A"))
                    jobs.append(
                        {
                            "name": job.name,
                            "model": getattr(job, "model", "N/A"),
                            "state": state,
                            "create_time": str(getattr(job, "create_time", "N/A")),
                        }
                    )
                    tracked = job_store.get_job(DB_PATH, job.name)
                    if tracked is not None and tracked["status"] != state:
                        job_store.update_job(DB_PATH, job.name, status=state)
                history = [dict(row) for row in job_store.list_jobs(DB_PATH, 10)]
                self._send_json({"jobs": jobs, "history": history})
            except Exception as exc:
                self._send_json({"error": str(exc)})
            return
        if parsed.path == "/api/entries":
            qs = parse_qs(parsed.query)
            query = (qs.get("query") or [""])[0].strip()
            status = (qs.get("status") or ["all"])[0].strip()
            try:
                page = max(1, int((qs.get("page") or ["1"])[0]))
                page_size = min(200, max(1, int((qs.get("page_size") or ["50"])[0])))
            except ValueError:
                page, page_size = 1, 50
            try:
                self._send_json(fetch_entries(query, status, page, page_size))
            except Exception as exc:
                self._send_json({"error": str(exc), "items": [], "total": 0, "page": page, "page_size": page_size})
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/cancel":
            try:
                api_key = os.environ.get("GEMINI_API_KEY")
                if not api_key:
                    raise RuntimeError("GEMINI_API_KEY not set.")
                client = genai.Client(api_key=api_key)
                results = []
                for job in client.batches.list():
                    state = str(getattr(job, "state", "UNKNOWN"))
                    upper = state.upper()
                    if any(k in upper for k in ("PENDING", "RUNNING", "CANCELLING")):
                        try:
                            cancelled = client.batches.cancel(name=job.name)
                            results.append({"name": job.name, "state": str(cancelled.state)})
                        except Exception as exc:
                            results.append({"name": job.name, "state": f"error: {exc}"})
                self._send_json({"success": True, "results": results})
            except Exception as exc:
                self._send_json({"error": str(exc)})
            return
        if parsed.path == "/api/download":
            try:
                api_key = os.environ.get("GEMINI_API_KEY")
                if not api_key:
                    raise RuntimeError("GEMINI_API_KEY not set.")
                client = genai.Client(api_key=api_key)
                succeeded_job = next(
                    (job for job in client.batches.list() if "SUCCEEDED" in str(job.state).upper()),
                    None,
                )
                if not succeeded_job:
                    raise RuntimeError("No succeeded batch job found.")
                dest = getattr(succeeded_job, "dest", None)
                output_file_name = getattr(dest, "file_name", None) if dest else None
                if not output_file_name:
                    output_info = getattr(succeeded_job, "output", None)
                    output_file_name = getattr(output_info, "file", None) or getattr(output_info, "guri", None)
                if not output_file_name:
                    raise RuntimeError("Output file name missing in job.dest.")

                content_bytes = client.files.download(file=output_file_name)
                output_jsonl_path = Path("batch_results_downloaded.jsonl")
                if isinstance(content_bytes, bytes):
                    output_jsonl_path.write_bytes(content_bytes)
                else:
                    output_jsonl_path.write_text(str(content_bytes), encoding="utf-8")
                job_model = str(getattr(succeeded_job, "model", "") or "").split("/")[-1] or "gemini-3.1-flash-lite"
                summary = apply_results(
                    results_path=output_jsonl_path,
                    source_root=SOURCE_ROOT,
                    db_path=DB_PATH,
                    output_root=OUTPUT_ROOT,
                    job_id=succeeded_job.name,
                    model=job_model,
                )
                if (summary.get("missing_count", 0) + summary.get("fallback_count", 0)) > 0:
                    retry_result = submit_retry(
                        model=job_model,
                        db_path=DB_PATH,
                        source_root=SOURCE_ROOT,
                        output_root=OUTPUT_ROOT,
                    )
                    summary["auto_retry_returncode"] = retry_result.returncode
                    summary["auto_retry_submitted"] = "Batch job created successfully" in (retry_result.stdout or "")
                    if retry_result.stderr:
                        summary["auto_retry_error"] = retry_result.stderr.strip()[-500:]
                self._send_json({"success": True, **summary})
            except Exception as exc:
                self._send_json({"success": False, "error": str(exc)})
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format, *args):
        pass


def main() -> int:
    server = http.server.HTTPServer(("127.0.0.1", PORT), DashboardHandler)
    print(f"Starting Local Web Dashboard at http://127.0.0.1:{PORT}")
    print("Press Ctrl+C to stop the server.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard server stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
