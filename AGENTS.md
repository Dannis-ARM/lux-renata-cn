# Repository Guidelines

本指南适用于 CK3《Lux Renata》简体中文翻译流水线。提交改动前，请先确认是否会影响 CK3 本地化格式、占位符或批处理任务。

## 项目结构

- 唯一入口是根目录 `cli.py`（`uv run python cli.py --help`），子命令以 `python -m` 调用 `luxloc` 包内模块。
- `luxloc/core/`：缓存与回写（`apply_results.py`）、CK3 校验（`ck3_validator.py`）、确定性规则（`translation_rules.py`、`apply_translation_rules.py`）、打包与链接（`pack_mod.py`、`link_mod.py`）、任务审计（`job_store.py`）、占位符扫描（`scan_placeholders.py`）。
- `luxloc/pipeline/`：Gemini Batch 翻译（`batch_translate.py`）、同步直连（`direct_translate.py`）、轮询（`watch_batch.py`）、重试（`retry_failed.py`）、下载/取消/状态查询。
- `luxloc/quality/`：共享原文筛查（`triage_shared_sources.py`）、按 key 上下文重译（`retranslate_unresolved_shared_sources.py`）、质量审计（`quality_audit.py`）、评审写回（`quality_fix.py`）、修复进度（`quality_status.py`）。
- `luxloc/web/`：本地控制面板；`luxloc/tools/check_models.py`；`tests/` 离线单元测试。
- 文档：`README.md`（Quick Start）、`docs/`（`database-schema.md`、`quality-audit.md`、`adr/`、`TODO.md`）。设计取舍写成 ADR，新增或推翻决策时追加新 ADR，不改旧 ADR 结论。
- `output/` 是生成的汉化 Mod 目录，已忽略；不要提交缓存数据库、批处理 JSON、`.scratch/` 或生成结果。游戏源文件通过 `--source-root` 指向仓库外的模组目录。

## 开发命令

- `uv sync`
- `uv run python cli.py translate --dry-run`
- `uv run python cli.py quality-audit`（离线；加 `--judge-sample N` / `--judge-csv PATH` 才调用 API）
- `uv run python cli.py quality-status`
- `uv run python cli.py release-check`（发布前检查输出完整性）
- `uv run python cli.py dashboard`
- `uv run pytest`（离线单元测试）

调用在线 API 前先在当前 shell 配置 `GEMINI_API_KEY`；不要将密钥写入仓库或提交记录。`quality-audit` / `quality-fix` 默认使用 `gemini-2.5-flash-lite`（需要 v1beta 端点）。

## 编码与校验

使用 Python 3.10+、四空格缩进、`snake_case` 命名和必要的类型标注。保持改动聚焦，错误信息应说明问题与下一步；新增日志和注释使用英文。翻译相关改动必须保留 CK3 变量、命令、格式标签、图标及换行结构，并复用 `luxloc/core/ck3_validator.py` 的校验逻辑。包内使用绝对导入（`from luxloc.core import ...`）；新命令在 `cli.py` 的 `COMMANDS` 注册并同步 README / docs。仓库目前未配置格式化器或静态检查器。

## 测试与提交

离线改动后运行 `uv run pytest`。改动翻译扫描或缓存流程后再跑 `uv run python cli.py translate --dry-run` 检查输出；改动 Batch 流程时说明是否需要在线验证；改动质量审计/写回时不要用真实评审文件做自动写回验证，用 `--dry-run` 或临时目录。提交标题沿用 `feat: ...`、`docs: ...` 等前缀；PR 说明目的、行为变化、执行过的检查及对 API/配置/生成文件的影响，仪表盘界面变更附截图。
