---
name: multi-database-federated-search
description: Reconcile local scholarly database exports and saved API responses with auditable per-field provenance, screening, coverage gaps, and deterministic replay.
---

# 多库联合检索与证据溯源

适用本地授权导出、留存响应与随附论文；**只读 `/input`，不联网、不绕限、不推断未提供全文、不声明全网最新覆盖**。保留 `case_id` 与原输出契约，证据优先于标签。

每次命令行分页输出严格封顶 **`<= 3200` 字符**，最终答复简报封顶 **`<= 400` tokens**（`<= 2500` 字符）。**所有 Python 命令加 `-B`**；每块首行自举环境变量，不依赖跨块 shell 状态或目录切换。

---

## Turn 0/1 · 初始化、盘点与骨架预填

单入口自举盘点（落盘保底 `result.json`、`state.json`、`partial_diagnostics.json`，预填 `search_plan_skeleton.json`、`screening_payload_skeleton.json`、`skeleton_hints.json` 与 `draft_scaffold.md`）：

```sh
export S=/skills/weekly-skill I=/input W=/app/work O=/app/output
python3 -B "$S/scripts/skill_runner.py" inventory --work "$W" --input "$I" --output "$O" --bootstrap
python3 -B "$S/scripts/skill_runner.py" inspect --work "$W" --summary --max-chars 3200
python3 -B "$S/scripts/skill_runner.py" inspect --work "$W" --list --max-chars 3200
python3 -B "$S/scripts/skill_runner.py" inspect --work "$W" --faults --max-chars 3200
python3 -B "$S/scripts/skill_runner.py" inspect --work "$W" --workflows --max-chars 3200
```

分页检索可用：`--hints`、`--skeleton`、`--source A001`、`--record R01`、`--search TERM`、`--regex PAT`、`--offset 20`、`--limit 20`、`--max-chars 3200`、`--ref-graph`、`--include-references`。受控只读命令行留痕：

```sh
export S=/skills/weekly-skill I=/input W=/app/work O=/app/output
python3 -B "$S/scripts/skill_runner.py" tool --work "$W" -- wc -l "$I/task.md"
```

---

## Turn 2 · 编写与锁定检索计划

基于 `$W/search_plan_skeleton.json` 与 `$W/skeleton_hints.json`（用 `inspect --hints` / `--skeleton` 或 `head -c 2800` 读，无需直读 `$S/config`）完善 `$W/search_plan.json`（严禁照抄 `examples/minimal_case_replay.json`）：

- 工单若给出 `research_question`、`base_boolean_query`、`topic_terms`、`exclusion_terms`、`inclusion_criteria`、`exclusion_criteria`，原样保留。
- 顶层与每条 `db_dialect_queries` 必须给出真实 `anchor` 与原文逐字 `quote`。
- 各库方言须合法且互异：`crossref` (`query.bibliographic=`)、`europepmc` (`TITLE_ABS:`)、`pubmed` (`[tiab]`)、`openalex` (`search=`)、`scopus` (`TITLE-ABS-KEY(`)、`arxiv` (`all:`)、`local_bib_ris` (`local title`)、`publisher` (`title`)。
- 概念/算符受限降级须在 `scope_degradation_note` 说明；严禁混用 `published_year` 与 `indexed_date`。
- `separate_publication_and_index_dates`、`preserve_field_conflicts`、`collision_arbitration` 设为 `true`，`dedup_merge_policy.keys` 覆盖全部规则键。

```sh
export S=/skills/weekly-skill I=/input W=/app/work O=/app/output
python3 -B "$S/scripts/skill_runner.py" plan --work "$W" --plan "$W/search_plan.json"
```

若 `exit 2`，读 `$W/plan_errors.json` 一次性修复全部阻塞项后重跑 `plan`。

---

## Turn 3 · 执行去重归并并核查冲突簇

```sh
export S=/skills/weekly-skill I=/input W=/app/work O=/app/output
python3 -B "$S/scripts/skill_runner.py" execute --work "$W"
python3 -B "$S/scripts/skill_runner.py" inspect --work "$W" --clusters --max-chars 3200
python3 -B "$S/scripts/skill_runner.py" inspect --work "$W" --conflicts --max-chars 3200
```

`execute` 默认执行快照回滚哈希复验并刷新簇级 `$W/screening_payload_skeleton.json` 与 `$W/draft_scaffold.md`。L1 强标识合并，L2 标题相似度 `>= 0.90` 且首作者姓氏交集（年差 `<= 2`），同名异 DOI 转仲裁；字段按 `source_priority_order` 取非空并保留全部冲突。

---

## Turn 4 · 编写筛选依据并一键续跑到签发

基于 `$W/screening_payload_skeleton.json`（`inspect --skeleton` 可读，符合 `schemas/screening_payload.schema.json`）写 `$W/screening_payload.json` 与 `$W/draft.md`：

- `included_rationales` / `excluded_rationales` / `arbitration_items` 按 `disposition` 一簇一项，给真实 `evidence_anchor` 与逐字 `evidence_quote`。
- `workflow_responses` 全覆盖；`source_gap_disclosures` 完整披露所有 `boundary` 故障；`uncertainty` 非空（`contract_values` 勿填 `status`，由签发自动管理）。
- `claims` 覆盖 `query_and_dialect_planning`、`source_inventory_and_faults`、`normalization_and_dedup`、`field_provenance_and_conflicts`、`screening_ranking_and_coverage`、`boundaries_and_replay` 六类并满足守恒：
  `total_raw_candidates = total_canonical_works + within_batch_dedup_merged_count + corrupt_or_unparseable_count`；
  `total_canonical_works = included_count + excluded_count + arbitration_count = single_source_only_count + multi_source_corroborated_count`。

```sh
export S=/skills/weekly-skill I=/input W=/app/work O=/app/output
python3 -B "$S/scripts/skill_runner.py" run-auto --work "$W" --payload "$W/screening_payload.json" --draft "$W/draft.md" --resume-from reconcile --append-missing-claims
python3 -B "$S/scripts/skill_runner.py" status --work "$W" --max-chars 3200
```

遇 `exit 2` 查 `$W/gate_report.json` / `*_errors.json`，修复后 `--resume-from <step>` 续跑（或 `--rollback-to <step>` 回滚）。签发通过后已自动同步刷新 `$O/final_reply_brief.md`、`$W/partial_diagnostics.json` 与 `$W/state.json`；**严禁向输出写 `.jsonl`/`.ris`/`.tsv`/`.xml`**。

---

## 常见异常处置

| 信号 | 处置规范 | 信号 | 处置规范 |
|---|---|---|---|
| 空结果 | 说明 `retrieval_scope` 勿伪造命中 | 限流 / 超时 | 保留重试状态与末页盲区，保持 `partial` |
| 撤稿 / 同名异著 | 标明 `ARBITRATION_REQUIRED` | 损坏 / 扫描件 | 计入原始候选与边界披露，勿推断全文 |
| 出版 vs 收录年冲突 | 分列双时钟并引用原文 | 简报超预算 | 精简声明后重跑 `--resume-from compile` |

最终仅向用户回传 `$O/final_reply_brief.md` 与其中 6 条路径（`<= 400` tokens），存在边界缺陷时严禁宣称 `complete`。
