# ADR 004：译文质量审计——1–5 评分、两阶段评审与写回门槛

- 状态：已接受
- 日期：2026-12-26

## 背景

规则层与上下文重译之后，早期批量译文仍可能有大量语义问题。全量 15.9 万条人工看不现实，全部送模型评审又慢又贵（约 11,100 个请求、$4、4 并发约 1.6 小时）。需要：先便宜地找高嫌疑，再只评审这些；评审结果要能安全写回、可回滚、可续跑。

## 决策

### 1. 本地筛查（不调用 API）

`quality-audit` 离线模式输出 `high_suspicion_rows.csv`（按 `suspicion_score` 降序）：

| 信号 | 权重 | 含义 |
| --- | ---: | --- |
| `misaligned` | 5 | 去 token 后译文明显过长且无括号 |
| `identity_function_word` | 4 | 译文=原文且原文含英文功能词 |
| `inconsistent_minority` | 3 | 同原文多译文中的非主流变体 |
| `leftover_latin` | 3 | 中文译文残留英文单词（排除括号注释与 `#...#!` 样式块） |
| `number_mismatch` | 3 | 原文与译文数字不一致 |
| `official_shorter` | 3 | 有官方同源对照且译文不足官方 60%、相似度低 |
| `very_short` | 1 | 原文 ≥30 字符、译文 ≤22% |

另外输出 `likely_misaligned.csv`、`inconsistent_minority_rows.csv`、`identity_rows.csv`、`leftover_english_rows.csv`、`all_natural_rows.csv`。“官方简中不一致”噪声太大，不作为信号。

### 2. 1–5 分评审量规（两阶段，Gemini）

- **分数**：5 = 准确完整；4 = 基本没问题；3 = 有轻微真实问题；2 = 明显问题；1 = 错误/未翻译。**分数越高越好。**
- **问题标签**：`mistranslation / omission / addition / untranslated / token_broken / term / awkward / none`。不惩罚无害的措辞/风格差异；惩罚语义错误、漏译、增译、未翻译、破坏 CK3 token、术语/专名错误、生硬。
- **阶段 1（detect）**：只返回 `{id, score, issues}`（约 12 输出 token/行），输入带 `key/file/source/translation`，有官方同源对照时带 `official_cn`；
- **阶段 2（fix）**：只对 `score <= 3` 或带非 `none` issue 的行返回 `{id, corrected}`，`corrected` 再用 `ck3_validator` 校验；
- 默认模型 `gemini-2.5-flash-lite`（$0.10/$0.40 每百万 token，仅 `job_store.MODEL_PRICING` 里的单价是外部假设，token 数是 API 实测）；2.5 系列必须用 `v1beta` 端点（`system_instruction` 在 v1 会被拒）。

### 3. 统计与并发/续跑

- 统计：`error_rate` = `score<=3` 比例；`severe_rate` = `score<=2`；`flagged_rate` = `score<=3` 或带 issue；95% Wilson 置信区间；底部 `AUDIT STATS` 表格含延迟 P50/P95/P99、请求错误率、token、费用、耗时。
- `--concurrency N` 默认 4；每请求带退避重试（2/5/15 秒）。
- 断点续跑：每完成一块把 `detect`/`fix` 事件追加到 `judge_<label>_<model>.journal.jsonl`，最终合并写 `judge_<label>_<model>.jsonl`；重跑同一命令自动跳过已完成行；`--no-resume` 强制重来。
- 选择：`--judge-sample N`（随机、`--seed`）、`--judge-csv CSV`（按 CSV 顺序）、`--judge-offset N`（跳过前 N 行）、`--judge-limit M`；label 带范围（如 `high_suspicion_rows_1001-7570`）。

### 4. 写回门槛（`quality-fix`）

- `quality-audit` **只读**；只有 `quality-fix` 写 DB/YAML；
- 自动写回条件：`score <= 2`（默认；`--max-score` 可放宽）、`corrected` 非空且与当前译文不同、通过 `ck3_validator`、数据库原文与评审时一致；
- 写入 `translations.translated_text`（`status = success`）、记录 `quality_fix_log`（旧值/新值/分数/问题/模型/时间，可回滚）、修补输出 YAML；幂等；
- `score > 2` 的建议只写入 `.scratch/quality_fix/pending_review.csv`，不写库；
- `quality-fix` 必须忽略 `*.journal.jsonl` 及没有 `score` 的事件记录（曾因误把 journal 的 `fix` 事件当 `score=0` 写回 230 条，已回滚并加回归测试）。

## 后果

- 高嫌疑名单 7,547 行：已评 7,515 行，其中 `score<=2` 共 475 条写回（累计）；`pending_review.csv` 1,361 条（score 3/4）未写库；约 15 万普通行尚未评审。
- 2.5-flash-lite 判得偏严（`score 3` 多为 `term` 挑刺），因此默认只自动写回 ≤2；模型存在少量误判（如把正确的“考卡”建议成“奥尔梅多”），低分改法仍需抽查，日志支持回滚。
- 费用实测：200 行 $0.005；前 1,000 行 $0.022；其余 6,547 行 $0.1605（8 并发 68 秒）；全量约 $4、4 并发约 1.6 小时（或 Batch 五折，待做）。
- 评审文件按 `judge_<label>_<model>` 命名，避免不同模型/范围互相覆盖。

## 参考

- `docs/quality-audit.md`
- 代码：`luxloc/quality/quality_audit.py`、`luxloc/quality/quality_fix.py`、`luxloc/quality/quality_status.py`
