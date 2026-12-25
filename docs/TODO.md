# TODO / 后续工作

## 1. 人工审核与标注（未实现）

- 目标：在网页端逐条查看译文与 CK3 校验状态，人工标记“正确 / 错误 / 需重译”，支持备注、批量选择、键盘快捷键、复核重译结果。
- 数据表草案见 `docs/database-schema.md` §8：`review_annotations(file_path, key, source_hash, verdict, note, retranslate, retranslate_status, previous_translated_text, created_at, updated_at)`，独立于 `translations`，避免被 `apply_results` 的 `INSERT OR REPLACE` 覆盖。
- 标注粒度：默认只标当前 key；按 `source_hash` 聚合提示“另有 N 条同原文”，可勾选同时标记。
- 重译队列：读取 `retranslate = 1 AND retranslate_status IN ('queued', 'failed')` 的行，绕过 `success` 跳过和 `retry_count` 上限；按 key 上下文重译，结果写回时该 key 优先于 `source_translations`（需要改 `apply_results` 的候选优先级）。
- 待人工过目：`.scratch/quality_fix/pending_review.csv` 的 1,361 条 score 3/4 建议（术语/音译偏好为主）。

## 2. 质量评审收尾

- 全量评审剩余约 15 万条普通行（本地未筛出高嫌疑信号）：约 $4、4 并发约 1.6 小时；建议先加 Batch API 模式（五折、异步）再跑，或按 `--judge-offset` 分批。
- 高嫌疑名单 7,547 行中还有约 32 行未评（名单中途重算导致顺序漂移），可重跑离线筛查后补评。
- `quality-fix` 增加回滚命令（当前可依据 `quality_fix_log` / `.scratch/quality_fix/reverted.jsonl` 手工回滚）。
- `quality-fix --max-score 3` 的 3 分建议是否采用：需先抽样确认精度。

## 3. 规则与翻译改进

- 新出现的 `_article` / 结构 key 可在 `batch_translate` 筛选阶段直接按规则写 `success`，避免无谓送翻。
- 低优先级分桶：`short_single_word`（约 3.6 万行）、`other_phrase`（约 1.9 万行）尚未系统处理；共享原文同原文多译（约 6,100 种 / 2 万行）中部分未被评审覆盖。
- 术语表/官方译法参考：与官方简中同名同源条目约 5.1 万行译文不同（多数是合法异译），可作为术语一致性参考，但不要自动替换。
- 源文件笔误确认：`dynnp_de_la` 等 4 条的英文源是 `dedynn_la `（多出 `dedynn_` 前缀），重译前应确认源文件。

## 4. 工程化

- 未配置格式化器或静态检查器。
- 全量评审时可补 Batch 判分模式（提交/轮询/取回）与更细的限流退避。
- `docs/database-schema.md` 中部分行号引用可能随代码移动漂移，改代码时同步更新。
