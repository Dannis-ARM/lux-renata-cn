# ADR 007 · 人工审批简化为已审批 / 未审批

- **状态**：已接受
- **补充**：[ADR 006](006-human-review-worklists.md)

## 背景

ADR 006 引入了 `ok`、`bad`、`retranslate` 三种人工结论。实际使用中「有误」和「待重译」对发布检查与后续处理没有区别：两者都表示当前译文不可用并阻断发布，只是措辞不同。保留两个值会让筛选、统计和界面文案重复。

## 决定

- 人工审批只保留两个状态：`approved`（已审批，对应 `verdict = ok`）和 `pending`（未审批）。
- `verdict` 只保留 `ok` 和 `retranslate` 两个存储值；`retranslate` 表示人工标记了「有问题」，仍属于未审批，并继续阻断发布。
- 移除 `bad`，不保留旧值兼容逻辑。
- 「这条内容改过了」只作为编辑区提示，不单独成为审批状态。
- 翻译状态的界面展示也只保留两种：已有译文和没有译文（`fallback`、`missing`、`pending` 都显示为没有译文并归入同一筛选项）。
- 词条列表显示人工审批徽标，不在摘要行中重复显示。
- `release-check` 只拦截当前版本 `retranslate` 的词条；`ok` 继续保护当前译文不被自动流程覆盖。
- 本工具仍定位为本机多人共用同一 SQLite 数据库；不引入登录、公网部署或外部数据库。

## 影响

- CLI `quality-review` 的可选结论变为 `{ok,retranslate}`。
- Dashboard 筛选、编辑按钮、历史显示、清单进度统一切换到两态。
- 旧 `bad` 数据不再兼容；本机数据库当前没有 `bad` 记录，无需迁移。
- `docs/human-review-storage.md` 与 `docs/database-schema.md` 同步更新。
