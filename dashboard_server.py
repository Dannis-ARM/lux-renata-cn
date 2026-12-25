"""Local Web Dashboard Server for Lux Renata Gemini Batch Translation."""

from __future__ import annotations

import http.server
import json
import os
import sqlite3
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from google import genai
from ck3_validator import validate_translation

PORT = 8080
DB_PATH = Path("translation_cache.db")
OUTPUT_ROOT = Path("output/localization/simp_chinese")
SOURCE_ROOT = Path(
    r"E:\Platform\Steam\steamapps\workshop\content\1158310\3637096776\localization\english"
)

HTML_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <title>Lux Renata Batch Translation Dashboard</title>
    <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-gray-900 text-gray-100 font-sans min-h-screen p-8">
    <div class="max-w-4xl mx-auto">
        <header class="mb-8 flex justify-between items-center border-b border-gray-800 pb-4">
            <h1 class="text-2xl font-bold text-indigo-400">🚀 Lux Renata Batch Translation Control Panel</h1>
            <span id="timer" class="text-sm text-gray-400">下次自动检查: 10:00</span>
        </header>

        <!-- Status Card -->
        <div class="bg-gray-800 rounded-xl p-6 shadow-lg mb-6 border border-gray-700">
            <div class="flex justify-between items-center mb-4">
                <h2 class="text-lg font-semibold text-gray-200">Gemini Batch Job 状态</h2>
                <button onclick="fetchStatus()" class="bg-indigo-600 hover:bg-indigo-500 text-white px-4 py-2 rounded-lg text-sm font-medium transition">立即刷新</button>
            </div>
            <div id="status-content" class="space-y-3">
                <p class="text-gray-400 animate-pulse">正在加载任务状态...</p>
            </div>
        </div>

        <!-- Action Card -->
        <div class="bg-gray-800 rounded-xl p-6 shadow-lg border border-gray-700 flex justify-between items-center">
            <div>
                <h2 class="text-lg font-semibold text-gray-200">下载并生成汉化 Mod</h2>
                <p class="text-sm text-gray-400 mt-1">当 Batch 任务状态变为 SUCCEEDED 后，点击右侧按钮下载结果、校验并生成 YAML。</p>
            </div>
            <button id="download-btn" onclick="triggerDownload()" disabled class="bg-gray-700 text-gray-500 cursor-not-allowed px-6 py-3 rounded-xl font-bold transition">下载并生成 YAML</button>
        </div>

        <!-- Logs -->
        <div class="mt-8 bg-black rounded-xl p-4 font-mono text-xs text-green-400 h-48 overflow-y-auto border border-gray-800" id="log-box">
            [System] Dashboard initialized. Polling interval: 10 minutes.
        </div>
    </div>

    <script>
        let countdown = 600; // 10 minutes in seconds

        function log(msg) {
            const box = document.getElementById('log-box');
            box.innerHTML += `\\n[${new Date().toLocaleTimeString()}] ${msg}`;
            box.scrollTop = box.scrollHeight;
        }

        async function fetchStatus() {
            log("正在向 Google API 查询 Batch 任务状态...");
            try {
                const res = await fetch('/api/status');
                const data = await res.json();
                const container = document.getElementById('status-content');
                const btn = document.getElementById('download-btn');

                if (data.error) {
                    container.innerHTML = `<p class="text-red-400">错误: ${data.error}</p>`;
                    log(`查询失败: ${data.error}`);
                    return;
                }

                if (!data.jobs || data.jobs.length === 0) {
                    container.innerHTML = `<p class="text-yellow-400">未发现任何 Batch 任务。</p>`;
                    log("未发现任何 Batch 任务。");
                    return;
                }

                let html = '';
                let hasSucceeded = false;
                data.jobs.forEach(job => {
                    const isSuccess = job.state.includes('SUCCEEDED');
                    if (isSuccess) hasSucceeded = true;
                    html += `
                        <div class="bg-gray-900 p-4 rounded-lg border border-gray-700 flex justify-between items-center">
                            <div>
                                <p class="font-mono text-indigo-300 font-bold">${job.name}</p>
                                <p class="text-xs text-gray-400 mt-1">模型: ${job.model} | 创建时间: ${job.create_time}</p>
                            </div>
                            <span class="px-3 py-1 rounded-full text-xs font-bold ${isSuccess ? 'bg-green-900 text-green-300' : 'bg-yellow-900 text-yellow-300'}">${job.state}</span>
                        </div>
                    `;
                });
                container.innerHTML = html;

                if (hasSucceeded) {
                    btn.disabled = false;
                    btn.className = "bg-green-600 hover:bg-green-500 text-white px-6 py-3 rounded-xl font-bold transition shadow-lg";
                    log("检测到 Batch 任务已成功完成 (SUCCEEDED)！可以点击下载按钮。");
                } else {
                    btn.disabled = true;
                    btn.className = "bg-gray-700 text-gray-500 cursor-not-allowed px-6 py-3 rounded-xl font-bold transition";
                }
            } catch (e) {
                log(`请求异常: ${e.message}`);
            }
            countdown = 600; // reset timer
        }

        async function triggerDownload() {
            if (!confirm("确定要下载结果并生成本地汉化 Mod 文件吗？")) return;
            log("开始下载 Batch 翻译结果并生成 YAML...");
            const btn = document.getElementById('download-btn');
            btn.disabled = true;
            btn.innerText = "处理中...";

            try {
                const res = await fetch('/api/download', { method: 'POST' });
                const data = await res.json();
                if (data.success) {
                    log(`处理成功！成功条目: ${data.success_count}, 兜底条目: ${data.fallback_count}`);
                    alert("汉化文件生成成功！已保存在 output/localization/simp_chinese/ 目录下。");
                } else {
                    log(`处理失败: ${data.error}`);
                    alert(`处理失败: ${data.error}`);
                }
            } catch (e) {
                log(`下载请求异常: ${e.message}`);
            }
            btn.disabled = false;
            btn.innerText = "下载并生成 YAML";
        }

        // Timer countdown
        setInterval(() => {
            countdown--;
            const mins = Math.floor(countdown / 60);
            const secs = countdown % 60;
            document.getElementById('timer').innerText = `下次自动检查: ${mins.toString().padStart(2, '0')}:${secs.toString().padStart(2, '0')}`;
            if (countdown <= 0) {
                fetchStatus();
            }
        }, 1000);

        // Initial fetch
        fetchStatus();
    </script>
</body>
</html>
"""


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        parsed_url = urlparse(self.path)
        if parsed_url.path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML_PAGE.encode("utf-8"))
        elif parsed_url.path == "/api/status":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            try:
                api_key = os.environ.get("GEMINI_API_KEY")
                if not api_key:
                    response_data = {"error": "GEMINI_API_KEY environment variable is not set."}
                else:
                    client = genai.Client(api_key=api_key)
                    jobs = list(client.batches.list())
                    job_list = []
                    for job in jobs:
                        job_list.append({
                            "name": job.name,
                            "model": getattr(job, "model", "N/A"),
                            "state": str(getattr(job, "state", "N/A")),
                            "create_time": str(getattr(job, "create_time", "N/A")),
                        })
                    response_data = {"jobs": job_list}
            except Exception as exc:
                response_data = {"error": str(exc)}
            self.wfile.write(json.dumps(response_data, ensure_ascii=False).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        parsed_url = urlparse(self.path)
        if parsed_url.path == "/api/download":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            try:
                api_key = os.environ.get("GEMINI_API_KEY")
                if not api_key:
                    raise RuntimeError("GEMINI_API_KEY not set.")
                
                client = genai.Client(api_key=api_key)
                jobs = list(client.batches.list())
                succeeded_job = None
                for job in jobs:
                    if "SUCCEEDED" in str(job.state).upper():
                        succeeded_job = job
                        break
                
                if not succeeded_job:
                    raise RuntimeError("No succeeded batch job found.")

                output_info = getattr(succeeded_job, 'output', None)
                output_file_name = getattr(output_info, 'file', None) or getattr(output_info, 'guri', None)
                if not output_file_name:
                    raise RuntimeError("Output file URI missing in job.")

                content_bytes = client.files.download(file=output_file_name)
                output_jsonl_path = Path("batch_results_downloaded.jsonl")
                output_jsonl_path.write_bytes(content_bytes)

                # Update SQLite and generate YAML
                conn = sqlite3.connect(DB_PATH)
                cursor = conn.cursor()
                success_count = 0
                fallback_count = 0

                lines = output_jsonl_path.read_text(encoding="utf-8").splitlines()
                for line in lines:
                    if not line.strip():
                        continue
                    res_obj = json.loads(line)
                    response_data = res_obj.get("response", {})
                    candidates = response_data.get("candidates", [])
                    if not candidates:
                        continue
                    parts = candidates[0].get("content", {}).get("parts", [])
                    text_content = "".join(p.get("text", "") for p in parts).strip()
                    try:
                        translated_map = json.loads(text_content)
                    except Exception:
                        continue

                    if not isinstance(translated_map, dict):
                        continue

                    for key, translated_val in translated_map.items():
                        cursor.execute("SELECT file_path, source_text FROM translations WHERE key = ?", (key,))
                        rows = cursor.fetchall()
                        for rel_path, source_text in rows:
                            valid, _ = validate_translation(source_text, translated_val)
                            final_text = translated_val if valid else source_text
                            status = "success" if valid else "fallback"
                            if valid:
                                success_count += 1
                            else:
                                fallback_count += 1
                            cursor.execute(
                                """
                                UPDATE translations 
                                SET translated_text = ?, status = ?
                                WHERE file_path = ? AND key = ?
                                """,
                                (final_text, status, rel_path, key),
                            )
                conn.commit()

                # Regenerate YAMLs
                OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
                entry_pattern = __import__('re').compile(
                    rf'^\s*(?P<key>[A-Za-z0-9_]+)\s*:\s*(?P<version>\d+\s*)?'
                    r'"(?P<value>(?:\\.|[^"\\])*)"',
                    __import__('re').MULTILINE,
                )
                yml_files = list(SOURCE_ROOT.glob("**/*.yml"))
                for path in yml_files:
                    rel_path = path.relative_to(SOURCE_ROOT).as_posix()
                    try:
                        content = path.read_text(encoding="utf-8-sig")
                    except Exception:
                        continue
                    entries = []
                    for match in entry_parser := entry_pattern.finditer(content):
                        entries.append((match.group("key"), (match.group("version") or "").strip()))
                    if not entries:
                        continue

                    out_rel_path = rel_path.replace("l_english.yml", "l_simp_chinese.yml")
                    out_path = OUTPUT_ROOT / out_rel_path
                    out_path.parent.mkdir(parents=True, exist_ok=True)

                    yml_lines = ["l_simp_chinese:"]
                    for key, version in entries:
                        version_suffix = f":{version}" if version else ""
                        cursor.execute("SELECT translated_text FROM translations WHERE file_path = ? AND key = ?", (rel_path, key))
                        row = cursor.fetchone()
                        val = row[0] if row and row[0] else ""
                        escaped = val.replace("\\", "\\\\").replace('"', '\\"').replace("\r\n", "\n").replace("\r", "\n").replace("\n", r"\n")
                        yml_lines.append(f' {key}{version_suffix}: "{escaped}"')
                    out_path.write_text("\n".join(yml_lines) + "\n", encoding="utf-8-sig")

                conn.close()
                response_data = {"success": True, "success_count": success_count, "fallback_count": fallback_count}
            except Exception as exc:
                response_data = {"success": False, "error": str(exc)}

            self.wfile.write(json.dumps(response_data, ensure_ascii=False).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        # Silence default http server logs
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
