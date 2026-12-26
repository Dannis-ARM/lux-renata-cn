# ADR 010 · 安全 Batch 全量重翻

- 状态：已接受
- 日期：2026-12-26

## 背景

现有 `translate` 只翻译缺失、失败或原文变化的行，`success` 行不会重新送翻。用户希望用 Gemini Batch API 低成本重翻全量译文，但现有提交流程会把选中行改成 `pending` 并用英文原文覆盖旧译文；任务失败、分块缺失或校验失败都会损坏已有好译文（ADR 001 已知取舍）。同时评审侧决定不做全量 AI 评分：本地 `suspicion_score` 不写库，Gemini 只做少量随机抽样评分用于 error rate 回归，评分不需要 Batch 模式。

## 决策

1. **全量翻译只走 Batch API**：`translate --all` 选择所有可翻译行（包含现有 `success`），按原文去重、分块提交 Batch；不提供直连全量翻译。不再使用 `retranslate-*` 参数名，统一收敛到 `translate`。
2. **提交时不破坏旧译文**：`--all` 不把行改成 `pending`，也不把 `translated_text` 换成原文；旧译文在结果应用前保持不变。人工已确认通过的词条从选中行中排除。
3. **校验失败保留旧译文**：`apply_results` 遇到候选校验失败时，如果同 hash 的旧状态是 `success`，保留旧译文和 `success`，不再改成 `fallback` + 英文。没有旧 `success` 的新行/失败行仍按原规则标记 `fallback`。候选缺失时继续保留旧 `success`。
4. **可回滚**：`apply_results` 在带 `job_id` 应用结果时，把被新译文覆盖的旧 `success` 写入新表 `translation_overwrite_log`（旧/新译文、旧状态、job_id、模型、时间）。`translate --revert [--job-id ...]` 只回滚当前译文仍等于记录中新译文、原文 hash 未变且未被人工确认保护的行，并同步修补输出 YAML；重复运行幂等。独立的 `batch-revert` 命令不再暴露。
5. **任务隔离**：每次提交把 chunk map 另存到 `batch_chunk_maps/<job>.json`，路径写入 `batch_jobs.chunk_map_path`；watch/download/Dashboard 回写时优先用任务专属文件，避免多个任务或重试覆盖全局 `batch_chunk_map.json`。
6. **评审策略保持轻量**：本地 `quality-audit` 只输出 CSV/报告；`quality-audit --gemini` 仅用于小样本随机评分或回归重评，评分写回 `quality_judgements`，不新增 Batch 判分模式。

## 后果

- 全量翻译任务失败、取消或分块缺失不会丢旧译文；可在结果应用后抽查并用 `translate --revert` 回滚。
- `apply_results` 行为变化：任何来源的候选校验失败都不会再覆盖旧 `success`（ADR 001 的已知陷阱被修复）。
- 默认模型为 `gemini-2.5-flash-lite`，全量重翻估算约 $1.06；`--max-cost-usd` 默认 2.0 是拒提交的估算阈值而非实际花费，先 `--dry-run` 确认后再提交。`--max-chunks` 控制只取前 N 个分块（旧 `--max-requests` 别名保留）。
- 重翻仍按 `source_text` 去重共享译文，不针对单个 key 携带上下文；如需按 key 修正仍使用确定性规则、`quality-fix` 或 `retranslate-unresolved-shared`。

## 参考

- `luxloc/pipeline/batch_translate.py`、`luxloc/core/apply_results.py`、`luxloc/pipeline/revert_translation.py`、`luxloc/core/job_store.py`
- `docs/database-schema.md`
