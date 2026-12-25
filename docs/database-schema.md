# 数据库 Schema 与翻译判定流程

本文记录 `translation_cache.db` 的当前结构，以及流水线"判断一条记录要不要翻译、结果怎么回写"的完整逻辑。最后附有人工标注（待实现）的设计草案。

> 对应代码：`luxloc/pipeline/batch_translate.py`、`luxloc/core/apply_results.py`、`luxloc/pipeline/direct_translate.py`、`luxloc/pipeline/watch_batch.py`、`luxloc/core/job_store.py`、`luxloc/pipeline/retry_failed.py`。文中的行号以当前工作区为准，改代码后请同步本文。

## 1. 概览

- 存储：项目根目录下的 SQLite 文件 `translation_cache.db`（可用 `--db-path` 覆盖）。
- 表：`translations`（每行一个 CK3 本地化条目）、`batch_jobs`（Batch 任务审计），以及按需创建的 `retranslation_log`（按 key 上下文重译记录，见 3.2）。
- 建表入口：
  - `translations`：`batch_translate.init_db()` 与 `apply_results.init_db()` 各有一份相同的 `CREATE TABLE IF NOT EXISTS`（两处重复，改结构要同时改）。
  - `batch_jobs`：`job_store.connect()`。
  - `dashboard_server.fetch_entries()` 还会顺手建索引 `idx_translations_status`。
- 数据库是**缓存 + 状态机**，不是源文件的镜像：源文件里新增的 key、被删除的 key、被修改的原文，都靠"扫描源文件 ↔ 对比数据库"来同步。

## 2. `translations` 表

```sql
CREATE TABLE IF NOT EXISTS translations (
    file_path       TEXT,              -- 源文件相对路径（相对 --source-root，POSIX 分隔符），如 achievements_l_english.yml
    key             TEXT,              -- 本地化 key，如 ACHIEVEMENT_GROUP_easy_achievements
    version         TEXT,              -- key 后冒号里的版本号（如 "0"），源文件没写则为空串
    source_text     TEXT,              -- 英文原文（ENTRY_PATTERN 捕获的原始值，\n 等转义保持原样）
    source_hash     TEXT,              -- source_text 的 SHA-256 十六进制摘要，用于判断原文是否变化
    translated_text TEXT,              -- 当前译文；fallback / missing / pending / 无自然语言时等于原文
    status          TEXT,              -- pending | success | fallback | missing（含义见下表）
    retry_count     INTEGER DEFAULT 0, -- 该行已被提交翻译的次数（仅 batch_translate 会 +1）
    PRIMARY KEY (file_path, key)
);

CREATE INDEX IF NOT EXISTS idx_translations_status ON translations(status);
```

### 2.1 各列说明

| 列 | 说明 |
| --- | --- |
| `file_path` | 是**英文源文件**的相对路径，不是 `output/` 下的中文路径。回写 YAML 时由 `apply_results` 把它替换成 `*_l_simp_chinese.yml`。 |
| `key` | 源文件中的本地化 key。与 `file_path` 一起构成主键，所以同一个 key 在不同文件里是两条独立记录。 |
| `version` | 只用于回写 YAML 时还原 `KEY:0 "..."` 这种带版本后缀的格式，不参与判定。 |
| `source_text` | 原文。是 `source_translations` 映射的 key：**相同 `source_text` 的所有行共享同一份译文**。 |
| `source_hash` | 查询缓存时与 `source_text` 一起匹配。hash 不匹配等价于"这是一条全新记录"。 |
| `translated_text` | 只有 `success` 时保证是真正的译文；其他状态都等于原文（`pending` 只是占位）。 |
| `status` | 见 2.2。 |
| `retry_count` | `batch_translate` 提交时对选中行 +1（新行从 1 开始）。`apply_results` 回写时沿用旧值，不重置。`direct_translate` 不读也不写它。 |

### 2.2 状态含义与流转

| 状态 | 含义 | 何时写入 |
| --- | --- | --- |
| `success` | 已有一条可用译文（或原文本身没有需要翻译的自然语言） | apply 校验通过；或原文去掉占位符后没有英文字母；或 apply 时本次结果没覆盖到该行、但上次同 hash 的 `success` 被保留 |
| `pending` | 已包含在某个已提交的 Batch 任务里，等待结果 | `batch_translate` 提交前把选中行置为 `pending`（只有它这么做） |
| `fallback` | 模型返回了译文，但 `ck3_validator.validate_translation()` 没通过，译文退化为原文 | apply 时候选译文校验失败 |
| `missing` | 没有任何可用候选译文 | apply 时候选缺失，且不是可保留的旧状态；或旧状态是 `pending` 却在本批结果里没出现 |

流转关系（箭头上的条件）：

```
（不在库中）
   │ batch_translate 选中并提交
   ▼
 pending ──apply：有候选且校验通过──────────────▶ success
   │
   ├─apply：有候选但校验失败──────────────────▶ fallback ──重新选中并提交──▶ pending
   │
   └─apply：无候选────────────────────────────▶ missing ──重新选中并提交──▶ pending

 success ──原文被修改（hash 变化）──▶ 下次扫描视为新条目 ──提交──▶ pending
 fallback / missing ──原文被修改──▶ 下次扫描仍会选中 ──提交──▶ pending
```

`success` 是终态：**只要 hash 没变，流水线不会再碰它**（没有"重新检查 success"的开关）。

### 2.3 实际数据规模（量级参考）

- 约 19.1 万行，覆盖 788 个源文件；`success` 约 19.14 万，`fallback` 15 条。
- 只有约 13.9 万条**唯一 `source_text`**：约 2.2 万条原文被多个 key 共享，最多的 `$DEFAULT_TITLE_NAME_ARTICLE$` 有 2,534 个 key，`the ` 有 1,748 个 key。这是后文"按原文去重"和"标注粒度"问题的根源。

## 3. `batch_jobs` 表

```sql
CREATE TABLE IF NOT EXISTS batch_jobs (
    job_id TEXT PRIMARY KEY,              -- Gemini Batch 任务名，形如 batches/xxxx
    model TEXT,
    status TEXT,                          -- PENDING | RUNNING | CANCELLING | CANCELLED | SUCCEEDED | FAILED | EXPIRED
    created_at TEXT, updated_at TEXT,     -- UTC ISO 时间
    chunk_count INTEGER DEFAULT 0,        -- 提交的请求数
    unique_source_count INTEGER DEFAULT 0,-- 提交的唯一原文数
    row_count INTEGER DEFAULT 0,          -- 被置为 pending 的行数
    estimated_prompt_tokens INTEGER DEFAULT 0,
    estimated_output_tokens INTEGER DEFAULT 0,
    estimated_cost_usd REAL DEFAULT 0,    -- 提交前的预估值
    prompt_tokens INTEGER DEFAULT 0,      -- 回写后来自 API usage 的实际值
    output_tokens INTEGER DEFAULT 0,
    thought_tokens INTEGER DEFAULT 0,
    actual_cost_usd REAL DEFAULT 0,       -- 按 job_store.MODEL_PRICING 计算
    ok_chunks INTEGER DEFAULT 0,
    failed_chunks INTEGER DEFAULT 0,
    parse_failed_chunks INTEGER DEFAULT 0,
    result_path TEXT,                     -- 本地保存的结果 JSONL 路径
    error TEXT
);
```

- `luxloc/pipeline/batch_translate.py:402` 创建记录（提交成功后）。
- `luxloc/pipeline/watch_batch.py:82-84`、`luxloc/web/dashboard_server.py:106-108` 在轮询时同步 `status`。
- `luxloc/core/apply_results.py:423-446` 在回写时填入 token、费用、chunk 统计、`result_path`。
- 用途：面板展示任务历史、`get_active_jobs()` 防止重复提交、成本审计。

### 3.2 `retranslation_log`（按 key 上下文重译记录）

由 `luxloc/quality/retranslate_unresolved_shared_sources.py`（`cli.py retranslate-unresolved-shared`）在第一次真正回写结果时创建；`apply_results` / `apply-rules` 不会碰它。

```sql
CREATE TABLE IF NOT EXISTS retranslation_log (
    file_path   TEXT NOT NULL,
    key         TEXT NOT NULL,
    source_hash TEXT NOT NULL,   -- 按原文 hash 记录，原文变化后旧记录不再拦截
    old_text    TEXT,            -- 重译前的译文
    new_text    TEXT,            -- 重译后的译文
    bucket      TEXT,            -- 来源桶：name_particle / whitespace_fragment / affix_key / function_word_homonym
    model       TEXT,
    created_at  TEXT,            -- UTC ISO 时间
    PRIMARY KEY (file_path, key, source_hash)
);
```

- 作用一：审计——每个被上下文重译的 key 都能看到旧值、新值、模型与时间。
- 作用二：幂等——`collect_targets()` 默认跳过已有同 `(file_path, key, source_hash)` 记录的行；加 `--force` 才重做。
- 重译只更新该 `(file_path, key)` 行的 `translated_text`（`status = 'success'`），并直接修补对应输出 YAML 的那一行，不会扩散到共享同一原文的其他行。

## 4. 判定逻辑（一）：一条记录要不要送去翻译

入口是 `luxloc/pipeline/batch_translate.py:169-282`。整个过程分四步。

### 4.1 扫描源文件，得到"当前有效 key 集合"

- 递归读取 `--source-root` 下所有 `*.yml`，用 `ENTRY_PATTERN` 匹配每条 `KEY:0 "value"`，得到 `(file_path, key, version, source_text, source_hash)`。
- 同时 `init_db()` 并 `prune_db()`：数据库里存在、但源文件中已经不存在的 `(file_path, key)` 会被直接删除（`luxloc/pipeline/batch_translate.py:205-208`）。

### 4.2 逐条判定（`luxloc/pipeline/batch_translate.py:215-242`）

对每个源条目，**严格按以下顺序**判断：

```python
row = SELECT translated_text, status, retry_count
      FROM translations
      WHERE file_path = ? AND key = ? AND source_hash = ?

# 1) 已有同原文的有效译文 → 跳过（缓存命中）
if row is not None and row.status == "success":
    continue

# 2) 原文去掉 CK3 占位符后没有英文字母 → 不需要翻译
if not has_translatable_text(source_text):
    # 直接写成 success，译文 = 原文，retry_count = 0；不调用 API
    upsert(status="success", translated_text=source_text, retry_count=0)
    continue

# 3) 重试次数用尽 → 跳过
retry_count = row.retry_count if row is not None else 0
if retry_count >= max_attempts:          # 默认 3
    continue

# 4) 其余全部进入待翻译列表
items_to_translate.append((file_path, key, version, source_text, source_hash))
```

每一步的隐含结论：

- **hash 不匹配 = 新条目**。`WHERE` 里带了 `source_hash`，原文一改就查不到旧行：旧译文不会被复用，判定时 `retry_count` 按 0 算（步骤 3 不会拦截）。但 `apply_results` 回写时会沿用库里原有的 `retry_count`，所以这个计数不会因改原文而清零。
- **哪些状态会被重新翻译**：`fallback`、`missing`、`pending`、以及库里不存在的行——只要没到重试上限。
- **哪些不会被翻译**：
  - `success` 且 hash 未变（无论译文质量如何，没有任何开关能让它重新进入队列）；
  - `retry_count >= max_attempts` 的 `fallback / missing / pending`（即使还没成功，也永久放弃，直到原文变化或手动改库）；
  - 纯占位符 / 空串 / 纯符号的原文（`has_translatable_text` 为假）。
- `has_translatable_text`（`luxloc/pipeline/batch_translate.py:55-57`）：先用 `TOKEN_PATTERN` 去掉 `$var$`、`[...]`、`#tag`、`#!`、`@icon!`，再看剩下的文本里有没有 ASCII 字母。没有则视为"无需翻译"，直接把原文写成 `success`。

### 4.3 从待翻译列表到 API 请求（`luxloc/pipeline/batch_translate.py:251-335`）

1. **按 `source_text` 去重**，保持首次出现的顺序，得到 `unique_sources`。
2. **分块**（`pack_unique_sources`）：每块累计字符数不超过 `--source-char-budget`（默认 40,000；单条成本按 `len(source) + 3` 计）。
3. 每块生成一条 Batch 请求：`custom_id = chunk_N`，内容是把 `{"0": source0, "1": source1, ...}` 发给模型，要求返回 `[{"id": "...", "text": "..."}]`。
4. **估算成本**（`job_store.estimate_cost`）并检查 `--max-cost-usd`（默认 1.0）；`--dry-run` 到此为止；`--max-requests N` 只取前 N 块。

### 4.4 提交（`luxloc/pipeline/batch_translate.py:347-416`）

1. 预估费用超过 `--max-cost-usd` → 直接报错退出，不发请求。
2. `batch_jobs` 里存在 `PENDING / RUNNING / CANCELLING` 任务且未加 `--force` → 拒绝提交。
3. 对被选中的行执行 upsert：`status = 'pending'`、`translated_text = source_text`、`retry_count = 旧值 + 1`（新行 `retry_count = 1`）。
4. 写 `batch_requests.jsonl` 和 `batch_chunk_map.json`（`custom_id → {数字 id → source_text}`）。
5. 上传并创建 Batch 任务，写入 `batch_jobs`，打印 `Batch job created successfully`。`cli.py translate` 看到这行后会启动 `luxloc/pipeline/watch_batch.py`。

`luxloc/pipeline/direct_translate.py` 是同一套判定（`luxloc/pipeline/direct_translate.py:70-80`）的同步版本，区别有三点：不检查也不递增 `retry_count`（因此没有 3 次上限）、不把行置为 `pending`、对无自然语言的条目直接跳过而不是写入 `success`。它同样覆盖 `batch_chunk_map.json`。

## 5. 判定逻辑（二）：结果怎么回写

入口是 `apply_results.apply_results()`（`luxloc/core/apply_results.py:305-453`），每次 apply 都会**遍历当前所有源条目并重算每一行的状态**，不只是本次提交的那些。

### 5.1 解析结果文件

- 每行一条 `custom_id` + 模型响应；用 `parse_json_payload` 兼容 markdown 包裹、格式损坏等。
- 当前格式（`chunk_map[custom_id]` 是 `id → source` 字典）：
  - 响应是 `[{"id": "0", "text": "..."}]` 数组 → 按 id 找到 `source_text`，得到 `source_translations[source] = translation`。
  - 响应是 `{"0": "..."}` 对象 → 同样按 id 映射到 `source_text`，写入 `source_translations`。
- 旧格式（`chunk_map[custom_id]` 是列表或缺失、响应是 `{key: translation}` 对象）→ 写入 `key_translations[key] = translation`。
- 当前流水线实际只会产生 `source_translations`；`key_translations` 仅用于兼容旧结果文件。

### 5.2 逐条决定最终状态（`luxloc/core/apply_results.py:360-397`）

```python
forced = forced_translation(key, source_text)   # luxloc/core/translation_rules.py 的确定性规则
candidate = source_translations.get(source_text)
if candidate is None:
    candidate = key_translations.get(key)       # 仅旧格式结果才有

if forced is not None:
    status, final_text = "success", forced      # 规则优先于模型结果，不经过校验
elif candidate is not None:
    valid, _ = validate_translation(source_text, candidate)
    if valid:  status, final_text = "success",  candidate
    else:      status, final_text = "fallback", source_text
else:
    prev = existing.get((file_path, key))       # apply 开始时加载的旧快照
    if prev and prev.hash == s_hash and prev.status == "success":
        status, final_text = "success", prev.text         # 保留旧译文
    elif prev and prev.hash == s_hash and prev.status in ("fallback", "missing"):
        status, final_text = prev.status, prev.text       # 保留旧状态
    elif prev and prev.hash == s_hash and prev.status == "pending":
        status, final_text = "missing", source_text       # 提交了但结果里没有它
    else:
        status, final_text = "missing", source_text       # 新行 / 原文已变
```

之后 `INSERT OR REPLACE` 写回整行（`retry_count` 取旧快照里的值，没有则 0），并在输出的 `*_l_simp_chinese.yml` 写入 `final_text`（格式为 ` KEY:0 "译文"`，无版本号时为 ` KEY: "译文"`）。因此 **`fallback` 和 `missing` 的条目在 YAML 里是英文原文**。

**确定性规则层（`luxloc/core/translation_rules.py`）**：在模型候选之前生效，命中时 `status = success` 且**不经过 `validate_translation`**（规则值可能带 `$...$` 变量，走校验会被判 fallback）。目前两条规则：

1. **冠词碎片**：key 以 `_article` 结尾且原文去掉空白/转小写后是 `the`、`to`、`l'`、`a`、`an` 之一 → 强制写 `$articleblank_article$`（官方简中做法：中文没有冠词，游戏把它拼在头衔/地名前后）。
2. **结构 key 的官方参考**：`dynnpat_*` / `dynnp_*` 人名粒子 key，以及 `*_prefix` / `*_suffix` / `*_postfix` 词缀 key，若官方简中存在同名 key、官方英文原文与本条 `source_text` 相同（去首尾空白、忽略大小写），则采用官方简中译文。官方本地化目录默认是 CK3 安装目录下的 `game/localization`（需同时有 `english/` 与 `simp_chinese/`），可用环境变量 `CK3_VANILLA_LOC_ROOT` 或 `--vanilla-root` 覆盖；目录不存在或加 `--no-reference` 时只启用规则 1，不影响流水线运行。

新出现的条目仍会被扫描并送翻，但回写时会被规则覆盖；已有缓存用 `uv run python cli.py apply-rules`（`--dry-run` 只预览，`--rebuild-output` 顺带从 DB 全量重建输出 YAML，不调用 API、幂等）离线应用。`luxloc/quality/triage_shared_sources.py` 会把规则已处理的行和 `retranslation_log` 里已重译的行一起从“剩余待处理”中扣除。

### 5.3 判定表

| 命中确定性规则？ | 本次结果里有候选？ | 校验 | 旧快照（同 hash） | 最终 status | 最终 translated_text |
| --- | --- | --- | --- | --- | --- |
| 是（`_article` 冠词，或结构 key 命中官方参考） | 任意 | 跳过 | 任意 | `success` | 规则值（`$articleblank_article$` 或官方简中译文） |
| 否 | 有 | 通过 | 任意 | `success` | 新译文 |
| 否 | 有 | 失败 | 任意 | `fallback` | 原文 |
| 否 | 无 | — | `success` | `success` | 旧译文（保留） |
| 否 | 无 | — | `fallback` | `fallback` | 旧值（原文） |
| 否 | 无 | — | `missing` | `missing` | 旧值（原文） |
| 否 | 无 | — | `pending` | `missing` | 原文 |
| 否 | 无 | — | 不存在 / hash 不同 | `missing` | 原文 |

### 5.4 收尾（`luxloc/core/apply_results.py:403-453`）

- 删除数据库中源文件里已经不存在的行（与 `prune_db` 同一目的）。
- 重写 `output/localization/simp_chinese/**` 下所有 YAML，并调用 `write_descriptor()`。
- 传入 `job_id` 时把 token、费用、chunk 统计写回 `batch_jobs`。
- 有 chunk 级错误时写 `apply_errors.log`。

## 6. 端到端流程与自动重试

```
cli.py translate
  └─ luxloc/pipeline/batch_translate.py      扫描 → 判定 → 去重分块 → 估算/预算 → 置 pending → 提交 Batch
       └─ luxloc/pipeline/watch_batch.py     每 30s 轮询；SUCCEEDED 时：
            ├─ 下载结果到 batch_results_downloaded.jsonl
            ├─ apply_results()   合并结果、重写 YAML、更新 batch_jobs
            └─ 若 missing + fallback > 0 且未加 --no-auto-retry：
                 retry_failed.submit_retry()  （分块预算降到 15,000，预算 $1.0，max_attempts 3）
                 对新任务继续轮询（回到 watch 循环）
```

面板的"下载并生成 YAML"（`/api/download`）与 `luxloc/pipeline/download_batch_results.py` 做的是同样的下载 + `apply_results` + 自动 retry，只是手动触发。

### 示例 1：全新条目

1. 源文件新增 `FOO:0 "Hello"`，库中没有该行。
2. `translate`：不在库中 → 选中 → 写入 `pending, retry_count=1`，随批次提交。
3. 结果返回 `你好`：校验通过 → `success`，`retry_count=1`。
4. 再次 `translate`：`success` 且 hash 匹配 → 跳过。

### 示例 2：校验一直失败的条目

1. 选中并提交 → `pending, retry_count=1`。
2. 结果校验失败 → `fallback, retry_count=1`，YAML 写入英文原文。
3. `watch_batch` 发现 `fallback` 非零 → 自动提交重试（分块更小）→ `pending, retry_count=2`。
4. 再次失败 → `fallback, retry_count=2` → 再自动重试 → `pending, retry_count=3`。
5. 再次失败 → `fallback, retry_count=3`；下一轮 `batch_translate` 判定 `retry_count >= 3` → 跳过，不再重试。

### 示例 3：原文被修改

1. `BAR` 原本是 `success, retry_count=1`，英文原文被作者修改。
2. 下次 `translate`：带 hash 的查询查不到 → 视为新条目（即使旧行 `retry_count` 已是 3 也不会被步骤 3 拦截）→ 提交，置 `pending`，`retry_count` 变为旧值 + 1。
3. apply 时按新 hash 正常写入 `success / fallback`。

## 7. 已知边界与陷阱

这些是当前行为的事实，不是 bug 列表；做人工标注/重译前需要知道：

1. **译文按 `source_text` 共享**。19 万行只翻 13.9 万条原文；回写时 `source_translations` 优先于 `key_translations`。同一个英文原文无法针对不同 key 得到不同译文。
2. **重译失败会覆盖已有的好译文**。apply 对"有候选但校验失败"的行直接写 `fallback` + 原文，不保留之前的 `success` 文本。
3. **`success` 没有回头路**。流水线没有任何参数能把 `success` 行重新送去翻译；要重翻只能改库里的 `status`/`source_hash`。`retry_count >= 3` 的 `fallback/missing` 同样被永久跳过。
4. **`apply_results` 与 `batch_translate` 用 `INSERT OR REPLACE` 写整行**。如果给 `translations` 加新列，每次 apply 或写 pending 都会把它重置；人工标注不能放在这张表里，必须独立建表。
5. **`retry_count` 只在 Batch 提交时递增**。`direct_translate` 不受 3 次上限约束，也不会把行标记为 `pending`。
6. **`batch_chunk_map.json`、`batch_requests.jsonl`、`batch_results_downloaded.jsonl` 是全局固定文件名**。任何一次提交/直连都会覆盖它们；如果同时存在未 apply 的 Batch 任务，之后 apply 可能用错 chunk map。人工重译若复用 Batch 流程，需要为每个任务单独保存 chunk map。
7. **面板服务是单线程 `HTTPServer`**（`luxloc/web/dashboard_server.py:211`），在请求处理里跑长耗时任务会阻塞整个面板。

## 8. 设计草案：人工标注表（未实现）

> 以下为讨论中的方案，当前代码和数据库中**不存在**这些对象。确认后再实现并更新本文。

问题 1（标注粒度）的背景：`translations` 按 `(file_path, key)` 存，但翻译按 `source_text` 去重。标"错"时需决定它影响的是一行还是所有同原文的行。

```sql
CREATE TABLE IF NOT EXISTS review_annotations (
    file_path   TEXT NOT NULL,
    key         TEXT NOT NULL,
    source_hash TEXT NOT NULL,              -- 原文变化后旧标注自动失效
    verdict     TEXT,                       -- NULL | 'ok' | 'bad'
    note        TEXT,                       -- 人工备注；重译时可作为纠正提示传给模型
    retranslate INTEGER DEFAULT 0,          -- 1 = 已选中，要求重译
    retranslate_status TEXT,                -- NULL | 'queued' | 'submitted' | 'done' | 'failed'
    previous_translated_text TEXT,          -- 重译前备份，便于对比与回滚
    created_at  TEXT,
    updated_at  TEXT,
    PRIMARY KEY (file_path, key)
);

CREATE INDEX IF NOT EXISTS idx_review_annotations_hash ON review_annotations(source_hash);
```

配套的判定逻辑变化（草案）：

- **标错粒度**：默认只写当前 `(file_path, key)`；UI 根据 `source_hash` 聚合提示"另有 N 条使用相同原文"，可选同时标记。
- **重译对象**：`retranslate = 1 AND retranslate_status IN ('queued', 'failed')` 的行，绕过 `success` 跳过和 `retry_count` 上限，不受 `max_attempts` 限制。
- **重译打包**：默认仍按唯一 `source_text` 去重；勾选"仅重译此条目"时按 key 单独发送（提示词带 key/文件上下文），回写时该 key 优先于 `source_translations`，且不扩散到同原文其他行——这需要修改 `luxloc/core/apply_results.py:360-362` 的候选优先级。
- **重译结果**：`done` 只表示"已重译、待复核"，不自动回到 `ok`；失败时保留 `previous_translated_text`。
