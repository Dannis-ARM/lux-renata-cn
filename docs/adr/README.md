# 架构决策记录（ADR）

记录本项目的关键设计取舍。新增或推翻决策时请补一篇新 ADR，不要直接改旧 ADR 的结论。

| 编号 | 标题 | 状态 |
| --- | --- | --- |
| [001](001-translation-cache-and-batch-pipeline.md) | SQLite 缓存与 Gemini Batch 翻译流水线 | 已接受 |
| [002](002-token-validation-and-deterministic-rules.md) | CK3 Token 校验与确定性翻译规则层 | 已接受 |
| [003](003-shared-source-triage-and-contextual-retranslation.md) | 共享原文筛查与按 key 上下文重译 | 已接受 |
| [004](004-quality-audit-rubric-and-fix-gate.md) | 译文质量审计：1–5 评分、两阶段评审与写回门槛 | 已接受 |
| [005](005-repository-layout-and-cli.md) | 仓库结构：`luxloc` 包 + 单一 `cli.py` 入口 | 已接受 |
| [006](006-human-review-worklists.md) | 人工审核清单与评价写回 | 已接受 |
| [007](007-merge-review-verdicts.md) | 人工审批简化为已审批 / 未审批 | 已接受 |
| [008](008-uncertain-review-flag.md) | 增加「不确定」人工标记 | 已接受 |
| [009](009-ai-judgement-persistence.md) | AI 质检评分写回数据库 | 已接受 |
| [010](010-safe-batch-retranslation.md) | 安全 Batch 全量重翻 | 已接受 |
| [011](011-clean-run-centric-schema.md) | 清空重写：run-centric 断点续跑架构 | 已接受 |
