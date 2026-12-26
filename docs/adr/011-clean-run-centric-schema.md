# ADR 011 · 清空重写：run-centric 断点续跑架构

- 状态：已接受
- 日期：2026-12-26

## 背景

旧架构把翻译状态（`pending`/`retry_count`）和当前译文混在 `translations`，断点依赖全局 JSON 文件，人工审核表与 Dashboard 逻辑复杂且难用。用户决定不做兼容、清空旧数据库，重新从零开始全量翻译。

## 决策

1. **彻底删除人工审核**：移除 `review_*` 表、`review_store.py`、`quality_review.py`、Dashboard 及人审保护逻辑。
2. **新 schema 由 `luxloc/core/db.py` 统一创建**：`entries`、`translations`、`translation_runs`、`run_items`、`run_sources`、`run_chunks`、`batch_jobs`、`translation_overwrite_log`、`quality_judgements`、`quality_fix_log`。
3. **不用 fingerprint 识别 run**：同一时间只允许一个活动 run；`translate` 默认自动续跑活动 run，`--new` 强制放弃并新建，`--status` 查看进度，不需要 `--resume`。
4. **断点粒度到 source**：run 快照、chunk 映射、每个 source 结果与 attempt 全部落库；失败/缺失只重提对应 source，已成功的原文不重复付费。
5. **直接输出 + 快照**：apply 直接写入正式 `output/`，同时在 `output/runs/run_<id>/` 保存本 run 快照用于对比；不设 `--promote`。`translate --revert --run-id N` 恢复旧译文并同时重新导出正式 `output/` 与该 run 快照。
6. **安全保留**：提交时不覆盖旧译文；新结果校验失败/缺失时保留旧 `success`；覆盖旧译文记录 `translation_overwrite_log`。
7. **评审策略保持轻量**：本地 `quality-audit` 免费且不写库；Gemini 只做小样本抽样评分，不做全量 AI 评分，也不做 Batch 判分。

## 后果

- 旧数据库、旧命令（`dashboard`、`quality-review`、`retry`、`download`、`status` 等）不再兼容；数据库直接删除重建。
- 全量操作只走 Batch API；`translate` 的 `--all` 包含已有译文，`--max-chunks` 控制只取前 N 个分块（不是行数或任务数）。
- 默认模型 `gemini-2.5-flash-lite`，`--max-cost-usd` 默认 2.0，仅作为提交前估算上限，不是实际扣费。
