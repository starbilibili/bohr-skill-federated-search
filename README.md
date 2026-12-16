# 多数据库联合检索

从库响应到可复核的筛选集。Python 3.9+，无必装依赖，无账号、外部服务或网络请求。
进入包目录，运行 `python3 -B examples/run_minimal_demo.py`。自检用 `python3 -B scripts/self_check.py`。
两者均接受 `--stdlib-only`。默认还可尝试已装的 PDF 读取器。

## 一个批次

```sh
export S=/skills/weekly-skill I=/input W=/app/work O=/app/output
python3 -B "$S/scripts/search_inventory.py" --work "$W" --input "$I" --case "$I/case.json" --output "$O"
# 按 SKILL.md 从协议与原文写入 search_plan.json
python3 -B "$S/scripts/query_and_dialect_auditor.py" --work "$W" --plan "$W/search_plan.json"
python3 -B "$S/scripts/federated_dedup_and_merge.py" --work "$W"
python3 -B "$S/scripts/federated_dedup_and_merge.py" --work "$W" --rollback-verify
# 逐条写入 screening_payload.json 和 draft.md
python3 -B "$S/scripts/screening_and_evidence_reconciler.py" --work "$W" --payload "$W/screening_payload.json"
python3 -B "$S/scripts/contract_compiler.py" --work "$W" --case "$I/case.json" --output "$O" --append-missing-claims
python3 -B "$S/scripts/consistency_auditor.py" --work "$W" --case "$I/case.json" --output "$O"
```

每批使用独立且互不嵌套的目录。工单与协议决定语义，当前版本只处理本地响应。
只读核对用 `python3 -B "$S/scripts/inspect_sources.py" --work "$W" --clusters`。
不要把摘要当作全量清单。按 next 分页，过长摘录回到工作区原件核对。
输出契约支持本地引用、组合类型和投影，不解析远端引用。未知注解由人工检查。

## 交付与复核

| 输出 | 复核方式 |
|---|---|
| result.json | case_id 与原契约优先，封闭契约只留许可字段 |
| report.md | 七节报告，按论断编号和原始锚点核验 |
| federated_search_results.csv | 一行一簇，含排名、排除或仲裁原因 |
| dedup_and_provenance_audit.csv | 一行一个原始条目，含损坏项 |
| tool_trace.json | 命令、时间与摘要，复跑前设置四个环境变量 |
| final_reply_brief.md | 最终状态、范围与路径 |
| coverage_and_provenance.json | 原始响应片段、字段选择、缺失率和重叠矩阵 |
| repro_federated_search.py | 独立重算归并指纹，运行 python3 -B -I "$O/repro_federated_search.py" |

复跑脚本嵌入处理过的记录，仍须按原数据授权保管，不能公开真实批次。
快照与工具输出保留在工作区，回滚验证只在临时目录还原。
状态 partial 时查 gate_report.json、来源问题及不确定性。修复输入须新开批次。
只有修复摘要且候选及其余文件未变时，可直接重跑签发步骤。
默认解析可选用本机 PDF 后端，复杂加密、图像层、缺字、无效格式和非标准布局可能无法提取。
无 OCR。大批量模糊配对最坏为平方复杂度。相似度、命中和库数不能替代科学质量判断。
维护时同步更新 config、schemas、resources 和示例，重跑双模式自检。
