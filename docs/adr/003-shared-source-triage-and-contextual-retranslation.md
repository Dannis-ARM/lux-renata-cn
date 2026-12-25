# ADR 003：共享原文筛查与按 key 上下文重译

- 状态：已接受
- 日期：2026-12-26

## 背景

按 `source_text` 去重翻译导致 13.9 万条唯一原文服务 19.1 万行：约 2.2 万种原文被多个 key 共享，其中既有合理的复用（`Ministerial` → `部长的`），也有上下文相关的碎片与同形词。典型事故：

- `the ` 1,748 行全部译成 `这 `；
- `Thracian` 在 9 个 key 下全部译成 `西班牙`，`Phrygian` → `幻影论`，`Gothic` → `亚美尼亚`；
- `dynnp_ap` 等 171 个人名粒子绝大多数仍是英文原样。

## 决策

1. **只读筛查**（`uv run python cli.py triage-shared`）：读 `translations`，把共享原文按风险分桶——高优先级 `article_fragment / name_particle / whitespace_fragment / affix_key / function_word_homonym`，低优先级 `short_single_word / other_phrase`，以及 `no_natural_language`。同时与官方英文/简中对照，输出 `.scratch/shared_source_triage/report.md` 与 CSV。
2. **按 key 上下文重译**（`uv run python cli.py retranslate-unresolved-shared`，`luxloc/quality/retranslate_unresolved_shared_sources.py`）：
   - 目标：高优先级桶中未被确定性规则解决、且未在 `retranslation_log` 记录的行（当前 829 行 / 226 种原文；`--buckets` 可限定范围）；
   - 每条按 key 单独发送，上下文包括 `key`、`file`、`category`、`source`、`current_translation`、`official_cn`（有官方同名同源时）与 `same_source_keys`（共享原文的兄弟 key）；
   - 两阶段同步调用 Gemini（先判分 `{id, score, issues}`，仅对判出问题的行请求 `{id, corrected}`），提示词要求保留 CK3 token、文化名用标准中文名、`language_*_name` 以“语”结尾、人名粒子用 `阿普· ` 风格、保留首尾空格；
   - 结果校验后只回写该 `(file_path, key)` 行的 `translated_text`，不扩散到同原文其他行；并修补输出 YAML；记录到 `retranslation_log` 实现幂等；`--force` 可重做；
   - 同一原文的兄弟行放在同一个请求里，保证译法一致；`--include-untranslated-structural` 可补翻原文不共享但仍为英文原样的结构 key（20 行）；
   - `triage-shared` 会把规则已处理与 `retranslation_log` 已重译的行从“剩余待处理”中扣除。
3. **不做全量官方替换**：文化/语言类同形词（如 `Romano`、`Silla`）在官方简中与当前译文之间存在合法异译，只重译筛查出的高优先级条目。

## 后果

- 结果：规则处理后高优先级剩余逐步清零（article 1,755 行、name_particle 14 行、whitespace 45 行、affix_key 679 行、function_word 91 行上下文重译完成；`retranslation_log` 849 条）。
- 默认范围只覆盖共享原文筛查命中项；低优先级桶（`short_single_word` 约 3.6 万行、`other_phrase` 约 1.9 万行）未逐一处理，后续由 ADR 004 的质量评审覆盖一部分。
- 重译使用同步 API，不占 Batch 文件；`demo` 级成本约 $0.0006–0.03。

## 参考

- `docs/database-schema.md` §3.2、§8
- 代码：`luxloc/quality/triage_shared_sources.py`、`luxloc/quality/retranslate_unresolved_shared_sources.py`
