# ADR 005：仓库结构——`luxloc` 包 + 单一 `cli.py` 入口

- 状态：已接受
- 日期：2026-12-26

## 背景

功能增加后根目录堆积了 20 多个平铺脚本（翻译流水线、规则、质量审计、控制面板、工具），新用户分不清入口，模块之间靠同目录裸 import 互相引用。

## 决策

1. **单一入口**：根目录只保留 `cli.py`，所有命令通过 `uv run python cli.py <command> ...` 调用；它用 `python -m <module>` 从仓库根目录（`cwd=ROOT`）启动子模块。
2. **包结构** `luxloc/`：

   | 子包 | 内容 |
   | --- | --- |
   | `core/` | `apply_results`、`translation_rules`、`apply_translation_rules`、`ck3_validator`、`job_store`、`pack_mod`、`link_mod`、`scan_placeholders` |
   | `pipeline/` | `batch_translate`、`direct_translate`、`watch_batch`、`retry_failed`、`download_batch_results`、`cancel_batch`、`check_batch_status` |
   | `quality/` | `triage_shared_sources`、`retranslate_unresolved_shared_sources`、`quality_audit`、`quality_fix`、`quality_status` |
   | `web/` | `dashboard_server`、`dashboard.html` |
   | `tools/` | `check_models` |

3. **包内绝对导入**：如 `from luxloc.core import job_store`、`from luxloc.quality import quality_audit`；子进程调用统一 `sys.executable -m luxloc.pipeline.batch_translate` 并固定 `cwd` 为仓库根目录。
4. **测试**：`tests/test_pipeline.py` 导入包模块；`uv run pytest`（离线测试，数量随功能增长）。
5. **文档分层**：
   - `README.md`：只保留新用户 Quick Start、高层原理、常用命令和文档链接；
   - `docs/`：细节文档（`database-schema.md`、`quality-audit.md`）、`docs/adr/`（本目录，001–005）、`docs/TODO.md`（后续工作）；
   - 运行期产物（`translation_cache.db`、`output/`、`batch_*`、`.scratch/`、`*.log`）都进 `.gitignore`。

## 后果

- 根目录干净；新增功能按归属放进对应子包并在 `cli.py` 的 `COMMANDS` 注册。
- 原来直接运行 `python batch_translate.py` 等脚本的方式不再支持，统一走 `cli.py`（或 `python -m luxloc.pipeline.batch_translate`）。
- `dashboard_server.py` 通过 `Path(__file__).with_name("dashboard.html")` 定位模板，随 `web/` 一起移动，无需额外配置。

## 参考

- `cli.py`
- `README.md`、`docs/`
