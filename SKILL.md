---
name: multi-database-federated-search
description: Reconcile local scholarly database responses with auditable per-field provenance, screening, coverage gaps and replay.
---
# 多库联合检索
适用本地授权导出、留存响应和论文。
目标是可回溯的筛选集。
只读 /input，不联网，不上传。
不得绕限、推断全文或声明全网最新。
保留 case_id 和原契约。
证据优先于标签。
## Step 0 · 读工单
```sh
export S=/skills/weekly-skill
export I=/input
export W=/app/work
export O=/app/output
ls -la "$I"
cat "$I/task.md"
cat "$I/case.json"
```
大文件按段读。
先记范围、问题、授权、交付字段。
预算 64 次请求，900 秒。
防 4096 token 截断。
单次写盘少于 2500 tokens。
长数组分批拼接后校验。
禁止把整份响应贴回对话。
脚本使用 python3 -B。
下文函数在同一 shell 定义。
新 shell 重设变量与函数。
```sh
step() {
  name="$1"
  shift
  python3 -B "$S/scripts/$name.py" --work "$W" "$@"
}
```
## Step 1 · 盘点
```sh
step search_inventory --input "$I" --case "$I/case.json" --task "$I/task.md" --output "$O"
cat "$W/search_digest.md"
step inspect_sources --list
step inspect_sources --faults
step inspect_sources --workflows
step inspect_sources --ref-graph
```
早期 partial 已落盘。
只按真实资产编号取证。
按需组合以下过滤器。
- --source A001
- --record R01
- --search keyword
- --regex PAT
- --offset 20
- --limit 20
- --max-chars 6000
零命中先看 retrieval_scope。
改短关键词，核对缺页和权限。
--include-references 只作追踪。
可用 step tool_runner -- wc -l "$I/task.md" 留痕。
## Step 2 · 写检索计划
按 schemas/search_plan.schema.json
写 "$W/search_plan.json"。
结构可看 examples/minimal_case_replay.json。
不得复制示例答案。
若工单已给以下字段，保持一致。
- research_question
- base_boolean_query
- topic_terms
- exclusion_terms
- inclusion_criteria
- exclusion_criteria
用 AND / OR / NOT 和括号。
多词短语加双引号。
排除词另列，保留同义扩展依据。
顶层 anchor + quote 引协议正文。
每库写 db_dialect_queries 一项。
填 source_db 和 dialect_query。
mapped_fields 与 synonyms_expanded 用数组。
pagination_or_quota_limit 写页界和额度。
boolean_equivalence_note 说明等价性。
失真写 scope_degradation_note 和限制。
每项也要 anchor + quote。
库 | 推荐入口
---|---
crossref | query.bibliographic=
europepmc | TITLE_ABS:
pubmed | [tiab]
openalex | search=
scopus | TITLE-ABS-KEY(
arxiv | all:
local_bib_ris | local title
publisher | title
只描述授权范围内的查询。
separate_publication_and_index_dates 设 true。
fault_retry_policy 写退避与停止条件。
dedup_merge_policy.keys 取 config 首份规则的 keys。
source_priority_order 数组覆盖各库。
preserve_field_conflicts 和 collision_arbitration 均为 true。
```sh
step query_and_dialect_auditor --plan "$W/search_plan.json"
```
## Step 3 · 合并
```sh
step federated_dedup_and_merge
step federated_dedup_and_merge --rollback-verify
step inspect_sources --clusters
step inspect_sources --conflicts
```
L1 看 DOI、PMID、PMCID、OpenAlex、Scopus、arXiv 与关系。
L2 标题相似度至少 0.90，姓氏有交集。
已知发表年差至多两年。
同名异 DOI 留待仲裁。
逐字段按库优先级取非空值。
published_year 用出版时钟。
indexed_date 只作收录时钟。
检查 coverage_and_provenance.json。
逐库对比独有、重叠、缺失率和故障。
不要手算排名或改簇。

## Step 4 · 筛选依据

按 schemas/screening_payload.schema.json
写 "$W/screening_payload.json"。
读取 merged_search_results.json 的 clusters。
按 disposition 一条一项。

- INCLUDED → included_rationales
- EXCLUDED → excluded_rationales
- ARBITRATION_REQUIRED → arbitration_items

每项给 canonical_work_id 和 rationale。
evidence_anchor 用本簇 R 编号。
evidence_quote 逐字引题名或摘要。
解释冲突双方与人工复核动作。
workflow_responses 按 id 给 answer、anchor、quote。
source_gap_disclosures 完整列出 boundary 对象。
uncertainty 非空数组，contract_values 填自定义字段。
claims 各含 id、text、anchors、category。
以下六类都要有。

- query_and_dialect_planning
- source_inventory_and_faults
- normalization_and_dedup
- field_provenance_and_conflicts
- screening_ranking_and_coverage
- boundaries_and_replay

原始数 = 规范数 + 合并数 + 损坏数
规范数 = 纳入 + 排除 + 仲裁
规范数 = 单库独有 + 多库互证

```sh
step screening_and_evidence_reconciler --payload "$W/screening_payload.json"
```

## Step 5 · 编译

写 "$W/draft.md" 概括决策与局限。
需要时追加 --projection '{"custom":"$.summary"}'。

```sh
step contract_compiler --case "$I/case.json" --output "$O" --draft-report "$W/draft.md" --append-missing-claims
```

## Step 6 · 签发

```sh
step consistency_auditor --case "$I/case.json" --output "$O"
cat "$O/final_reply_brief.md"
```

退 2 查 gate_report.json 或 *_issues.json。
修上游后重跑下游。退 0 也可能为 partial。

异常 | 处置
---|---
空结果 | 说明检索范围
限流 | 记重试与剩余盲区
未授权 | 保留缺口
超时 | 标末页
撤稿 | 仲裁
同名 | 分立
年冲突 | 查两端
损坏 | 计入原始数
扫描件 | 标缺文本层
断链 | 重取正文

只回传 brief 与其中六条路径，最多 400 tokens。
