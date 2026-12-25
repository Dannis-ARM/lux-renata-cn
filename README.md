# Lux Renata 简体中文汉化

《Lux Renata "Twin Suns"》的 CK3 简体中文汉化工具：基于 Gemini 生成译文，经 CK3 占位符校验后输出可加载的本地化 Mod，并提供确定性规则修复、共享原文重译与译文质量审计。

## 快速开始

环境要求：Python 3.10+、[uv](https://docs.astral.sh/uv/)、Gemini API Key。

```powershell
uv sync
$env:GEMINI_API_KEY="你的API密钥"

# 扫描待翻译条目并估算费用（不调用 API）
uv run python cli.py translate --dry-run

# 提交 Batch 翻译；默认每 30 秒自动轮询，完成后自动下载、校验并生成 YAML
uv run python cli.py translate --model gemini-3.1-flash-lite

# 把 output/ 注册为 CK3 本地 Mod（不复制文件）
uv run python cli.py link
```

启动本地控制面板（`http://127.0.0.1:8080`）：

```powershell
uv run python cli.py dashboard
```

## 工作原理（简版）

1. **扫描与缓存**：读取模组英文 `*_l_english.yml`，以 `(文件, key)` 为单位存入 SQLite `translation_cache.db`；原文未变且已有 `success` 译文的条目自动跳过，相同英文原文只翻译一次。
2. **批量翻译**：按原文去重分块，提交 Gemini Batch 任务并轮询，完成后下载结果。
3. **校验与回写**：用 `ck3_validator` 检查 CK3 变量、脚本命令、格式标签、图标、换行是否保留；通过为 `success`，失败为 `fallback`（输出英文原文，下次自动重试），最后生成 `output/localization/simp_chinese/**/*_l_simp_chinese.yml` 与 `descriptor.mod`。
4. **修复与质量审计**：先用确定性规则修（冠词碎片、官方简中参考），剩余共享原文疑似误译按 key 带上下文重译；早期译文用"本地高嫌疑筛选 + Gemini 1–5 分评审"找问题，只写回高置信度改法。

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `translate` | 提交 Batch 翻译并自动轮询/下载/回写（`--direct` 同步直连，`--no-watch` 不轮询） |
| `dashboard` | 本地 Web 控制面板 |
| `status` / `cancel` / `download` / `retry` | Batch 任务状态、取消、手动下载应用、小分块重试 |
| `pack` / `link` | 生成 `descriptor.mod` / 注册本地 Mod |
| `apply-rules` | 离线应用确定性翻译规则并更新输出 YAML |
| `quality-status` | 打印修复进度表 |
| `quality-audit` | 译文质量审计：本地筛查 + Gemini 评审（只读，不改库） |
| `quality-fix` | 把评审里高置信度改法写回 DB/YAML |
| `triage-shared` / `retranslate-unresolved-shared` | 共享原文筛查 / 按 key 上下文重译 |

`uv run python cli.py --help` 查看全部命令。

## 质量审计怎么跑

```powershell
# 1) 本地筛查（不调用 API）：生成高嫌疑清单到 .scratch/quality_audit/high_suspicion_rows.csv
uv run python cli.py quality-audit

# 2) 模型评审（只读，不改库）：按高嫌疑顺序评，8 并发，断点续跑
#    例：跳过前 1000 条已评过的，评第 1001-7570 条
uv run python cli.py quality-audit --judge-csv .scratch/quality_audit/high_suspicion_rows.csv --judge-offset 1000 --judge-limit 6570 --concurrency 8

# 3) 写回修正（直接运行即可；只写回 score <= 2 且通过校验的改法）
uv run python cli.py quality-fix

# 4) 查看修复进度
uv run python cli.py quality-status

# 可选：随机抽 200 行复验错误率
uv run python cli.py quality-audit --judge-sample 200 --seed 43
```

完整的参数、输出文件/日志位置和费用见 [docs/quality-audit.md](docs/quality-audit.md)。

## 文档

- [docs/database-schema.md](docs/database-schema.md)：数据库结构、翻译判定与回写逻辑
- [docs/quality-audit.md](docs/quality-audit.md)：质量审计与修正（为什么做、怎么做、费用、日志位置）
- [docs/adr/README.md](docs/adr/README.md)：架构决策记录（ADR 001–005）
- [docs/TODO.md](docs/TODO.md)：后续工作（人工审核/标注界面等）

## 说明

- `translation_cache.db` 保存翻译状态；删除会导致全量重翻。
- 缓存数据库、`batch_*.jsonl`、`output/`、`.scratch/` 为运行期生成物，已加入 `.gitignore`。
- 源码在 `luxloc/` 包下：`core/`（缓存、校验、规则、回写）、`pipeline/`（Batch 翻译）、`quality/`（筛查、审计、修正）、`web/`（控制面板）、`tools/`；根目录 `cli.py` 是唯一入口。
- 遇到 `RESOURCE_EXHAUSTED` 时，提高 Gemini API 消费上限或等配额重置后重跑 `translate`。
