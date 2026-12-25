"""Read-only triage of shared source texts in translation_cache.db.

A "shared source" is an English source_text referenced by more than one
(file_path, key) row. Because the pipeline translates unique sources and
writes the result back to every matching row, a shared source whose meaning
depends on context (articles, name particles, homonyms) is a review risk.

Rows already resolved by translation_rules (article blanking, official
reference for structural keys) are counted separately so the suspicious list
only shows what still needs human or contextual review.

This script only reads the database. It buckets shared sources by risk,
cross-checks the official Simplified Chinese localization when available,
and writes report.md / report.json / CSV files to --output-dir.

Usage:
    uv run python cli.py triage-shared
    uv run python cli.py triage-shared --output-dir .scratch/shared_source_triage
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from luxloc.pipeline.batch_translate import TOKEN_PATTERN
from luxloc.core.translation_rules import DEFAULT_VANILLA_ROOT, ReferenceIndex, forced_translation, load_reference_index

DEFAULT_DB_PATH = Path("translation_cache.db")
DEFAULT_OUTPUT_DIR = Path(".scratch/shared_source_triage")

DYNN_PARTICLE_RE = re.compile(r"(?:^|_)dynn(?:pat|p)_")
SINGLE_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'\-]{0,15}")

# Buckets in reporting order. tier 1/2 buckets are the "suspicious" set.
BUCKETS: list[tuple[str, str, str]] = [
    ("article_fragment", "冠词/标题拼接碎片（key 以 _article 结尾）", "规则：改为 $articleblank_article$ 或参考官方简中同名 key"),
    ("name_particle", "人名粒子碎片（dynnpat_ / dynnp_ 前缀/后缀）", "按 key 上下文重译或参考官方简中；需统一译法"),
    ("whitespace_fragment", "带首尾空格的拼接碎片", "人工确认是否保留空格/按上下文重译"),
    ("affix_key", "词缀 / 文化语言类 key（_prefix、_suffix、_postfix）", "核对一词多义（如文化名 vs 语言名 vs 地名）；参考官方简中同名 key"),
    ("function_word_homonym", "常见功能词/代词（易与专名同形）", "核对每个 key 的语境，不能按原文统一翻"),
    ("short_single_word", "其他短单词（同形多义风险，低优先级）", "抽查；多数普通词汇可共用译文"),
    ("other_phrase", "短语/整句/含占位符文本", "按原文级重译即可，关注不一致项"),
    ("no_natural_language", "空串/纯占位符/无自然语言", "无需处理（流水线已跳过）"),
]
SUSPICIOUS_BUCKETS = [name for name, _, _ in BUCKETS[:5]]
BUCKET_ORDER = {name: i for i, (name, _, _) in enumerate(BUCKETS)}

# Common English function words and pronouns that collide with proper nouns
# (house names, place names) in CK3 localization.
COMMON_WORDS = frozenset(
    """
    a an the and or but nor so yet for of to in on at by with from as into onto
    over under about after before between through during without within against
    among per via is are was were be been being am do does did done have has had
    will would shall should can could may might must not no yes i you he she it
    we they me him her us them my your his its our their mine yours hers ours
    theirs this that these those who whom whose which what where when why how
    all any both each few more most other some such only own same than then too
    very just also here there now up down out off again once if because while
    until unless though although whether one two three first second new old
    """.split()
)


def has_natural_language(source: str) -> bool:
    """True when source has letters outside CK3 tokens and escaped newlines."""
    stripped = TOKEN_PATTERN.sub("", source).replace("\\n", " ")
    return bool(re.search(r"[A-Za-z]", stripped))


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


def logged_keys(db_path: Path) -> set[tuple[str, str, str]]:
    """Rows already retranslated by retranslate_unresolved_shared_sources.py."""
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


def classify(source: str, entries: list[dict[str, Any]]) -> str:
    if not has_natural_language(source):
        return "no_natural_language"
    keys = [entry["key"] for entry in entries]
    if any(key.endswith("_article") for key in keys):
        return "article_fragment"
    if any(DYNN_PARTICLE_RE.search(key) for key in keys):
        return "name_particle"
    if source != source.strip() and len(source.strip()) <= 40:
        return "whitespace_fragment"
    if any(key.endswith(("_prefix", "_suffix", "_postfix")) for key in keys) and len(source.strip()) <= 40:
        return "affix_key"
    word = source.strip().lower()
    if SINGLE_WORD_RE.fullmatch(word) and word in COMMON_WORDS:
        return "function_word_homonym"
    if SINGLE_WORD_RE.fullmatch(source):
        return "short_single_word"
    return "other_phrase"


def build_records(
    shared: dict[str, list[dict[str, Any]]],
    reference: ReferenceIndex | None,
    logged: set[tuple[str, str, str]] | None = None,
) -> list[dict[str, Any]]:
    official_cn = reference.cn if reference else {}
    logged = logged or set()
    records: list[dict[str, Any]] = []
    for source, entries in shared.items():
        bucket = classify(source, entries)
        natural = bucket != "no_natural_language"
        source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()

        unfixed: list[dict[str, Any]] = []
        rule_fixed_rows = 0
        retranslated_rows = 0
        for entry in entries:
            forced = forced_translation(entry["key"], source, reference)
            if forced is not None and entry["status"] == "success" and (entry["translated_text"] or "") == forced:
                rule_fixed_rows += 1
            elif (entry["file_path"], entry["key"], source_hash) in logged:
                retranslated_rows += 1
            else:
                unfixed.append(entry)

        translations: list[str] = []
        for entry in unfixed:
            text = entry["translated_text"] or ""
            if text not in translations:
                translations.append(text)

        vanilla_rows = 0
        vanilla_diff_rows = 0
        sample_vanilla = ""
        for entry in entries:
            official = official_cn.get(entry["key"])
            if official is None:
                continue
            vanilla_rows += 1
            if (entry["translated_text"] or "").strip() != official.strip() and entry in unfixed:
                vanilla_diff_rows += 1
                if not sample_vanilla:
                    sample_vanilla = f"{entry['key']}={official}"
            elif not sample_vanilla and entry in unfixed:
                sample_vanilla = f"{entry['key']}={official} (match)"
            elif not sample_vanilla and rule_fixed_rows:
                sample_vanilla = f"{entry['key']}={official} (rule-fixed)"

        untranslated_rows = sum(
            1 for entry in unfixed
            if natural and entry["status"] == "success" and (entry["translated_text"] or "") == source
        )
        sorted_unfixed = sorted(unfixed, key=lambda e: (e["file_path"], e["key"]))
        records.append(
            {
                "bucket": bucket,
                "source_text": source,
                "rows": len(entries),
                "rule_fixed_rows": rule_fixed_rows,
                "retranslated_rows": retranslated_rows,
                "actionable_rows": len(unfixed),
                "inconsistent": len(translations) > 1,
                "distinct_translations": len(translations),
                "untranslated_rows": untranslated_rows,
                "vanilla_cn_rows": vanilla_rows,
                "vanilla_cn_diff_rows": vanilla_diff_rows,
                "sample_translations": " | ".join(t[:80] for t in translations[:3]),
                "sample_keys": " ; ".join(
                    f"{e['key']}={e['translated_text']}"[:160] for e in sorted_unfixed[:3]
                ),
                "sample_vanilla": sample_vanilla,
                "keys": sorted_unfixed,
            }
        )
    records.sort(key=lambda r: (BUCKET_ORDER[r["bucket"]], -r["actionable_rows"], -r["rows"], r["source_text"]))
    return records


CSV_FIELDS = [
    "bucket",
    "source_text",
    "rows",
    "rule_fixed_rows",
    "retranslated_rows",
    "actionable_rows",
    "distinct_translations",
    "inconsistent",
    "untranslated_rows",
    "vanilla_cn_rows",
    "vanilla_cn_diff_rows",
    "sample_translations",
    "sample_keys",
    "sample_vanilla",
]


def write_csv(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for record in records:
            writer.writerow(record)


def md_code(text: str) -> str:
    return "`" + text.replace("|", "\\|").replace("\n", "\\n").replace("`", "'")[:100] + "`"


def write_report(
    output_dir: Path,
    db_path: Path,
    vanilla_root: Path,
    reference_loaded: bool,
    reference_key_count: int,
    total_rows: int,
    unique_sources: int,
    shared_types: int,
    shared_rows: int,
    records: list[dict[str, Any]],
) -> None:
    lines: list[str] = []
    add = lines.append
    add("# 可疑共享原文筛查报告")
    add("")
    add(f"- 生成时间（UTC）：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}")
    add(f"- 数据库：`{db_path}`（只读打开，未做任何写入）")
    if reference_loaded:
        add(f"- 官方简中参考：`{vanilla_root}`（{reference_key_count} 个 key）；`translation_rules.py` 规则已计入")
    else:
        add(f"- 官方简中参考：未找到 `{vanilla_root}`，规则与 vanilla 列均未启用")
    add("")

    add("## 1. 总览")
    add("")
    add("| 指标 | 数值 |")
    add("| --- | ---: |")
    add(f"| 记录总数（translations 行数） | {total_rows} |")
    add(f"| 唯一原文数 | {unique_sources} |")
    add(f"| 共享原文种数（被 ≥2 个 key 引用） | {shared_types} |")
    add(f"| 共享原文覆盖的行数 | {shared_rows}（{shared_rows / total_rows * 100:.1f}%） |")
    add(f"| 仅出现一次的原文覆盖的行数 | {total_rows - shared_rows} |")
    add("")

    natural_records = [r for r in records if r["bucket"] != "no_natural_language"]
    suspicious = [r for r in records if r["bucket"] in SUSPICIOUS_BUCKETS and r["actionable_rows"] > 0]
    inconsistent = [r for r in natural_records if r["inconsistent"]]
    untranslated = [r for r in natural_records if r["untranslated_rows"] > 0]
    vanilla_any = [r for r in natural_records if r["vanilla_cn_rows"] > 0]
    vanilla_diff = [r for r in natural_records if r["vanilla_cn_diff_rows"] > 0]
    rule_fixed_total = sum(r["rule_fixed_rows"] for r in records)
    retranslated_total = sum(r["retranslated_rows"] for r in records)

    add("## 2. 风险分层（规则与重译处理后）")
    add("")
    add("| 分层 | 原文种数 | 总行数 | 规则已处理行 | 重译已处理行 | 剩余待处理行 | 剩余中多种译文种数 | 剩余中与官方不一致行 |")
    add("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name, label, _ in BUCKETS:
        bucket_records = [r for r in records if r["bucket"] == name]
        add(
            f"| `{name}` {label} | {len(bucket_records)} | {sum(r['rows'] for r in bucket_records)} "
            f"| {sum(r['rule_fixed_rows'] for r in bucket_records)} "
            f"| {sum(r['retranslated_rows'] for r in bucket_records)} "
            f"| {sum(r['actionable_rows'] for r in bucket_records)} "
            f"| {sum(1 for r in bucket_records if r['inconsistent'])} 种 "
            f"| {sum(r['vanilla_cn_diff_rows'] for r in bucket_records)} |"
        )
    add("")
    add(f"- **规则层已处理**（`apply-rules`）：{rule_fixed_total} 行；**上下文重译已处理**（`retranslate-unresolved-shared`，见 `retranslation_log`）：{retranslated_total} 行；均已从上表“剩余待处理”中扣除。")
    add(f"- **高优先级可疑（前 5 类，剩余）**：{len(suspicious)} 种原文，{sum(r['actionable_rows'] for r in suspicious)} 行。")
    add(f"- 共享原文中同一原文存在多种译文的：{len(inconsistent)} 种，{sum(r['actionable_rows'] for r in inconsistent)} 行。")
    add(f"- 共享原文中存在“success 但译文=英文原文”的未翻译行：{len(untranslated)} 种，{sum(r['untranslated_rows'] for r in untranslated)} 行。")
    if reference_loaded:
        add(f"- 共享原文中 key 能在官方简中找到的：{len(vanilla_any)} 种，{sum(r['vanilla_cn_rows'] for r in vanilla_any)} 行；"
            f"其中剩余译文与官方不一致的：{len(vanilla_diff)} 种，{sum(r['vanilla_cn_diff_rows'] for r in vanilla_diff)} 行。")
    add("")

    add("## 3. 高优先级可疑清单（规则与重译处理后剩余）")
    add("")
    for name in SUSPICIOUS_BUCKETS:
        label, action = next((l, a) for n, l, a in BUCKETS if n == name)
        bucket_records = [r for r in records if r["bucket"] == name]
        pending = [r for r in bucket_records if r["actionable_rows"] > 0]
        if not bucket_records:
            continue
        add(f"### `{name}` — {label}")
        add("")
        add(f"建议处理：{action}")
        add("")
        add(
            f"该层共 {len(bucket_records)} 种原文 / {sum(r['rows'] for r in bucket_records)} 行；"
            f"规则已处理 {sum(r['rule_fixed_rows'] for r in bucket_records)} 行；"
            f"重译已处理 {sum(r['retranslated_rows'] for r in bucket_records)} 行；"
            f"剩余 {len(pending)} 种 / {sum(r['actionable_rows'] for r in pending)} 行待处理。"
        )
        add("")
        if not pending:
            add("（无剩余待处理项。）")
            add("")
            continue
        add("| 原文 | 剩余行数 | 规则已处理 | 重译已处理 | 剩余译文种数 | 示例译文 | 示例 key | 官方简中对照 |")
        add("| --- | ---: | ---: | ---: | ---: | --- | --- | --- |")
        for record in pending[:30]:
            add(
                f"| {md_code(record['source_text'])} | {record['actionable_rows']} | {record['rule_fixed_rows']} "
                f"| {record['retranslated_rows']} "
                f"| {record['distinct_translations']} | {md_code(record['sample_translations'])} "
                f"| {md_code(record['sample_keys'])} "
                f"| {md_code(record['sample_vanilla']) if record['sample_vanilla'] else '—'} |"
            )
        if len(pending) > 30:
            add(f"\n（仅展示前 30 条，共 {len(pending)} 条，完整清单见 CSV。）")
        add("")

    add("## 4. 低优先级 / 其他观察")
    add("")
    for name in ("short_single_word", "other_phrase"):
        bucket_records = [r for r in records if r["bucket"] == name]
        top = [r for r in bucket_records if r["actionable_rows"] > 0][:15]
        add(
            f"### `{name}`（{len(bucket_records)} 种原文，{sum(r['rows'] for r in bucket_records)} 行，"
            f"剩余 {sum(r['actionable_rows'] for r in bucket_records)} 行）"
        )
        add("")
        add("| 原文 | 剩余行数 | 剩余译文种数 | 示例译文 | 官方简中不一致行数 |")
        add("| --- | ---: | ---: | --- | ---: |")
        for record in top:
            add(
                f"| {md_code(record['source_text'])} | {record['actionable_rows']} | {record['distinct_translations']} "
                f"| {md_code(record['sample_translations'])} | {record['vanilla_cn_diff_rows']} |"
            )
        add("")

    add("## 5. 输出文件")
    add("")
    add("| 文件 | 内容 |")
    add("| --- | --- |")
    add("| `suspicious_shared_sources.csv` | 高优先级可疑清单（前 5 类，规则处理后仍有剩余行的条目，含 key/译文示例） |")
    add("| `all_shared_sources.csv` | 全部共享原文（22k 行），带 bucket、规则处理行数与标记，可自行筛选 |")
    add("| `report.json` | 机器可读的汇总、分层统计与高优先级条目 |")
    add("| `report.md` | 本报告 |")
    add("")

    (output_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Triage shared source texts in translation_cache.db (read-only).")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--vanilla-root", type=Path, default=DEFAULT_VANILLA_ROOT)
    parser.add_argument("--no-vanilla", action="store_true", help="Skip the official localization cross-check.")
    args = parser.parse_args()

    if not args.db_path.exists():
        print(f"Error: database not found: {args.db_path}", file=sys.stderr)
        return 1

    rows = load_rows(args.db_path)
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[row["source_text"]].append(row)
    shared = {source: entries for source, entries in groups.items() if len(entries) > 1}

    reference = None if args.no_vanilla else load_reference_index(args.vanilla_root)
    logged = logged_keys(args.db_path)
    records = build_records(shared, reference, logged)

    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    suspicious = [r for r in records if r["bucket"] in SUSPICIOUS_BUCKETS and r["actionable_rows"] > 0]
    write_csv(output_dir / "suspicious_shared_sources.csv", suspicious)
    write_csv(output_dir / "all_shared_sources.csv", records)

    def public(record: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in record.items() if key != "keys"}

    natural_records = [r for r in records if r["bucket"] != "no_natural_language"]
    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "db_path": str(args.db_path),
        "vanilla_root": str(args.vanilla_root) if reference else None,
        "vanilla_reference_loaded": reference is not None,
        "vanilla_cn_key_count": len(reference.cn) if reference else 0,
        "total_rows": len(rows),
        "unique_sources": len(groups),
        "shared_source_types": len(shared),
        "shared_rows": sum(len(v) for v in shared.values()),
        "buckets": {
            name: {
                "label": label,
                "action": action,
                "types": sum(1 for r in records if r["bucket"] == name),
                "rows": sum(r["rows"] for r in records if r["bucket"] == name),
                "rule_fixed_rows": sum(r["rule_fixed_rows"] for r in records if r["bucket"] == name),
                "retranslated_rows": sum(r["retranslated_rows"] for r in records if r["bucket"] == name),
                "actionable_rows": sum(r["actionable_rows"] for r in records if r["bucket"] == name),
            }
            for name, label, action in BUCKETS
        },
        "suspicious_types": len(suspicious),
        "suspicious_rows": sum(r["actionable_rows"] for r in suspicious),
        "rule_fixed_rows": sum(r["rule_fixed_rows"] for r in records),
        "retranslated_rows": sum(r["retranslated_rows"] for r in records),
        "inconsistent_types": sum(1 for r in natural_records if r["inconsistent"]),
        "inconsistent_rows": sum(r["actionable_rows"] for r in natural_records if r["inconsistent"]),
        "untranslated_types": sum(1 for r in natural_records if r["untranslated_rows"] > 0),
        "untranslated_rows": sum(r["untranslated_rows"] for r in natural_records),
        "vanilla_diff_types": sum(1 for r in natural_records if r["vanilla_cn_diff_rows"] > 0),
        "vanilla_diff_rows": sum(r["vanilla_cn_diff_rows"] for r in natural_records),
        "suspicious": [public(r) for r in suspicious],
    }
    (output_dir / "report.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    write_report(
        output_dir=output_dir,
        db_path=args.db_path,
        vanilla_root=args.vanilla_root,
        reference_loaded=reference is not None,
        reference_key_count=len(reference.cn) if reference else 0,
        total_rows=len(rows),
        unique_sources=len(groups),
        shared_types=len(shared),
        shared_rows=sum(len(v) for v in shared.values()),
        records=records,
    )

    print(f"Loaded {len(rows)} rows, {len(groups)} unique sources, {len(shared)} shared source types.")
    print(f"Official reference loaded: {reference is not None}")
    for name, label, _ in BUCKETS:
        bucket = summary["buckets"][name]
        print(
            f"  {name:24} types={bucket['types']:6} rows={bucket['rows']:6} "
            f"rule_fixed={bucket['rule_fixed_rows']:5} retranslated={bucket['retranslated_rows']:5} "
            f"remaining={bucket['actionable_rows']:6}"
        )
    print(
        f"Rule-fixed rows: {summary['rule_fixed_rows']}; retranslated rows: {summary['retranslated_rows']}; "
        f"remaining suspicious (top 5 buckets): {summary['suspicious_types']} types, {summary['suspicious_rows']} rows"
    )
    print(
        f"Remaining inconsistent: {summary['inconsistent_types']} types, {summary['inconsistent_rows']} rows; "
        f"untranslated identity: {summary['untranslated_types']} types, {summary['untranslated_rows']} rows; "
        f"vanilla CN differs: {summary['vanilla_diff_types']} types, {summary['vanilla_diff_rows']} rows"
    )
    print(f"Report: {output_dir / 'report.md'}")
    print(f"CSV:    {output_dir / 'suspicious_shared_sources.csv'}")
    print(f"CSV:    {output_dir / 'all_shared_sources.csv'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
