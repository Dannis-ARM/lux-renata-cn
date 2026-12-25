# Lux Renata 简体中文汉化

为《Lux Renata “Twin Suns”》制作独立的 CK3 简体中文本地化模组。目标是重新翻译目标模组中的文本；旧版汉化仅作格式和术语参考，不复用其译文。

## 当前状态

- 已实现基于 **Gemini 官方 Batch API** 的批量翻译流水线脚本：`batch_translate.py`（使用官方 `google-genai` SDK 与 `gemini-3.1-flash-lite`）。
- 支持 SQLite 缓存、断点续传、SHA-256 增量更新与自动垃圾回收。
- 集成 CK3 语法结构化 Token 校验器（`ck3_validator.py`）。
- Python 依赖由 `uv` 和 `pyproject.toml` 管理。

## 运行批量翻译流水线

在开始前，请确保已设置 `GEMINI_API_KEY` 环境变量，并通过 `uv sync` 安装了依赖。

### 1. 演练与扫描（不调用 API）
检查英文源文件解析情况及需要翻译的条目数：
```powershell
uv run python batch_translate.py --dry-run
```

### 2. 执行官方 Batch 异步翻译任务
提交批量翻译任务到 Google 后台：
```powershell
uv run python batch_translate.py --model gemini-3.1-flash-lite
```

### 3. 检查 Batch 任务运行状态
由于官方 Batch API 在云端异步后台运行（通常耗时 30 分钟到数小时），你可以随时运行以下脚本查看当前任务进度与状态：
```powershell
uv run python check_batch_status.py
```

### 运行时间与费用说明
- **预估运行时间**：本地脚本提交仅需数秒；任务在 Google 云端异步后台执行，通常耗时 **30 分钟到数小时**不等，不会阻塞你的本地电脑。
- **预估费用**：由于启用了官方 **Gemini Batch API（50% 折扣）**，全量翻译的总费用直接减半，降至 **约 $0.90 USD**（远低于 $2 预算上限）。
- **支持增量与断点续传**：脚本基于 SQLite 数据库（`translation_cache.db`）和原文 SHA-256 Hash 记录翻译状态。已翻译且原文未变的条目自动跳过（0 成本复用缓存）。
- **自动垃圾回收**：启动时会自动清理 SQLite 中在当前英文源文件里已被删除的“孤儿 Key”。
- **输出结果**：翻译完成后，所有生成的 `l_simp_chinese.yml` 文件将自动输出到 `output/localization/simp_chinese/` 目录下，结构与源模组完美对齐。

## 参考资料

- **Paradox CK3 Wiki (Localization)**: [https://ck3.paradoxwikis.com/Localization](https://ck3.paradoxwikis.com/Localization) (官方本地化语法、变量、格式化标签与命令参考)
- **目标英文模组路径** (`Lux Renata`): `E:\Platform\Steam\steamapps\workshop\content\1158310\3637096776`
- **参考中文汉化路径**: `E:\Platform\Steam\steamapps\workshop\content\1158310\3640642306`

目标模组约有 863 个英文本地化文件、264,649 条记录。所有记录的 value 合计约 9,077,161 个字符、9.13 MB；重复 key 需要检查，不能默认删除。旧汉化与目标有部分 key 重叠，但当前目标是全量重新翻译。
