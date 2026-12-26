# TODO / 后续工作

## 1. 人工审核后续

- 审核清单、按版本评价、历史恢复、自动回写保护和发布检查见 [ADR 006](adr/006-human-review-worklists.md)。
- 后续可加审核快捷键，以及按原文聚合同源词条的浏览入口。
- 待人工过目：`.scratch/quality_fix/pending_review.csv` 的 1,361 条 score 3/4 建议（术语/音译偏好为主）。
- 「需重译」记录人工结论。自动提交 Gemini 重译任务需要另行设计。

## 2. 质量评审收尾

- 不做全量 AI 评分：本地 `quality-audit` 输出 `suspicion_score` 清单（不写库、不花钱）；Gemini 仅用于小样本随机评分与改后回归（写回 `quality_judgements`）。大操作（全量重翻）走 Batch API，见 [ADR 010](adr/010-safe-batch-retranslation.md)。
- 高嫌疑名单 7,547 行中还有约 32 行未评（名单中途重算导致顺序漂移），可重跑离线筛查后补评。
- `quality-revert` 已提供按 key 或全量回滚；仅回滚数据库内容仍与修复记录一致的条目，避免覆盖后续编辑。
- `quality-fix --max-score 3` 的 3 分建议是否采用：需先抽样确认精度。

## 3. 规则与翻译改进

- 新出现的 `_article` / 结构 key 可在 `batch_translate` 筛选阶段直接按规则写 `success`，避免无谓送翻。
- 低优先级分桶：`short_single_word`（约 3.6 万行）、`other_phrase`（约 1.9 万行）尚未系统处理；共享原文同原文多译（约 6,100 种 / 2 万行）中部分未被评审覆盖。
- 术语表/官方译法参考：与官方简中同名同源条目约 5.1 万行译文不同（多数是合法异译），可作为术语一致性参考，但不要自动替换。
- 源文件笔误确认：`dynnp_de_la` 等 4 条的英文源是 `dedynn_la `（多出 `dedynn_` 前缀），重译前应确认源文件。

## 4. 工程化

- 未配置格式化器或静态检查器。
- GitHub Actions 已运行离线 pytest；尚未配置格式化器或静态检查器。
- 评分侧不需要 Batch 判分模式（仅小样本直连）；`translate --all` 与 `translate --revert` 已支持安全全量翻译与回滚。限流退避可继续完善。
- `docs/database-schema.md` 中部分行号引用可能随代码移动漂移，改代码时同步更新。
