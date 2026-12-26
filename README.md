# Lux Renata 简体中文汉化

《Lux Renata "Twin Suns"》的 CK3 简体中文汉化工具：基于 Gemini Batch API 的可断点续跑翻译流水线，带 CK3 token 校验、确定性规则修复、质量抽样审计和可回滚的覆盖日志。

## 快速开始

环境要求：Python 3.10+、[uv](https://docs.astral.sh/uv/)、Gemini API Key。

默认从 `LUX_RENATA_MOD_ROOT` 读取原模组根目录（包含 `localization/`）；官方本地化目录可用 `CK3_VANILLA_LOC_ROOT` 覆盖。

```powershell
uv sync
$env:GEMINI_API_KEY="你的API密钥"

# 扫描并估算费用（不调用 API、不创建数据库）
uv run python cli.py translate --all --dry-run

# 全量翻译（包含已有译文；直接写入正式 output/，并在 output/runs/run_<id>/ 保留一份快照）
uv run python cli.py translate --all

# 中断后重新执行同一条命令会自动续跑当前活动 run；强制新开 run 加 --new
uv run python cli.py translate --all --new

# 查看 run 进度
uv run python cli.py translate --status

# 回滚某个 run 覆盖的旧译文，并同时重新导出正式 output/ 与该 run 快照
uv run python cli.py translate --revert --run-id 1
```

## 小规模试跑（只跑第 1 个 chunk）

不要直接拿正式库试；先用独立测试库和独立输出目录，只提交第 1 个分块：

```powershell
# 1) 先估算第 1 个分块的条目数和费用（不调用 API、不创建数据库）
uv run python cli.py translate --all --max-chunks 1 --dry-run

# 2) 真正提交第 1 个分块到独立测试库/输出目录
uv run python cli.py translate --all --max-chunks 1 --new `
  --db-path .scratch/try.db `
  --runs-root .scratch/try_runs `
  --output-root .scratch/try_output/localization/simp_chinese

# 3) 如果中途中断，去掉 --new 重跑同一条命令即可续跑
uv run python cli.py translate --all --max-chunks 1 `
  --db-path .scratch/try.db `
  --runs-root .scratch/try_runs `
  --output-root .scratch/try_output/localization/simp_chinese

# 4) 查看进度
uv run python cli.py translate --status --db-path .scratch/try.db
```

说明：

- `--max-chunks 1` 表示只取第 1 个分块（约 40,000 字符，当前是 525 条唯一英文 / 567 行），不是 1 行或 1 个任务。
- 当前 dry-run 估算：输入约 14,974 token，输出约 14,597 token，按 `gemini-2.5-flash-lite` 价格估算约 **$0.0073**。
- 全量 146 个分块的 dry-run 估算约 **$1.06**（`gemini-2.5-flash-lite`）。
- `--max-cost-usd` 只是提交前的估算上限（默认 $2.00），不是实际扣费金额；真实费用由 Google 按实际 token 计费，Batch 可能有折扣。
- 实际任务结束后 token 与估算费用会记录在数据库 `batch_jobs` 表（`prompt_tokens`、`output_tokens`、`actual_cost_usd`）。
- 小规模试跑用了独立 `--db-path` / `--output-root`，不会影响正式数据库和正式 `output/`；确认效果后再用默认路径跑全量。

## 断点续跑

- 数据库 `translation_cache.db` 是唯一状态源；每次 run 的源条目、待翻译原文、分块、Batch 任务和结果都落库。
- 同一时间只允许一个活动 run：直接重新执行 `translate` / `translate --all` 会续跑它，不会重复提交已完成分块或已成功的原文。
- `--new` 会把当前活动 run 标记为 `abandoned`，然后从新的源文件快照创建全新 run。
- 进程中断、`Ctrl+C`、网络失败后重新执行即可；失败的 chunk 只重提该 chunk 中尚未成功的原文。
- 每个 Batch 任务的请求/结果 JSON 存在 `batch_runs/`，映射关系存在数据库 `run_chunks` / `run_sources`。

## 输出与回滚

- apply 时直接写入正式 `output/localization/simp_chinese/` 并生成 `descriptor.mod`，同时在 `output/runs/run_000001/localization/simp_chinese/` 保留本次 run 的快照用于对比。
- 新译文覆盖旧 `success` 译文时写入 `translation_overwrite_log`；`translate --revert --run-id <id>` 只恢复当前译文仍等于记录中新译文、原文未变的行，并重新导出正式 `output/` 与该 run 快照。
- 如果新译文校验失败或结果缺失，会保留旧译文，不会把旧的好译文改成英文。

## 质量审计

```powershell
# 免费本地筛查，生成 CSV/报告，不调用 API、不写数据库
uv run python cli.py quality-audit

# 小样本 Gemini 评分，结果写 quality_judgements（分数 5 最好、1 最差）
uv run python cli.py quality-audit --gemini --judge-sample 200 --seed 42

# 按分数筛选写回通过校验的修改建议
uv run python cli.py quality-fix --score-max 2
```

- 不做全量 AI 评分；本地 `suspicion_score` 不写数据库。
- `error_rate` 统计 `score <= 3`，`severe_rate` 统计 `score <= 2`。

## 数据表

新库从零创建，没有旧版 `pending` / `retry_count` / 人工审核表：

- `entries`：源文件扫描快照
- `translations`：当前已应用的译文
- `translation_runs` / `run_items` / `run_sources` / `run_chunks`：run 与断点状态
- `batch_jobs`：每个 Batch 任务审计和请求/结果文件路径
- `translation_overwrite_log`：覆盖旧译文的回滚记录
- `quality_judgements` / `quality_fix_log`：抽样评分与修复日志

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `translate` | 可续跑 Batch 翻译（`--all`、`--new`、`--status`、`--revert`、`--dry-run`、`--max-chunks N`） |
| `apply-rules` | 离线应用确定性翻译规则并更新输出 YAML |
| `quality-audit` | 本地免费筛查；加 `--gemini` 做小样本评分 |
| `quality-fix` / `quality-revert` | 按评分写回修正 / 撤销修正 |
| `pack` / `link` | 生成 `descriptor.mod` / 注册本地 Mod |
| `release-check` | 发布前检查输出与数据库一致性 |
| `scan-placeholders` / `models` | 占位符扫描 / 列出可用 Gemini 模型 |

完整设计见 `docs/database-schema.md` 与 `docs/adr/`。
