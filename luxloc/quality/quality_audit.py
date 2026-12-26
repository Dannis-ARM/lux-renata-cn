"""Quality audit for existing translations in translation_cache.db.

Two modes:
1. Offline audit (default, read-only DB): computes cheap quality signals and
   writes prioritized candidate CSV lists plus report.md / report.json to
   --output-dir.
2. LLM sampling judge (--judge-sample N or --judge-csv PATH): sends a sample
   of rows to Gemini with a QA rubric, estimates the error rate and writes the
   per-row judgements. Requires GEMINI_API_KEY.

Usage:
    uv run python cli.py quality-audit
    uv run python cli.py quality-audit --judge-sample 200 --dry-run
    uv run python cli.py quality-audit --judge-sample 200
    uv run python cli.py quality-audit --judge-csv .scratch/quality_audit/likely_misaligned.csv
"""

from __future__ import annotations

import argparse
import csv
import difflib
import hashlib
import json
import math
import os
import random
import re
import sqlite3
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from luxloc.core.apply_results import parse_json_payload
from luxloc.core.ck3_validator import validate_translation
from luxloc.core import job_store
from luxloc.core.translation_rules import ReferenceIndex, load_reference_index
from luxloc.config import VANILLA_ROOT
from luxloc.quality.quality_judgements import record_judgements

DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_OUTPUT_DIR = Path(".scratch/quality_audit")
DEFAULT_MODEL = "gemini-2.5-flash-lite"
DEFAULT_CHUNK_SIZE = 20
DEFAULT_MAX_COST_USD = 0.5
DETECT_OUTPUT_TOKENS_PER_ITEM = 12
FIX_OUTPUT_TOKENS_PER_ITEM = 45
EXPECTED_FLAGGED_RATIO = 0.16
DEFAULT_VANILLA_ROOT = VANILLA_ROOT

TOKEN_RE = re.compile(r"\$[A-Za-z0-9_|+=\-\.]+\$|\[[^\]]+\]|#[A-Za-z0-9_]+|#!|@[A-Za-z0-9_]+!?")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
FUNCTION_WORD_RE = re.compile(
    r"\b(?:the|and|of|to|for|with|in|on|at|by|from|you|your|is|are|was|were|be|not|no|or|if|when|"
    r"this|that|these|those|his|her|their|its|as|it|he|she|they|we|i|a|an)\b",
    re.IGNORECASE,
)

PAREN_RE = re.compile(r"[（(][^（）()]*[）)]")
LEFTOVER_LATIN_RE = re.compile(r"[A-Za-z][A-Za-z\-]{2,}")
ALLOWED_LATIN_WORDS = frozenset(
    """
    DLC AI II III IV V VI VII VIII IX X XI XII NRSVUE NA28 NIV KJV ESV Lux Renata LR
    """.split()
)
SUSPICION_WEIGHTS = {
    "misaligned": 5,
    "identity_function_word": 4,
    "inconsistent_minority": 3,
    "leftover_latin": 3,
    "number_mismatch": 3,
    "official_shorter": 3,
    "very_short": 1,
}


FORMAT_BLOCK_RE = re.compile(r"#[A-Za-z0-9_]+.*?#!", re.DOTALL)


def leftover_latin_words(text: str) -> list[str]:
    """Latin words left in a Chinese translation.

    Ignores parenthetical glosses like "（English）" and styled blocks like
    "#S GRADUS#!" or grammar helpers like "#D she/he/it#!".
    """
    stripped = PAREN_RE.sub(" ", FORMAT_BLOCK_RE.sub(" ", text or ""))
    stripped = TOKEN_RE.sub(" ", stripped)
    return [w for w in LEFTOVER_LATIN_RE.findall(stripped) if w not in ALLOWED_LATIN_WORDS]


def digit_counter(text: str) -> Counter[str]:
    return Counter(re.findall(r"\d+", TOKEN_RE.sub(" ", (text or "").replace("\\n", " "))))


def compute_suspicion(
    rows: list[dict[str, Any]], reference: ReferenceIndex | None, audit: dict[str, Any]
) -> list[dict[str, Any]]:
    """Rank natural-language success rows by cheap local suspicion signals (no API)."""
    misaligned = {(r["file_path"], r["key"]) for r in audit["misaligned"]}
    minority = {(r["file_path"], r["key"]) for r in audit["minority"]}
    identity_fw = {(r["file_path"], r["key"]) for r in audit["identity_function_word"]}
    ranked: list[dict[str, Any]] = []
    for row in rows:
        if row["status"] != "success" or not has_natural_language(row["source_text"]):
            continue
        ident = (row["file_path"], row["key"])
        translation = row["translated_text"] or ""
        reasons: list[str] = []
        if ident in misaligned:
            reasons.append("misaligned")
        if ident in identity_fw:
            reasons.append("identity_function_word")
        if ident in minority:
            reasons.append("inconsistent_minority")
        if CJK_RE.search(translation) and leftover_latin_words(translation):
            reasons.append("leftover_latin")
        if digit_counter(row["source_text"]) != digit_counter(translation):
            reasons.append("number_mismatch")
        cleaned_source = clean_text(row["source_text"])
        cleaned_translation = clean_text(translation)
        if reference is not None:
            key = row["key"]
            official = reference.cn.get(key)
            en_value = reference.en.get(key)
            if (
                official is not None
                and en_value is not None
                and normalize_source(en_value) == normalize_source(row["source_text"])
                and translation.strip() != official.strip()
                and len(cleaned_source) > 30
            ):
                official_clean = clean_text(official)
                similarity = difflib.SequenceMatcher(None, cleaned_translation, official_clean).ratio()
                if len(cleaned_translation) < len(official_clean) * 0.6 and similarity < 0.25:
                    reasons.append("official_shorter")
        if len(cleaned_source) >= 30 and len(cleaned_translation) <= max(4, int(len(cleaned_source) * 0.22)):
            reasons.append("very_short")
        if not reasons:
            continue
        score = sum(SUSPICION_WEIGHTS[name] for name in reasons)
        ranked.append(
            {
                **row,
                "suspicion_score": score,
                "reasons": ";".join(reasons),
            }
        )
    ranked.sort(key=lambda r: (-r["suspicion_score"], len(r["source_text"]), r["file_path"], r["key"]))
    return ranked


SUSPICION_FIELDS = [
    "file_path",
    "key",
    "source_text",
    "translated_text",
    "status",
    "suspicion_score",
    "reasons",
]


def write_suspicion_csv(path: Path, items: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=SUSPICION_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for item in items:
            writer.writerow(item)


ISSUE_TAGS = [
    "mistranslation",
    "omission",
    "addition",
    "untranslated",
    "token_broken",
    "term",
    "awkward",
    "none",
]

DETECT_SYSTEM_INSTRUCTION = """You are a strict Simplified Chinese localization QA reviewer for a Crusader Kings III mod.
For each item compare English `source` with Chinese `translation` for the given `key` and `file`. `official_cn`, when present, is the official CK3 Simplified Chinese value for the same key and source.
Do not penalize harmless wording/stylistic differences. Do penalize wrong meaning, omission, added meaning, untranslated text, broken CK3 tokens ($...$, [...], #...#, #!, @...!), wrong names/terms, or nonsensical Chinese.
Return a JSON array with one object per input id: {"id": "<id>", "score": 1-5, "issues": [tags]}.
score: 5 = accurate and complete, 4 = mostly fine, 3 = minor real issue, 2 = significant issue, 1 = wrong/untranslated.
Allowed issue tags: mistranslation, omission, addition, untranslated, token_broken, term, awkward, none.
Do not include corrected text in this step. No markdown, no explanations."""

FIX_SYSTEM_INSTRUCTION = """You are a senior Simplified Chinese localization editor for a Crusader Kings III mod.
Each item was flagged by QA (`score`, `issues`). Give a corrected Simplified Chinese translation of `source` for this `key` and `file`, or "" if the current translation is already acceptable.
Use `official_cn` when present and consistent with `source`. Preserve CK3 tokens exactly ($...$, [...], #...#, #!, @...!) and escaped \\n. Keep proper nouns consistent. Do not add explanations.
Return a JSON array with one object per input id: {"id": "<id>", "corrected": "<translation or empty string>"}. No markdown, no explanations."""


def clean_text(text: str) -> str:
    return TOKEN_RE.sub(" ", (text or "").replace("\\n", " ")).strip()


def has_natural_language(source: str) -> bool:
    return bool(re.search(r"[A-Za-z]", clean_text(source)))


def normalize_source(text: str) -> str:
    return (text or "").strip().casefold()


def load_rows(db_path: Path) -> list[dict[str, Any]]:
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT file_path, key, source_text, translated_text, status FROM translations"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def offline_audit(rows: list[dict[str, Any]], reference: ReferenceIndex | None) -> dict[str, Any]:
    success = [r for r in rows if r["status"] == "success" and has_natural_language(r["source_text"])]
    cjk = [r for r in success if CJK_RE.search(r["translated_text"] or "")]

    identity = [r for r in success if (r["translated_text"] or "") == r["source_text"]]
    identity_fw = [r for r in identity if FUNCTION_WORD_RE.search(clean_text(r["source_text"]))]
    leftover = [r for r in cjk if FUNCTION_WORD_RE.search(clean_text(r["translated_text"]))]

    misaligned: list[dict[str, Any]] = []
    too_short = 0
    for r in cjk:
        source_len = len(clean_text(r["source_text"]))
        translation = r["translated_text"] or ""
        translation_len = len(clean_text(translation))
        if source_len >= 15 and translation_len <= max(2, int(source_len * 0.25)):
            too_short += 1
        if (
            source_len >= 6
            and translation_len >= max(source_len * 1.8, source_len + 10)
            and "(" not in translation
            and "（" not in translation
        ):
            misaligned.append(
                {**r, "source_len": source_len, "translation_len": translation_len}
            )

    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in cjk:
        groups[r["source_text"]].append(r)
    inconsistent_types = 0
    inconsistent_rows = 0
    minority: list[dict[str, Any]] = []
    for source, group in groups.items():
        if len(group) < 2:
            continue
        variants = Counter((r["translated_text"] or "").strip() for r in group)
        if len(variants) < 2:
            continue
        inconsistent_types += 1
        inconsistent_rows += len(group)
        majority, majority_count = variants.most_common(1)[0]
        if majority_count < 2:
            continue
        for r in group:
            if (r["translated_text"] or "").strip() != majority:
                minority.append(
                    {
                        **r,
                        "majority_translation": majority,
                        "majority_count": majority_count,
                        "variant_count": len(variants),
                    }
                )

    official_compared = 0
    official_diff = 0
    if reference is not None:
        for r in success:
            key = r["key"]
            if key not in reference.en or key not in reference.cn:
                continue
            if normalize_source(reference.en[key]) != normalize_source(r["source_text"]):
                continue
            official_compared += 1
            if (r["translated_text"] or "").strip() != reference.cn[key].strip():
                official_diff += 1

    return {
        "total_rows": len(rows),
        "success_rows": sum(1 for r in rows if r["status"] == "success"),
        "fallback_rows": sum(1 for r in rows if r["status"] == "fallback"),
        "natural_success_rows": len(success),
        "cjk_success_rows": len(cjk),
        "identity_rows": len(identity),
        "identity_function_word_rows": len(identity_fw),
        "leftover_english_rows": len(leftover),
        "too_short_low_priority_rows": too_short,
        "misaligned_rows": len(misaligned),
        "inconsistent_source_types": inconsistent_types,
        "inconsistent_rows": inconsistent_rows,
        "inconsistent_minority_rows": len(minority),
        "official_compared_rows": official_compared,
        "official_diff_rows": official_diff,
        "misaligned": misaligned,
        "minority": minority,
        "identity": identity,
        "identity_function_word": identity_fw,
        "leftover": leftover,
    }


CSV_FIELDS = [
    "file_path",
    "key",
    "source_text",
    "translated_text",
    "status",
    "majority_translation",
    "majority_count",
    "variant_count",
    "source_len",
    "translation_len",
]


def write_csv(path: Path, items: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for item in items:
            writer.writerow(item)


def md_cell(text: str, limit: int = 70) -> str:
    return "`" + (text or "").replace("|", "\\|").replace("\n", "\\n").replace("`", "'")[:limit] + "`"


def write_report(output_dir: Path, db_path: Path, audit: dict[str, Any]) -> None:
    lines: list[str] = []
    add = lines.append
    add("# 现有翻译质量审计报告（离线信号）")
    add("")
    add(f"- 生成时间（UTC）：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}")
    add(f"- 数据库：`{db_path}`（只读）")
    add("- 这些是**线索清单**，不是最终判定；每条是否真的错需要抽样或人工确认。")
    add("")
    add("## 1. 总览")
    add("")
    add("| 指标 | 数值 | 说明 |")
    add("| --- | ---: | --- |")
    add(f"| translations 总行数 | {audit['total_rows']} | |")
    add(f"| success / fallback | {audit['success_rows']} / {audit['fallback_rows']} | fallback 在输出里是英文原文 |")
    add(f"| success 且有自然语言的行 | {audit['natural_success_rows']} | 排除空串/纯占位符 |")
    add(f"| 其中译文含中文的行 | {audit['cjk_success_rows']} | |")
    add(f"| 译文 = 英文原文（identity） | {audit['identity_rows']} | 绝大多数是人名/地名/罗马数字，见下 |")
    add(f"| 其中含英文功能词（更可疑） | {audit['identity_function_word_rows']} | 多为家族名拼写，少量可疑 |")
    add(f"| 中文译文里残留英文功能词 | {audit['leftover_english_rows']} | 多数是“中文（English）”双语注释，可接受 |")
    add(f"| 译文明显过长且无括号注释（疑似串行/错位） | {audit['misaligned_rows']} | **高优先级**，见 2.1 |")
    add(f"| 同原文多种译文（不一致） | {audit['inconsistent_source_types']} 种原文 / {audit['inconsistent_rows']} 行 | 其中非主流变体 {audit['inconsistent_minority_rows']} 行，见 2.2 |")
    add(f"| 与官方简中同名同源但译文不同 | {audit['official_diff_rows']} / {audit['official_compared_rows']} 行 | 主要是风格差异，**不要自动替换**，见 2.3 |")
    add(f"| 译文过短（成语式意译居多，低优先级） | {audit['too_short_low_priority_rows']} | 抽样看多数是合法简译 |")
    add("")
    add("## 2. 各信号的解读与建议")
    add("")
    add("### 2.1 疑似错位/串行译文（高优先级）")
    add("")
    add("条件：去 token 后译文长度 ≥ max(1.8×原文, 原文+10) 且不含括号注释。")
    add("")
    add("| key | 原文 | 译文 |")
    add("| --- | --- | --- |")
    for item in audit["misaligned"][:30]:
        add(f"| {md_cell(item['key'], 46)} | {md_cell(item['source_text'], 40)} | {md_cell(item['translated_text'], 60)} |")
    add("")
    add("建议：这些行人工确认后直接按 key 重译或手改（数量很少）。")
    add("")
    add("### 2.2 同原文不一致（可批量归一化）")
    add("")
    add("同一 `source_text` 在多个 key 下出现不同译文（取每行去首尾空白后比较）。")
    add(f"非主流变体行（多数译法出现 ≥2 次时其余行）：{audit['inconsistent_minority_rows']} 行。")
    add("")
    add("建议：先看 `inconsistent_minority_rows.csv`；同义词差异（组建它/创建它/成立它）可统一为多数译法，")
    add("若属于一词多义（不同 key 含义不同）则不要统一，转按 key 上下文重译。")
    add("")
    samples: dict[str, Counter[str]] = {}
    for item in audit["minority"]:
        bucket = samples.setdefault(item["source_text"], Counter())
        bucket[(item["translated_text"] or "").strip()] += 1
    add("| 原文 | 非主流译法 | 多数译法 |")
    add("| --- | --- | --- |")
    for source, counter in list(samples.items())[:20]:
        variant = counter.most_common(1)[0][0]
        majority = next(i["majority_translation"] for i in audit["minority"] if i["source_text"] == source)
        add(f"| {md_cell(source, 44)} | {md_cell(variant, 40)} | {md_cell(majority, 40)} |")
    add("")
    add("### 2.3 与官方简中不一致（仅作参考）")
    add("")
    add(
        f"在官方英文与官方简中都有同名 key 且英文原文相同的 {audit['official_compared_rows']} 行中，"
        f"有 {audit['official_diff_rows']} 行与官方简中不同。"
    )
    add("随机抽查显示绝大多数是措辞/风格差异（如“出席/参加”“所有/拥有”），少量是真正的漏译或误译。")
    add("**不要把它当作错误率，也不要批量替换成官方译文**；它适合作为术语表和抽样审核的参考。")
    add("")
    add("## 3. 输出文件")
    add("")
    add("| 文件 | 内容 |")
    add("| --- | --- |")
    add("| `high_suspicion_rows.csv` | 本地启发式打分排序的高嫌疑行（`suspicion_score` + `reasons`），可直接 `--judge-csv ... --judge-limit N` 只评前 N 行 |")
    add("| `all_natural_rows.csv` | 全部有自然语言的 success 行（可直接喂给 `--judge-csv` 做全量评审） |")
    add("| `likely_misaligned.csv` | 2.1 疑似错位译文 |")
    add("| `inconsistent_minority_rows.csv` | 2.2 同原文不一致中的非主流变体行 |")
    add("| `identity_rows.csv` | 译文=原文的行（含是否含功能词） |")
    add("| `leftover_english_rows.csv` | 中文译文里残留英文功能词的行 |")
    add("| `report.json` | 机器可读汇总 |")
    add("")
    (output_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Optional: Gemini sampling judge
# ---------------------------------------------------------------------------


def build_judge_item(
    index: int,
    row: dict[str, Any],
    reference: ReferenceIndex | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": str(index),
        "key": row["key"],
        "file": row["file_path"],
        "source": row["source_text"],
        "translation": row["translated_text"],
    }
    if reference is not None:
        key = row["key"]
        official = reference.cn.get(key)
        en_value = reference.en.get(key)
        if (
            official is not None
            and en_value is not None
            and normalize_source(en_value) == normalize_source(row["source_text"])
        ):
            item["official_cn"] = official
    return item


def _call_gemini_json(
    client: Any, model: str, payload: str, system_instruction: str, schema: dict[str, Any]
) -> tuple[str, int, int]:
    response = client.models.generate_content(
        model=model,
        contents=payload,
        config={
            "system_instruction": system_instruction,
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


def call_detect(client: Any, model: str, payload: str) -> tuple[str, int, int]:
    schema = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "score": {"type": "integer"},
                "issues": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["id", "score", "issues"],
        },
    }
    return _call_gemini_json(client, model, payload, DETECT_SYSTEM_INSTRUCTION, schema)


def call_fix(client: Any, model: str, payload: str) -> tuple[str, int, int]:
    schema = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "corrected": {"type": "string"}},
            "required": ["id", "corrected"],
        },
    }
    return _call_gemini_json(client, model, payload, FIX_SYSTEM_INSTRUCTION, schema)


def percentile(values: list[float], pct: float) -> float:
    """Linear-interpolated percentile (pct in 0..100); 0.0 for an empty list."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (len(ordered) - 1) * pct / 100.0
    lower = int(math.floor(rank))
    upper = int(math.ceil(rank))
    if lower == upper:
        return float(ordered[lower])
    return float(ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower))


def print_stats_footer(stats: dict[str, Any], width: int = 72) -> None:
    """Print the audit stats as a bordered table at the very bottom, under dashes."""

    def fmt(key: str, value: Any) -> str:
        if key in ("error_rate_pct", "severe_rate_pct", "flagged_rate_pct"):
            return f"{value:g}%"
        if key == "request_error_rate_pct":
            return f"{value:g}%"
        if key in ("latency_ms_p50", "latency_ms_p95", "latency_ms_p99", "latency_ms_max"):
            return f"{value:.1f} ms"
        if key == "elapsed_s":
            return f"{value:.2f} s"
        if key == "cost_usd":
            return f"${value:.4f}"
        if key == "tokens_in":
            return f"{int(value):,}"
        if key == "tokens_out":
            return f"{int(value):,}"
        return str(value)

    rows: list[tuple[str, str]] = []
    model = stats.get("model")
    if model is not None:
        rows.append(("model", str(model)))
    if "judged" in stats:
        judged = str(stats["judged"])
        if "reused" in stats:
            judged += f"  (reused {stats['reused']})"
        rows.append(("judged", judged))
    if "requests" in stats:
        req = str(stats["requests"])
        if "request_errors" in stats:
            req += (
                f"  (errors {stats['request_errors']}, "
                f"{fmt('request_error_rate_pct', stats.get('request_error_rate_pct', 0))})"
            )
        rows.append(("requests", req))
    if "error_rate_pct" in stats:
        rows.append(("error_rate (score<=3)", fmt("error_rate_pct", stats["error_rate_pct"])))
    if "severe_rate_pct" in stats:
        rows.append(("severe_rate (score<=2)", fmt("severe_rate_pct", stats["severe_rate_pct"])))
    if "flagged_rate_pct" in stats:
        rows.append(("flagged_rate", fmt("flagged_rate_pct", stats["flagged_rate_pct"])))
    latency_parts = []
    for label, key in (("p50", "latency_ms_p50"), ("p95", "latency_ms_p95"), ("p99", "latency_ms_p99"), ("max", "latency_ms_max")):
        if key in stats:
            latency_parts.append(f"{label} {fmt(key, stats[key])}")
    if latency_parts:
        rows.append(("latency", ", ".join(latency_parts)))
    if "elapsed_s" in stats:
        rows.append(("elapsed", fmt("elapsed_s", stats["elapsed_s"])))
    if "tokens_in" in stats or "tokens_out" in stats:
        rows.append(
            (
                "tokens",
                f"in {fmt('tokens_in', stats.get('tokens_in', 0))}, out {fmt('tokens_out', stats.get('tokens_out', 0))}",
            )
        )
    if "cost_usd" in stats:
        rows.append(("cost", fmt("cost_usd", stats["cost_usd"])))

    label_width = max([len("metric")] + [len(label) for label, _ in rows])
    value_width = max([len("value")] + [len(value) for _, value in rows])
    border = "+-" + "-" * label_width + "-+-" + "-" * value_width + "-+"
    print("-" * max(width, len(border)))
    print("AUDIT STATS")
    print(border)
    print(f"| {'metric'.ljust(label_width)} | {'value'.ljust(value_width)} |")
    print(border)
    for label, value in rows:
        print(f"| {label.ljust(label_width)} | {value.ljust(value_width)} |")
    print(border)


def wilson_interval(successes: int, n: int, z: float = 1.96) -> list[float]:
    """95% Wilson score interval for a binomial proportion."""
    if n <= 0:
        return [0.0, 0.0]
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def estimate_judge_cost(
    to_detect: list[dict[str, Any]],
    detect_payloads: list[str],
    pending_fix_rows: list[dict[str, Any]],
    model: str,
    chunk_size: int,
) -> dict[str, Any]:
    pin, pout = job_store.MODEL_PRICING.get(model, job_store.DEFAULT_PRICING)
    detect_chunks = len(detect_payloads)
    detect_in = math.ceil(
        (sum(len(p) for p in detect_payloads) + len(DETECT_SYSTEM_INSTRUCTION) * detect_chunks) / 3
    )
    detect_out = len(to_detect) * DETECT_OUTPUT_TOKENS_PER_ITEM
    est_new_flagged = round(len(to_detect) * EXPECTED_FLAGGED_RATIO)
    fix_est = len(pending_fix_rows) + est_new_flagged
    avg_item_chars = (
        sum(len(p) for p in detect_payloads) / max(len(to_detect), 1) if to_detect else 120.0
    )
    fix_chunks = math.ceil(fix_est / chunk_size) if fix_est else 0
    fix_in = (
        math.ceil(fix_est * (avg_item_chars + 40) / 3 + fix_chunks * len(FIX_SYSTEM_INSTRUCTION) / 3)
        if fix_est
        else 0
    )
    fix_out = fix_est * FIX_OUTPUT_TOKENS_PER_ITEM
    cost = (detect_in + fix_in) * pin / 1_000_000 + (detect_out + fix_out) * pout / 1_000_000
    return {
        "fix_est": fix_est,
        "detect_input_tokens": detect_in,
        "detect_output_tokens": detect_out,
        "fix_input_tokens": fix_in,
        "fix_output_tokens": fix_out,
        "cost_usd": round(cost, 6),
    }


def stale_score_keys(db_path: Path) -> set[tuple[str, str]]:
    """Return entries whose stored AI score belongs to an older translation version."""
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='quality_judgements'"
        ).fetchone()
        if not has_table:
            return set()
        return {
            (str(file_path), str(key))
            for file_path, key in conn.execute(
                "SELECT t.file_path, t.key FROM translations t "
                "JOIN quality_judgements j ON j.file_path = t.file_path AND j.key = t.key "
                "WHERE t.status = 'success' "
                "AND (j.source_text <> t.source_text OR j.translated_text <> t.translated_text)"
            )
        }
    finally:
        conn.close()


def select_judge_rows(
    rows: list[dict[str, Any]],
    *,
    sample: int | None,
    csv_path: Path | None,
    seed: int,
    limit: int | None = None,
    offset: int = 0,
    regrade_keys: set[tuple[str, str]] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    success = [r for r in rows if r["status"] == "success" and has_natural_language(r["source_text"])]
    offset = max(0, offset or 0)
    if regrade_keys is not None:
        selected = [r for r in success if (r["file_path"], r["key"]) in regrade_keys]
        window = selected[offset: offset + limit] if limit is not None else selected[offset:]
        digest = hashlib.sha256()
        for row in window:
            digest.update(
                json.dumps(
                    [row["file_path"], row["key"], row["source_text"], row["translated_text"]],
                    ensure_ascii=False,
                ).encode("utf-8")
            )
        label = f"regrade_changed_{len(window)}_{digest.hexdigest()[:10]}"
        return window, label
    if csv_path is not None:
        by_key = {(r["file_path"], r["key"]): r for r in success}
        ordered: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            for record in csv.DictReader(handle):
                ident = (record.get("file_path", ""), record.get("key", ""))
                if ident in by_key and ident not in seen:
                    seen.add(ident)
                    ordered.append(by_key[ident])
        window = ordered[offset: offset + limit] if limit is not None else ordered[offset:]
        if limit is not None or offset:
            label = f"{csv_path.stem}_{offset + 1}-{offset + len(window)}"
        else:
            label = csv_path.stem
        return window, label
    rng = random.Random(seed)
    selected = rng.sample(success, min(sample or 0, len(success)))
    selected = selected[offset: offset + limit] if limit is not None else selected[offset:]
    label = f"sample{len(selected)}_seed{seed}" + (f"_offset{offset}" if offset else "")
    return selected, label


def row_identity(row: dict[str, Any]) -> tuple[str, str, str]:
    return (row["file_path"], row["key"], row["source_text"])


def is_flagged(score: int, issues: list[str]) -> bool:
    return score <= 3 or any(tag != "none" for tag in issues)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except Exception:
            continue  # tolerate a torn last line after a crash
    return records


def _append_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _write_jsonl_atomic(path: Path, records: list[dict[str, Any]]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _call_with_retry(fn: Any, *args: Any) -> Any:
    """Run fn(*args), retrying transient API failures with backoff."""
    delays = (2, 5, 15)
    last_exc: Exception | None = None
    for attempt in range(len(delays) + 1):
        try:
            return fn(*args)
        except Exception as exc:  # noqa: BLE001 - retry any transport/API error
            last_exc = exc
            if attempt < len(delays):
                time.sleep(delays[attempt])
    assert last_exc is not None
    raise last_exc


def _timed_call(fn: Any, client: Any, model: str, payload: str) -> tuple[str, int, int, float]:
    started = time.perf_counter()
    text, p_tok, o_tok = fn(client, model, payload)
    return text, p_tok, o_tok, round((time.perf_counter() - started) * 1000, 1)


def _run_parallel(
    tasks: list[tuple[Any, str]],
    worker: Any,
    concurrency: int,
    stage: str,
    on_result: Any,
) -> None:
    """Run worker(payload) over tasks with bounded concurrency.

    on_result(task_key, value, exception) is always called from the calling
    thread, so callbacks can update state and append checkpoints safely.
    """
    total = len(tasks)
    if total == 0:
        return
    started = time.perf_counter()
    step = max(1, total // 20)
    done = errors = 0

    def finish(key: Any, value: Any, exc: Exception | None) -> None:
        nonlocal done, errors
        if exc is not None:
            errors += 1
        on_result(key, value, exc)
        done += 1
        if done % step == 0 or done == total:
            print(
                f"  [{stage}] {done}/{total} chunks (errors={errors}, {time.perf_counter() - started:.0f}s)",
                flush=True,
            )

    if concurrency <= 1:
        for key, payload in tasks:
            try:
                finish(key, worker(payload), None)
            except Exception as exc:  # noqa: BLE001
                finish(key, None, exc)
        return
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        pending: dict[Any, Any] = {}
        iterator = iter(tasks)

        def submit_next() -> bool:
            try:
                key, payload = next(iterator)
            except StopIteration:
                return False
            pending[pool.submit(worker, payload)] = key
            return True

        for _ in range(concurrency):
            if not submit_next():
                break
        while pending:
            finished, _ = wait(list(pending), return_when=FIRST_COMPLETED)
            for future in finished:
                key = pending.pop(future)
                try:
                    finish(key, future.result(), None)
                except Exception as exc:  # noqa: BLE001
                    finish(key, None, exc)
                submit_next()


def run_judge(
    args: argparse.Namespace,
    rows: list[dict[str, Any]],
    reference: ReferenceIndex | None = None,
) -> int:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key and not args.dry_run:
        print("Error: GEMINI_API_KEY environment variable is not set.", file=sys.stderr)
        return 2
    regrade_keys = None
    if getattr(args, "regrade_changed", False):
        regrade_keys = stale_score_keys(Path(args.db_path))
    selected, label = select_judge_rows(
        rows,
        sample=args.judge_sample,
        csv_path=Path(args.judge_csv) if args.judge_csv else None,
        seed=args.seed,
        limit=getattr(args, "judge_limit", None),
        offset=getattr(args, "judge_offset", 0) or 0,
        regrade_keys=regrade_keys,
    )
    if not selected:
        if regrade_keys is not None:
            print("No changed rows with stale AI scores to regrade.")
        else:
            print("No rows selected for judging.")
        return 0

    model_slug = args.model.replace("/", "_")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    final_jsonl = args.output_dir / f"judge_{label}_{model_slug}.jsonl"
    final_json = args.output_dir / f"judge_{label}_{model_slug}.json"
    journal = args.output_dir / f"judge_{label}_{model_slug}.journal.jsonl"

    # Resume state: detect events (score+issues) and fix events (corrected),
    # replayed from the append-only journal. Legacy judge_*.jsonl files without
    # a journal are treated as fully complete.
    detections: dict[tuple[str, str, str], dict[str, Any]] = {}
    fixes: dict[tuple[str, str, str], tuple[str, bool]] = {}
    legacy_complete: set[tuple[str, str, str]] = set()
    if not args.no_resume:
        events = _read_jsonl(journal)
        if events:
            for event in events:
                ident = row_identity(event)
                if event.get("type") == "detect":
                    detections[ident] = event
                elif event.get("type") == "fix":
                    fixes[ident] = (
                        str(event.get("corrected", "") or ""),
                        bool(event.get("corrected_valid")),
                    )
        elif final_jsonl.exists():
            for rec in _read_jsonl(final_jsonl):
                ident = row_identity(rec)
                detections[ident] = {
                    "type": "detect",
                    "file_path": rec["file_path"],
                    "key": rec["key"],
                    "source_text": rec["source_text"],
                    "translated_text": rec.get("translated_text", ""),
                    "score": int(rec.get("score", 0) or 0),
                    "issues": list(rec.get("issues", [])),
                }
                fixes[ident] = (str(rec.get("corrected", "") or ""), bool(rec.get("corrected_valid")))
                legacy_complete.add(ident)

    to_detect = [r for r in selected if row_identity(r) not in detections]
    pending_fix_rows: list[dict[str, Any]] = []
    for r in selected:
        ident = row_identity(r)
        if ident in legacy_complete or ident in fixes:
            continue
        det = detections.get(ident)
        if det is not None and is_flagged(int(det.get("score", 0) or 0), list(det.get("issues", []))):
            pending_fix_rows.append(r)
    reused = len(selected) - len(to_detect)

    chunk_size = args.chunk_size
    detect_chunks = [to_detect[i:i + chunk_size] for i in range(0, len(to_detect), chunk_size)]
    detect_tasks = [
        (index, json.dumps([build_judge_item(i, r, reference) for i, r in enumerate(chunk)], ensure_ascii=False))
        for index, chunk in enumerate(detect_chunks)
    ]
    detect_payloads = [payload for _, payload in detect_tasks]
    estimate = estimate_judge_cost(to_detect, detect_payloads, pending_fix_rows, args.model, chunk_size)

    print(
        f"Judge rows: {len(selected)} ({len(selected)} selected), label={label}, model={args.model}, "
        f"two-stage (detect -> fix flagged), concurrency={args.concurrency}, "
        f"chunk_size={chunk_size}, resume={'off' if args.no_resume else 'on'}"
    )
    print(
        f"Resume: {reused} rows already judged, {len(to_detect)} to detect ({len(detect_tasks)} request(s)), "
        f"{len(pending_fix_rows)} flagged rows awaiting fix"
    )
    print(
        f"Estimated this run: detect in~{estimate['detect_input_tokens']} out~{estimate['detect_output_tokens']}; "
        f"fix ~{estimate['fix_est']} flagged in~{estimate['fix_input_tokens']} out~{estimate['fix_output_tokens']}; "
        f"cost~${estimate['cost_usd']:.4f} (limit ${args.max_cost_usd:.2f})"
    )
    if not to_detect and not pending_fix_rows and args.dry_run:
        print("Nothing new to judge (all rows already complete).")
        return 0
    if args.dry_run:
        print("--- sample detect item ---")
        print(json.dumps(build_judge_item(0, to_detect[0], reference), ensure_ascii=False, indent=2))
        print("Dry run requested. Exiting without calling API.")
        return 0
    if args.max_cost_usd > 0 and float(estimate["cost_usd"]) > args.max_cost_usd:
        print(
            f"Error: estimated cost ${estimate['cost_usd']:.4f} exceeds --max-cost-usd ${args.max_cost_usd:.2f}.",
            file=sys.stderr,
        )
        return 3

    from google import genai

    client = None
    if to_detect or pending_fix_rows:
        # gemini-2.5-* rejects system_instruction on the v1 endpoint; v1beta supports it.
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
    prompt_tokens = output_tokens = 0
    missing = chunk_errors = 0
    latencies_ms: list[float] = []
    fix_requests = 0
    run_started = time.perf_counter()

    def on_detect(index: int, value: Any, exc: Exception | None) -> None:
        nonlocal prompt_tokens, output_tokens, missing, chunk_errors
        chunk = detect_chunks[index]
        if exc is not None or value is None:
            chunk_errors += 1
            print(f"Error: detect chunk {index} failed: {exc}", file=sys.stderr)
            return
        text, p_tok, o_tok, latency = value
        prompt_tokens += p_tok
        output_tokens += o_tok
        latencies_ms.append(latency)
        parsed = parse_json_payload(text)
        answers = {
            str(rec.get("id", "")): rec
            for rec in (parsed if isinstance(parsed, list) else [])
            if isinstance(rec, dict)
        }
        events: list[dict[str, Any]] = []
        for i, row in enumerate(chunk):
            answer = answers.get(str(i))
            if answer is None:
                missing += 1
                continue
            score = int(answer.get("score", 0) or 0)
            issues = [str(tag) for tag in answer.get("issues", []) if str(tag) in ISSUE_TAGS]
            event = {
                "type": "detect",
                "file_path": row["file_path"],
                "key": row["key"],
                "source_text": row["source_text"],
                "translated_text": row["translated_text"],
                "score": score,
                "issues": issues,
            }
            events.append(event)
            detections[row_identity(row)] = event
        if events:
            _append_jsonl(journal, events)

    if detect_tasks:
        _run_parallel(
            detect_tasks,
            lambda payload: _call_with_retry(_timed_call, call_detect, client, args.model, payload),
            args.concurrency,
            "detect",
            on_detect,
        )

    # Stage 2: fix every flagged row that has no fix recorded yet.
    pending_fix_rows = []
    for r in selected:
        ident = row_identity(r)
        if ident in legacy_complete or ident in fixes:
            continue
        det = detections.get(ident)
        if det is not None and is_flagged(int(det.get("score", 0) or 0), list(det.get("issues", []))):
            pending_fix_rows.append(r)
    fix_chunks = [pending_fix_rows[i:i + chunk_size] for i in range(0, len(pending_fix_rows), chunk_size)]

    def make_fix_payload(chunk: list[dict[str, Any]]) -> str:
        items = []
        for i, row in enumerate(chunk):
            det = detections[row_identity(row)]
            item = build_judge_item(i, row, reference)
            item["score"] = int(det.get("score", 0) or 0)
            item["issues"] = list(det.get("issues", []))
            items.append(item)
        return json.dumps(items, ensure_ascii=False)

    fix_tasks = [(index, make_fix_payload(chunk)) for index, chunk in enumerate(fix_chunks)]
    fix_requests = len(fix_tasks)

    def on_fix(index: int, value: Any, exc: Exception | None) -> None:
        nonlocal prompt_tokens, output_tokens, missing, chunk_errors
        chunk = fix_chunks[index]
        if exc is not None or value is None:
            chunk_errors += 1
            print(f"Error: fix chunk {index} failed: {exc}", file=sys.stderr)
            return
        text, p_tok, o_tok, latency = value
        prompt_tokens += p_tok
        output_tokens += o_tok
        latencies_ms.append(latency)
        parsed = parse_json_payload(text)
        answers = {
            str(rec.get("id", "")): rec
            for rec in (parsed if isinstance(parsed, list) else [])
            if isinstance(rec, dict)
        }
        events: list[dict[str, Any]] = []
        for i, row in enumerate(chunk):
            answer = answers.get(str(i))
            if answer is None:
                missing += 1
                continue
            corrected = str(answer.get("corrected", "") or "")
            valid = False
            if corrected.strip():
                valid, _ = validate_translation(row["source_text"], corrected)
            event = {
                "type": "fix",
                "file_path": row["file_path"],
                "key": row["key"],
                "source_text": row["source_text"],
                "corrected": corrected,
                "corrected_valid": valid,
            }
            events.append(event)
            fixes[row_identity(row)] = (corrected, valid)
        if events:
            _append_jsonl(journal, events)

    if fix_tasks:
        _run_parallel(
            fix_tasks,
            lambda payload: _call_with_retry(_timed_call, call_fix, client, args.model, payload),
            args.concurrency,
            "fix",
            on_fix,
        )

    judged: list[dict[str, Any]] = []
    for row in selected:
        ident = row_identity(row)
        det = detections.get(ident)
        if det is None:
            continue
        corrected, valid = fixes.get(ident, ("", False))
        judged.append(
            {
                "file_path": row["file_path"],
                "key": row["key"],
                "source_text": row["source_text"],
                "translated_text": det.get("translated_text", row["translated_text"]),
                "score": int(det.get("score", 0) or 0),
                "issues": list(det.get("issues", [])),
                "corrected": corrected,
                "corrected_valid": valid,
            }
        )
    if not judged:
        print(
            f"Error: no rows were judged (chunk_errors={chunk_errors}, missing={missing}). "
            "Existing judgement files were left untouched.",
            file=sys.stderr,
        )
        return 1

    _write_jsonl_atomic(final_jsonl, judged)

    # Cumulative token/cost counters across resumes (same label+model file).
    prev_tokens_in = prev_tokens_out = 0
    prev_cost = 0.0
    if not args.no_resume and final_json.exists():
        try:
            prev = json.loads(final_json.read_text(encoding="utf-8"))
            prev_tokens_in = int(prev.get("prompt_tokens", 0) or 0)
            prev_tokens_out = int(prev.get("output_tokens", 0) or 0)
            prev_cost = float(prev.get("estimated_cost_usd", 0.0) or 0.0)
        except Exception:
            pass
    total_tokens_in = prev_tokens_in + prompt_tokens
    total_tokens_out = prev_tokens_out + output_tokens
    actual_cost = job_store.actual_cost(total_tokens_in, total_tokens_out, args.model) if not args.no_resume else job_store.actual_cost(prompt_tokens, output_tokens, args.model)

    scores = Counter(item["score"] for item in judged)
    issue_counter = Counter(tag for item in judged for tag in item["issues"] if tag != "none")
    n = len(judged)
    low = [item for item in judged if item["score"] <= 3]
    with_issues = [item for item in judged if is_flagged(item["score"], item["issues"])]
    severe = [item for item in judged if item["score"] <= 2]
    corrected_rows = [item for item in judged if item["corrected"].strip()]
    corrected_valid_rows = [item for item in judged if item["corrected_valid"]]
    elapsed_s = round(time.perf_counter() - run_started, 2)
    requests_this_run = len(detect_tasks) + fix_requests
    summary = {
        "label": label,
        "model": args.model,
        "judged": n,
        "selected": len(selected),
        "reused_rows": reused,
        "missing": missing,
        "chunk_errors": chunk_errors,
        "score_distribution": dict(sorted(scores.items())),
        "issue_counts": dict(issue_counter.most_common()),
        "low_score_rows": len(low),
        "low_score_rate": round(len(low) / n, 4) if n else 0.0,
        "low_score_rate_ci95": wilson_interval(len(low), n),
        "flagged_rows": len(with_issues),
        "flagged_rate": round(len(with_issues) / n, 4) if n else 0.0,
        "flagged_rate_ci95": wilson_interval(len(with_issues), n),
        "severe_rows": len(severe),
        "severe_rate": round(len(severe) / n, 4) if n else 0.0,
        "corrected_nonempty": len(corrected_rows),
        "corrected_valid": len(corrected_valid_rows),
        "requests": requests_this_run,
        "request_errors": chunk_errors,
        "request_error_rate": round(chunk_errors / requests_this_run, 4) if requests_this_run else 0.0,
        "latency_ms": {
            "p50": round(percentile(latencies_ms, 50), 1),
            "p95": round(percentile(latencies_ms, 95), 1),
            "p99": round(percentile(latencies_ms, 99), 1),
            "max": round(max(latencies_ms), 1) if latencies_ms else 0.0,
            "mean": round(sum(latencies_ms) / len(latencies_ms), 1) if latencies_ms else 0.0,
        },
        "elapsed_seconds": elapsed_s,
        "prompt_tokens": total_tokens_in,
        "output_tokens": total_tokens_out,
        "estimated_cost_usd": actual_cost,
    }
    _write_json_atomic(final_json, summary)

    try:
        stored = record_judgements(args.db_path, judged, model=args.model)
    except (OSError, sqlite3.Error) as exc:
        print(
            f"Error: judgements saved to files, but writing AI scores to {args.db_path} failed: {exc}",
            file=sys.stderr,
        )
        return 4
    print(f"AI scores written to DB: {stored} row(s) changed in {args.db_path}")

    print(
        f"Judged: {n}/{len(selected)} (missing={missing}, chunk_errors={chunk_errors}); "
        f"score<=3: {len(low)}/{n} = {summary['low_score_rate'] * 100:.1f}% "
        f"(95% CI {summary['low_score_rate_ci95'][0] * 100:.1f}%-{summary['low_score_rate_ci95'][1] * 100:.1f}%); "
        f"flagged (score<=3 or issues): {len(with_issues)}/{n} = {summary['flagged_rate'] * 100:.1f}%"
    )
    print(f"Scores: {dict(sorted(scores.items()))}; issues: {dict(issue_counter.most_common())}")
    print(f"Corrected suggestions: non-empty={len(corrected_rows)}, validator-passed={len(corrected_valid_rows)}")
    print(
        f"Tokens (cumulative): input={total_tokens_in}, output={total_tokens_out}, est. cost=${actual_cost:.4f}; "
        f"this run: {requests_this_run} request(s), {elapsed_s}s"
    )
    print(f"Judgements: {final_jsonl}")
    for item in with_issues[:10]:
        print(f"  [{item['score']}] {item['key']}: {item['issues']} | src={item['source_text'][:40]!r} zh={item['translated_text'][:40]!r}")
    print_stats_footer(
        {
            "model": args.model,
            "judged": f"{n}/{len(selected)}",
            "reused": reused,
            "requests": requests_this_run,
            "request_errors": chunk_errors,
            "request_error_rate_pct": round(summary["request_error_rate"] * 100, 2),
            "error_rate_pct": round(summary["low_score_rate"] * 100, 2),
            "severe_rate_pct": round(summary["severe_rate"] * 100, 2),
            "flagged_rate_pct": round(summary["flagged_rate"] * 100, 2),
            "latency_ms_p50": summary["latency_ms"]["p50"],
            "latency_ms_p95": summary["latency_ms"]["p95"],
            "latency_ms_p99": summary["latency_ms"]["p99"],
            "latency_ms_max": summary["latency_ms"]["max"],
            "elapsed_s": elapsed_s,
            "tokens_in": total_tokens_in,
            "tokens_out": total_tokens_out,
            "cost_usd": actual_cost,
        }
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Quality audit for existing translations. Without --gemini it is offline and free "
            "(local signals only). With --gemini it calls the paid Gemini API to score rows. "
            "AI scores use 1-5 where 5 = accurate/complete (best) and 1 = wrong/untranslated (worst); "
            "error_rate counts score <= 3, severe_rate counts score <= 2."
        ),
    )
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--vanilla-root", type=Path, default=DEFAULT_VANILLA_ROOT)
    parser.add_argument("--no-vanilla", action="store_true")
    parser.add_argument(
        "--gemini",
        action="store_true",
        help="Call Gemini to score selected rows (costs money). Combine with --judge-sample, --judge-csv, or --regrade-changed.",
    )
    parser.add_argument("--judge-sample", type=int, default=None, help="Judge a random sample of N rows with Gemini.")
    parser.add_argument("--judge-csv", default=None, help="Judge rows listed in a candidate CSV (file_path,key columns), in CSV order.")
    parser.add_argument("--judge-limit", type=int, default=None, help="Judge at most N selected rows (e.g. top N of high_suspicion_rows.csv).")
    parser.add_argument("--judge-offset", type=int, default=0, help="Skip the first N selected rows (continue after already judged rows).")
    parser.add_argument(
        "--regrade-changed",
        action="store_true",
        help="Re-score rows whose translation changed since their stored AI score (requires --gemini).",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE)
    parser.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST_USD)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--concurrency", type=int, default=4, help="Parallel API requests for the judge (default 4).")
    parser.add_argument(
        "--no-resume",
        action="store_true",
        help="Ignore journal/existing judge files and re-judge everything (overwrites outputs).",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.regrade_changed and not args.gemini:
        parser.error("--regrade-changed calls the paid Gemini API; add --gemini explicitly.")
    if args.regrade_changed and (args.judge_sample is not None or args.judge_csv is not None):
        parser.error("--regrade-changed cannot be combined with --judge-sample or --judge-csv.")
    if args.gemini and not (args.judge_sample is not None or args.judge_csv is not None or args.regrade_changed):
        parser.error("--gemini requires --judge-sample N, --judge-csv PATH, or --regrade-changed.")

    if not args.db_path.exists():
        print(f"Error: database not found: {args.db_path}", file=sys.stderr)
        return 1
    rows = load_rows(args.db_path)
    reference = None if args.no_vanilla else load_reference_index(args.vanilla_root)

    if args.judge_sample is not None or args.judge_csv is not None or args.regrade_changed:
        return run_judge(args, rows, reference)

    audit = offline_audit(rows, reference)
    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    write_csv(output_dir / "likely_misaligned.csv", audit["misaligned"])
    write_csv(output_dir / "inconsistent_minority_rows.csv", audit["minority"])
    write_csv(output_dir / "identity_rows.csv", audit["identity"])
    write_csv(output_dir / "leftover_english_rows.csv", audit["leftover"])
    write_csv(
        output_dir / "all_natural_rows.csv",
        [r for r in rows if r["status"] == "success" and has_natural_language(r["source_text"])],
    )
    suspicion = compute_suspicion(rows, reference, audit)
    write_suspicion_csv(output_dir / "high_suspicion_rows.csv", suspicion)
    summary = {k: v for k, v in audit.items() if not isinstance(v, list)}
    summary["generated_at"] = datetime.now(timezone.utc).isoformat()
    summary["suspicion_rows"] = len(suspicion)
    summary["suspicion_tiers"] = {
        "score>=6": sum(1 for r in suspicion if r["suspicion_score"] >= 6),
        "score>=4": sum(1 for r in suspicion if r["suspicion_score"] >= 4),
        "total": len(suspicion),
    }
    summary["suspicion_by_reason"] = dict(
        Counter(name for r in suspicion for name in str(r["reasons"]).split(";")).most_common()
    )
    (output_dir / "report.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_report(output_dir, args.db_path, audit)

    print(f"Rows: {audit['total_rows']}; success={audit['success_rows']}, fallback={audit['fallback_rows']}")
    print(
        f"Identity rows: {audit['identity_rows']} (with function words: {audit['identity_function_word_rows']}); "
        f"leftover English function words: {audit['leftover_english_rows']}"
    )
    print(f"Likely misaligned rows: {audit['misaligned_rows']}; too-short low priority: {audit['too_short_low_priority_rows']}")
    print(
        f"Inconsistent sources: {audit['inconsistent_source_types']} types / {audit['inconsistent_rows']} rows; "
        f"minority rows: {audit['inconsistent_minority_rows']}"
    )
    print(f"Official mismatch (informational): {audit['official_diff_rows']} / {audit['official_compared_rows']} rows")
    tiers = summary["suspicion_tiers"]
    print(
        f"Local high-suspicion rows: {tiers['total']} (score>=4: {tiers['score>=4']}, score>=6: {tiers['score>=6']}); "
        f"reasons: {summary['suspicion_by_reason']}"
    )
    print(f"Report: {output_dir / 'report.md'}")
    for name in ("high_suspicion_rows.csv", "likely_misaligned.csv", "inconsistent_minority_rows.csv", "identity_rows.csv", "leftover_english_rows.csv"):
        print(f"CSV:    {output_dir / name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
