# 数据库 Schema（run-centric 重构版）

数据库 `translation_cache.db` 从零创建，不支持旧版 schema 兼容。所有表由 `luxloc/core/db.py` 统一定义。

## 核心表

### `entries`

源文件扫描快照：`file_path, key, version, source_text, source_hash`，主键 `(file_path, key)`。

### `translations`

当前已应用译文：`file_path, key, version, source_text, source_hash, translated_text, status, origin, run_id, updated_at`，主键 `(file_path, key)`。

- 只有 `success` / `fallback`，没有 `pending` 和 `retry_count`。
- 输出 YAML 从这张表导出；每次 run 直接写入正式 `output/`，并同时在 `output/runs/run_<id>/` 保存一份快照用于对比。

### `translation_runs`

`id, mode(all|missing), status(preparing|submitted|watching|applied|failed|abandoned), model, source_root, output_root, canonical_output_root, params_json, source_snapshot_hash, created_at, updated_at, applied_at`。

- 同一时间只有一个活动 run（`preparing/submitted/watching`）。
- 默认重新执行 `translate` 自动续跑活动 run；`--new` 将旧活动 run 标为 `abandoned`。
- 不使用 fingerprint 作为唯一身份。

### `run_items`

run 内每个 `(file_path, key)` 的目标快照与旧值：`run_id, file_path, key, version, source_text, source_hash, old_text, old_status, status, translation, error`。

### `run_sources`

按英文原文去重后的任务与结果断点：`run_id, source_text, chunk_index, item_id, status(pending|done|invalid), translation, error, attempts`。

### `run_chunks`

每个 chunk 的 Batch 尝试：`run_id, chunk_index, custom_id, batch_job_id, attempts, status, prompt_tokens, output_tokens, error, updated_at`。

### `batch_jobs`

`job_id, run_id, model, status, chunk_indexes_json, uploaded_file, requests_path, results_path, prompt_tokens, output_tokens, actual_cost_usd, error, created_at, updated_at`。

请求/结果 JSON 在 `batch_runs/`，映射关系在 `run_chunks` / `run_sources`，不依赖全局 chunk map 文件。

### `translation_overwrite_log`

`file_path, key, source_hash, run_id, job_id, model, old_text, old_status, new_text, created_at`，主键 `(file_path, key, source_hash, run_id)`。用于 `translate --revert --run-id N` 回滚。

### `quality_judgements` / `quality_fix_log`

仅保存少量 Gemini 抽样评分和 `quality-fix` 写回日志；本地 `suspicion_score` 只写 CSV，不写库。

## 断点续跑流程

1. 扫描源文件 → 在调用 API 前写入 `translation_runs` / `translation_items` / `run_sources`。
2. 提交 Batch：为 `run_sources.status='pending'` 的原文重新分块，记录 `run_chunks` 和 `batch_jobs`。
3. 重启后检查最新未 `PROCESSED` 的 `batch_jobs`：远程任务仍在跑就继续轮询；已完成就下载结果并逐 chunk 写 `run_sources`。
4. 失败/缺失的原文保持 `pending`，只在下次提交重试；达到 `--max-attempts` 标 `invalid`。
5. 全部 source 完成后统一 apply：校验、保留旧译文、写 `translations` / `translation_overwrite_log`、导出 `output/runs/run_<id>/`。
6. apply 幂等；中断后重新执行同一命令可继续完成。

## 已删除的旧表

`review_annotations`、`review_history`、`review_worklists`、`review_worklist_items`、`review_suggestions`、旧 `retranslation_log`、旧 `batch_retranslate_log`，以及旧版 `translations` 的 `pending/retry_count` 模型。
