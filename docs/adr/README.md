# 架构决策记录（ADR）

记录本项目的关键设计取舍。新增或推翻决策时请补一篇新 ADR，不要直接改旧 ADR 的结论。

| 编号 | 标题 | 状态 |
| --- | --- | --- |
| [001](001-translation-cache-and-batch-pipeline.md) | SQLite 缓存与 Gemini Batch 翻译流水线 | 已接受 |
| [002](002-token-validation-and-deterministic-rules.md) | CK3 Token 校验与确定性翻译规则层 | 已接受 |
| [003](003-shared-source-triage-and-contextual-retranslation.md) | 共享原文筛查与按 key 上下文重译 | 已接受 |
| [004](004-quality-audit-rubric-and-fix-gate.md) | 译文质量审计：1–5 评分、两阶段评审与写回门槛 | 已接受 |
| [005](005-repository-layout-and-cli.md) | 仓库结构：`luxloc` 包 + 单一 `cli.py` 入口 | 已接受 |
