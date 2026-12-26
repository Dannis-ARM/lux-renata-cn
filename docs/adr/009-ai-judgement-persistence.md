# ADR 009 · AI 质检评分写回数据库

- 状态：已接受
- 日期：2026-12-26

## 背景

`quality-audit --judge-*` 将逐行评分写入 `.scratch/quality_audit/judge_*.jsonl`，但数据库中的 `quality_judgements` 表此前只在 Dashboard 刷新时由 `sync_judgements()` 全量重建。命令行评审结束后评分没有立即入库；Dashboard 导入还会扫到 `judge_*.journal.jsonl`，并清空重建整张表，也不保存模型和评分时间。

## 决策

在 ADR 004「`quality-audit` 不修改译文和 YAML」的基础上扩展：评审结束后自动把 AI 评分写入独立表 `quality_judgements`，仍不修改 `translations` 或输出 YAML。

- **写回时机**：`quality-audit --judge-*` 成功生成最终 `judge_*.jsonl` 与汇总后自动 upsert 评分；不提供单独的手动同步子命令。写库失败时保留评审文件并返回非零退出码。
- **覆盖规则**：同一 `(file_path, key)` 以 `judged_at` 更新的一次为准（最新覆盖）；旧时间戳不会覆盖新评分。
- **字段**：保留 `score`、`issues_json`，增加 `model`、`judged_at`，并继续保存评分时的 `source_text` / `translated_text` 快照。`corrected` 建议不写库，仍从评审文件读取。
- **旧表迁移**：首次写入或同步时自动为旧表补 `model` / `judged_at` 列，已有行保留，时间戳为空时允许被覆盖。
- **Dashboard 兼容**：`sync_judgements()` 复用 `luxloc/quality/quality_judgements.py` 的 upsert 逻辑，导入 `judge_*.jsonl` 时忽略 journal 文件；较旧的评审文件不会覆盖较新的评分。Dashboard 查询仍要求 `source_text` 与 `translated_text` 快照都匹配当前译文行，避免把旧译文的评分显示为当前评分。

## 后果

- 命令行完成评审即可在数据库中查询和按分数筛选，不再依赖先打开 Dashboard。
- 之前的 `judge_*.jsonl` 兼容保留，Dashboard 刷新会按文件时间顺序补齐模型与时间。
- `quality-fix` 的写回门槛与译文/YAML 写入行为不变。

## 参考

- `luxloc/quality/quality_judgements.py`
- `luxloc/quality/quality_audit.py`
- `luxloc/web/dashboard_server.py`
- `docs/quality-audit.md`、`docs/human-review-storage.md`
