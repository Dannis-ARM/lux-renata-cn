# Lux Renata 翻译成本评估与事实数据 (Cost & Scale Facts)

本文档整理了 Lux Renata 模组本地化全量重新翻译的文本规模、Token 估算及各大模型（Gemini Flash 系列、DeepSeek 系列）API 定价事实（Facts），供其他 Agent 或开发者参考评估。

---

## 1. 文本规模事实 (Text Scale)

- **文件数量**：约 **863 个**英文本地化 `.yml` 文件。
- **条目数量**：约 **264,649 条** localization key-value 记录。
- **文本总量**：英文源文 `value` 字符数共计约 **9,077,161 字符**（约 **9.13 MB**）。
- **重复与覆盖**：存在部分重复 key，且旧版汉化（参考路径：`3640642306`）与目标模组有部分重叠，但本次任务为全量重新翻译。

---

## 2. Token 消耗估算 (Token Estimation)

根据 CK3 本地化 YAML 结构及批量打包请求的设计：

- **输入 Token (Input Tokens)**：
  - 包含：系统提示词（System Prompt）、批量 Key 名、英文源文。
  - 估算范围：**2,000,000 ~ 3,000,000 tokens**（取决于 Prompt 的冗余度和批量打包策略）。
- **输出 Token (Output Tokens)**：
  - 包含：对应的简体中文翻译结果。
  - 估算范围：**1,500,000 ~ 3,000,000 tokens**（中文通常字数/Token比英文略高或相当）。

---

## 3. 模型 API 定价基准事实 (Model Pricing Facts)

### A. Gemini 闪电系列 (Gemini Flash / Flash-Lite)
- **官方参考定价范围**：
  - **Input**：约 `$0.075` ~ `$0.30` / 百万 Token (1M tokens)
  - **Output**：约 `$0.30` ~ `$2.50` / 百万 Token (1M tokens)
- **全量翻译预估总费用**：
  - 约 **`$1.00` ~ `$8.00 USD`**（具体取决于是否命中上下文缓存及所选具体的 Flash/Flash-Lite 版本）。

### B. DeepSeek 系列 (DeepSeek-V3 / DeepSeek-R1 / DeepSeek Chat)
- **官方参考定价范围**：
  - **Input**（含缓存命中优惠）：约 `$0.14` ~ `$0.55` / 百万 Token (1M tokens)
  - **Output**：约 `$0.28` ~ `$2.19` / 百万 Token (1M tokens)
- **全量翻译预估总费用**：
  - 约 **`$1.50` ~ `$10.00 USD`**（若能有效利用 DeepSeek 的 Prompt Cache，输入成本可大幅降低）。

---

## 4. 影响成本的核心变量
1. **批量打包策略 (Batching)**：单条请求 vs 批量打包（JSON / YAML 块打包）。批量打包能显著减少 System Prompt 的重复输入开销。
2. **上下文缓存 (Prompt Caching)**：若每次请求携带大量相同的系统指令或上下文，支持 Cache 的模型（如 DeepSeek、Gemini）可以大幅降低输入成本。
3. **重试与校验损耗**：解析错误或占位符校验失败时的重试开销（预留 20%-30% 的缓冲）。
