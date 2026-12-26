# 译文质量审计与修正（quality-audit / quality-fix）

## 为什么

早期批量译文可能有错（地名误译、漏译、术语不一致、串行错位等）。逐条人工看 19 万条不现实；把 15.9 万条全部送模型评审又慢又贵。所以流程是：

1. **本地筛查**（不调用 API、不花钱）先按启发式信号把最可疑的行排出来；
2. 只把这些高嫌疑行送给 Gemini 评审，得到分数、问题类型和建议改法；
3. 只把高置信度的改法写回数据库和输出 YAML。

`quality-audit` 只读评审，不改任何译文或 YAML；离线本地 `suspicion_score` 只输出到 CSV/报告，不写数据库。带 `--gemini` 的评审成功结束后会把 Gemini 评分自动写回数据库的独立表 `quality_judgements`（见下文「AI 评分写回」），`quality-fix` 才修改译文库和输出 YAML。分开是为了能分批慢慢评、随时中断续跑、写回前后都能核对和回滚。

## 怎么做

核心循环：**基线抽样 → 修复 → 复验**（先量、再修、再量）。

```powershell
# 0) 基线：随机抽 200 行评分，记录当前 error_rate / severe_rate
uv run python cli.py quality-audit --gemini --judge-sample 200 --seed 42

# 1) 本地筛查（不调用 API）：生成 high_suspicion_rows.csv 等线索清单到 .scratch/quality_audit/
uv run python cli.py quality-audit

# 2) 模型评分高嫌疑清单（付费 API；只写 score 到 quality_judgements，不改译文）：
#    两阶段（先判分，再只对判出问题的行要改法），8 并发，断点续跑
#    默认评整个高嫌疑 CSV；中断后重跑同一条命令会续跑
uv run python cli.py quality-audit --gemini --judge-csv .scratch/quality_audit/high_suspicion_rows.csv --concurrency 8

# 3) 写回修正（只写回 score <= 2 且通过校验的改法；--score-max 3 可放宽到 <=3）
uv run python cli.py quality-fix --score-max 2

# 4) 回归：只重评改过译文的行并更新 DB score，查看分数分布与 error rate
uv run python cli.py quality-audit --gemini --regrade-changed

# 或者复验：换 seed 再抽 200 行，对比错误率是否下降；quality-status 看修复总量
uv run python cli.py quality-audit --gemini --judge-sample 200 --seed 43
uv run python cli.py quality-status
```

这套流程也收录为项目本地 skill：`.opencode/skills/translation-quality-loop/SKILL.md`（供 AI Agent 按步骤执行）。

### 参数说明

- `--gemini`：显式启用付费 Gemini 评分；需配合 `--judge-sample N`、`--judge-csv PATH` 或 `--regrade-changed`。不带 `--gemini` 且不带这些选行参数时只跑免费离线筛查。评分标准：**5 = 准确完整（最好）**，1 = 错误/未翻译（最差）；`error_rate` 统计 `score <= 3`，`severe_rate` 统计 `score <= 2`。
- `--judge-csv PATH`：按 CSV 顺序选行（CSV 由第 1 步离线模式生成，列为 `file_path, key, ...`；评审时内容和译文仍从数据库读取）。
- `--judge-offset N --judge-limit M`（可选）：只评名单的一部分——从第 N+1 行开始评 M 行；例如之前已评过前 1,000 行、想接着评剩下的 6,570 行时用 `--judge-offset 1000 --judge-limit 6570`。不加时默认评整个 CSV。结果文件名带范围，例如 `judge_high_suspicion_rows_1001-7570_gemini-2.5-flash-lite.jsonl`；**不同范围/模型是不同文件，续跑只针对同一 label**。
- `--concurrency N`：并发请求数，默认 4；高嫌疑剩余 6,570 行用 8 约 2–3 分钟。
- **断点续跑**：每完成一块立刻追加 `*.journal.jsonl`；中断后重跑同一条命令会接着评，不会重复花钱。`--no-resume` 强制从头重评。
- `--judge-sample N`：随机抽 N 行评审（`--seed` 固定抽样，默认 42），用于估算整体错误率。只对抽到的行调用 API，不评全量。以前不带 `--gemini` 的写法仍兼容，但推荐显式加上 `--gemini`。
- `--regrade-changed`：配合 `--gemini` 使用；只选“之前有 AI 评分、但当前译文或原文已变化”的行重新评分，写回新 score 并输出分数分布与 error rate，用于改完后的回归验证。改完的译文也可直接对同一随机样本加 `--no-resume` 重评。
- 评审默认模型 `gemini-2.5-flash-lite`（`--model` 可换）。

### AI 评分写回（`quality_judgements`）

- `quality-audit --gemini` 配合 `--judge-sample` / `--judge-csv` / `--regrade-changed` 成功生成 `judge_*.jsonl` 和汇总后，自动把本次评审行的 `score`、`issues`、评分时的原文/译文快照、模型和评分时间写入 `translation_cache.db` 的 `quality_judgements` 表。
- 同一 `(file_path, key)` 重新审计时以最新 `judged_at` 覆盖旧评分；写库失败时评审文件仍保留，命令返回非零退出码。
- Dashboard 刷新时复用同一逻辑导入已有 `judge_*.jsonl`（忽略 `*.journal.jsonl`），按文件时间顺序补齐；页面只把原文和译文快照都与当前词条一致的评分当作当前 AI 评分。
- 该表只保存 AI 评分，不改 `translations` 译文，也不生成 YAML；`corrected` 建议仍只存在评审文件里。

### `quality-fix` 的写回门槛

只写回同时满足以下条件的行：

- `score <= 2`（默认；`--max-score 3` 或 `--score-max 3` 可放宽到 3 分；分数 5 最好、1 最差）；
- `corrected` 非空且与当前译文不同；
- 改法通过 `ck3_validator` 校验（CK3 token/换行保持）；
- 数据库里的原文与评审时一致（源文件改过的行自动跳过）。

写回动作：更新 `translations` 该 `(file_path, key)` 行的 `translated_text`（`status = 'success'`）、记录 `quality_fix_log`、修补 `output/localization/simp_chinese/` 下对应 YAML 的那一行。幂等，重复运行同一份评审结果不会重复改。

`score > 2` 的建议不写库，输出到 `.scratch/quality_fix/pending_review.csv` 供人工决定。

## 查看进度（`quality-status`）

```powershell
uv run python cli.py quality-status
```

只读，汇总数据库、规则层、`retranslation_log`、`quality_fix_log` 和各输出文件，打印一张进度表；`quality-fix` 真正执行写回后也会自动打印这张表。示例：

```
REPAIR STATUS
+---------------------------------------+---------------+
| item                                  | value         |
+---------------------------------------+---------------+
| fixed: _article rule rows             | 1,756         |
| fixed: official reference rows        | 398           |
| fixed: retranslate-unresolved-shared  | 849           |
| fixed: quality-fix (judge score<=2)   | 159           |
| fixed: total unique rows              | 3,162         |
| pending: high-suspicion rows          | 7,547         |
| pending:  - judged                    | 982           |
| pending:  - not judged yet            | 6,565         |
| pending: review suggestions (score>2) | 262           |
| reverted: wrong auto-fixes            | 230           |
| database rows: success / fallback     | 191,445 / 15  |
+---------------------------------------+---------------+
```

- `fixed: total unique rows` 对四类修复取并集去重。
- `pending: high-suspicion rows` 来自 `.scratch/quality_audit/high_suspicion_rows.csv`；`judged` 是与 `judge_*.jsonl`（不含 journal）的交集。

## 本地筛查信号（`high_suspicion_rows.csv`）

离线模式按权重累加 `suspicion_score`，`reasons` 列出命中的信号，按分数从高到低排序：

| 信号 | 权重 | 含义 |
| --- | ---: | --- |
| `misaligned` | 5 | 译文明显过长且无括号注释，疑似串行/错位 |
| `identity_function_word` | 4 | 译文=原文且原文含英文功能词，疑似没翻 |
| `inconsistent_minority` | 3 | 同一原文有多种译文，当前是非主流变体 |
| `leftover_latin` | 3 | 中文译文里残留英文单词（已排除“中文（English）”注释、`#S ...#!` 样式块和白名单词） |
| `number_mismatch` | 3 | 原文与译文中的数字不一致 |
| `official_shorter` | 3 | 有官方简中同名同源对照，译文长度不足官方的 60% 且相似度低 |
| `very_short` | 1 | 原文 ≥30 字符，译文 ≤22%（可能漏译，噪声较大） |

其他离线清单（同目录）：`likely_misaligned.csv`、`inconsistent_minority_rows.csv`、`identity_rows.csv`、`leftover_english_rows.csv`、`all_natural_rows.csv`（全部有自然语言的 success 行，可直接喂给 `--judge-csv` 做全量评审）。

## 输出文件与日志在哪

| 路径 | 内容 |
| --- | --- |
| `.scratch/quality_audit/report.md` / `report.json` | 离线审计报告与汇总 |
| `.scratch/quality_audit/high_suspicion_rows.csv` | 本地高嫌疑排行（含 `suspicion_score`、`reasons`） |
| `.scratch/quality_audit/judge_<label>_<model>.jsonl` | 评审结果：每条含 `score`、`issues`、`corrected`、`corrected_valid` |
| `.scratch/quality_audit/judge_<label>_<model>.json` | 评审汇总：错误率、置信区间、token、费用、延迟、耗时 |
| `.scratch/quality_audit/judge_<label>_<model>.journal.jsonl` | 断点续跑日志（程序用，不要当评审文件读） |
| `.scratch/quality_fix/pending_review.csv` | `score > 2` 的建议改法（未写库） |
| `.scratch/quality_fix/reverted.jsonl` | 误写回后回滚的记录 |
| `translation_cache.db` 表 `quality_fix_log` | 已写回的修复：`file_path, key, source_hash, old_text, new_text, score, issues, model, created_at` |
| `translation_cache.db` 表 `quality_judgements` | 最新 AI 评分：`file_path, key, score, issues_json, source_text, translated_text, model, judged_at` |

## 费用参考（gemini-2.5-flash-lite，实测）

| 范围 | 请求数 | 费用 | 耗时（并发） |
| --- | ---: | ---: | ---: |
| 随机 200 行 | 13–14 | ≈ $0.005 | 7.4 s（4 并发） |
| 高嫌疑前 1,000 行 | 68 | ≈ $0.022 | 20.9 s（4 并发） |
| 高嫌疑剩余 6,570 行 | ≈ 400–450 | ≈ $0.12–0.15 | 约 2–3 分钟（8 并发） |
| 全量 15.9 万行 | ≈ 11,100 | ≈ $4 | 约 1.6 小时（4 并发） |

## 已知注意事项

- 不要手动把 `judge_*.journal.jsonl` 传给 `quality-fix` 或编辑它；`quality-fix` 现在会自动忽略 journal 和没有 `score` 的事件记录。
- 模型评审有少量误判：2.5-flash-lite 判得偏严，`score 3` 里很多是术语/音译偏好；因此默认只自动写回 `score <= 2`，其余进 `pending_review.csv`。
- 高嫌疑清单只覆盖可本地识别的可疑模式；随机抽样里仍有部分严重问题散落在普通行，需要全量评审才能整体覆盖。
- `quality_fix_log` 保留旧值/新值，可用于回滚；回滚脚本可按该表把 `translated_text` 改回 `old_text` 并重新生成输出 YAML。
