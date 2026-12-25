# ADR 001：SQLite 缓存与 Gemini Batch 翻译流水线

- 状态：已接受
- 日期：2026-12-26

## 背景

模组英文本地化约 19 万条（788 个文件），需要翻译成简体中文。要求：

- 可增量：只翻新增、变更或失败的条目，已成功的不重复付费；
- 省费用：相同英文原文只翻一次，批量提交；
- 可校验：译文必须保留 CK3 的变量、脚本命令、格式标签、图标和换行；
- 可恢复：任务是异步的，需要轮询、自动回写和失败重试。

## 决策

1. **缓存**：SQLite 表 `translations(file_path, key, version, source_text, source_hash, translated_text, status, retry_count)`，主键 `(file_path, key)`。`status` 为 `pending / success / fallback / missing`。
2. **判定**：同一 `source_hash` 且 `status = success` 的行直接跳过；原文去掉 CK3 token 后没有英文字母的视为无需翻译（写 `success`）；其余（`fallback / missing / pending`、新行、原文变化的行）在 `retry_count < max_attempts` 时重新提交。
3. **按原文去重**：待翻行按唯一 `source_text` 去重后分块（默认 40,000 字符/块），每块一个 Batch 请求，`custom_id = chunk_N`，映射存 `batch_chunk_map.json`。
4. **费用保护**：提交前用 `job_store.estimate_cost` 估算，超过 `--max-cost-usd`（默认 1.0）拒绝提交；有活动任务时拒绝重复提交（`--force` 除外）。
5. **Batch 任务**：上传 `batch_requests.jsonl` → `batches.create` → 写入 `batch_jobs` 审计表；`watch_batch` 每 30 秒轮询，`SUCCEEDED` 时下载并回写，仍有 `missing/fallback` 时缩小分块（15,000 字符）自动重试。
6. **回写**：`apply_results` 重算每一行：有候选译文则校验（通过 `success`，不通过 `fallback`）；无候选则保留同 hash 的旧 `success`，`pending` 降为 `missing`，最后重写全部 `output/localization/simp_chinese/**/*_l_simp_chinese.yml`。

## 后果

- 成本可控、可增量；删除 `translation_cache.db` 会导致全量重翻。
- 译文按 `source_text` 共享：同一英文原文的所有 key 共用一份译文，这在后续暴露出上下文误译问题（见 ADR 002、003）。
- `success` 没有回头路：只要原文 hash 不变，流水线不会再检查它，因此需要独立的规则层和质量审计（ADR 002、004）。
- 回写时校验失败会覆盖原有好译文（变 `fallback` + 英文），属于已知取舍。

## 参考

- `docs/database-schema.md`
- 代码：`luxloc/pipeline/batch_translate.py`、`luxloc/pipeline/watch_batch.py`、`luxloc/pipeline/retry_failed.py`、`luxloc/core/apply_results.py`、`luxloc/core/job_store.py`
