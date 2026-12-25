# ADR 002：CK3 Token 校验与确定性翻译规则层

- 状态：已接受
- 日期：2026-12-26

## 背景

早期批次译文出现三类系统性问题：

1. 模型破坏了 CK3 语法（变量、命令、格式标签、图标、换行），需要校验并降级重试；
2. 一些条目不是独立句子而是拼接碎片（`*_article` 冠词 `the `、`dynnpat_*`/`dynnp_*` 人名粒子、`*_prefix/_suffix/_postfix` 词缀），按字面翻译必然出错（如 `the ` → `这 `）；
3. 这类碎片在官方简中里有稳定译法（冠词用空变量 `$articleblank_article$`，粒子用带间隔号的音译），不应让模型自由发挥。

## 决策

1. **Token 校验**（`luxloc/core/ck3_validator.py`）：提取并多重集比较变量 `$...$`、命令 `[...]`、格式标签 `#...#`/`#!`、图标 `@...!` 与换行数量；对可省略的英文语法助手、代词 getter、`Concept`/`Glossary` 文本等做归一化；空译文对非空原文判失败（英文冠词可译空）。
2. **确定性规则层**（`luxloc/core/translation_rules.py`）在模型候选**之前**生效，命中时 `status = success` 且**跳过校验**：
   - **冠词规则**：key 以 `_article` 结尾且原文为 `the/to/l'/a/an`（去空白、忽略大小写）→ `$articleblank_article$`；
   - **官方参考规则**：结构 key（`dynnpat_*`/`dynnp_*` 与 `*_prefix/_suffix/_postfix`）在官方简中存在同名 key、且官方英文原文与本条 `source_text` 一致时，采用官方简中译文。
3. **官方参考只用于结构 key**，不做全量“与官方不同就替换”：随机抽查显示普通条目与官方简中 58% 不同，但多数是合法的措辞差异，自动替换会破坏译文。
4. **离线应用**：`uv run python cli.py apply-rules`（`--dry-run` 预览、`--rebuild-output` 从 DB 全量重建 YAML、`--no-reference` 仅用纯规则），不调用 API、幂等；`apply_results` 集成同一规则层，后续回写不会退回旧译法。
5. **修正 YAML 格式**：输出行统一为 ` KEY:0 "译文"`（无版本号为 ` KEY: "译文"`），修复了此前 `KEY:0: "..."` 多一个冒号的错误。

## 后果

- 已修复：冠词碎片 1,756 行、结构 key 官方参考 227 行（匹配 398 行）。
- 规则依赖本机官方本地化目录（默认 CK3 安装路径，可用 `CK3_VANILLA_LOC_ROOT` 或 `--vanilla-root` 覆盖）；目录缺失时只启用冠词规则。
- 新出现的 `_article` 条目仍会被扫描并送翻一次，回写时被规则覆盖（少量浪费，可接受）。
- 规则无法解决语义依赖上下文的共享短词（如文化名/语言名同形碰撞），这些交给 ADR 003。

## 参考

- `docs/database-schema.md` §5.2
- 代码：`luxloc/core/ck3_validator.py`、`luxloc/core/translation_rules.py`、`luxloc/core/apply_translation_rules.py`、`luxloc/core/apply_results.py:360-380`
