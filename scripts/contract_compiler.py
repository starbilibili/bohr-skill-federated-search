from screening_and_evidence_reconciler import *


def csv_text(rows, keys):
    buf = io.StringIO()
    out = csv.writer(buf, lineterminator="\n")
    out.writerow(keys)

    def cell(v):
        s = dump(v) if isinstance(v, (dict, list)) else str(v)
        return "'" + s if s.lstrip().startswith(("=", "+", "-", "@")) else s

    for r in rows:
        out.writerow([cell(r.get(k, "")) for k in keys])
    return buf.getvalue()


def project(schema, base, values, mapping):
    result = dict(base)
    for k, v in values.items():
        require(k not in base or base[k] == v, "reserved " + k)
        result[k] = v
    for key, path in mapping.items():
        v = result
        for k in path.removeprefix("$.").split("."):
            v = v[int(k)] if isinstance(v, list) else v[k]
        require(key not in base or v == base[key], "reserved projection")
        result[key] = v
    result = with_status(result, schema, False)
    if "summary" in base and "summary" not in values and "summary" not in mapping:
        specs = [s for s in property_specs(schema, "summary") if s["allOf"]]
        if specs:
            options = [base["summary"]]
            if "conservation_summary" in base:
                options.append(base["conservation_summary"])
            options.append([base["summary"]])
            fallback = None
            for v in options:
                # Project the entire branch before choosing a summary. Another
                # field (e.g. case_id) can disambiguate two object alternatives.
                candidate = prune_closed(dict(result, summary=v), schema, schema)
                if not validate_against_contract(candidate, schema):
                    return candidate
                if fallback is None and "summary" in candidate and any(
                    not validate_against_contract(candidate["summary"], spec, root_schema=schema)
                    for spec in specs
                ):
                    fallback = candidate
            if fallback is not None:
                return fallback
    return prune_closed(result, schema, schema)


FIELDS = "canonical_work_id,disposition,rank_order,relevance_score,title,authors,doi,pmid,pmcid,arxiv_id,openalex_id,journal,published_year,published_date,indexed_date,source_dbs,matched_tier,field_provenance_summary,field_conflicts_summary,screening_rationale,evidence_anchor,evidence_quote,missing_metadata_fields,arbitration_needed,reason_codes,linked_claims".split(
    ","
)
AUDIT = "raw_record_id,source_asset_id,source_db,raw_title,raw_doi,raw_pmid,raw_arxiv_id,raw_published_date,raw_indexed_date,normalized_dedup_key,canonical_work_id,match_tier,disposition_action,field_conflicts_count,reason_codes,uncertainty_flags".split(
    ","
)
FILES = "result.json report.md federated_search_results.csv dedup_and_provenance_audit.csv tool_trace.json final_reply_brief.md".split()


def export(inv, p, d, cov, r):
    rows = []
    audit = []
    by_raw = {}
    for x in d["clusters"]:
        review = r["reviews"][x["canonical_work_id"]]
        rows.append(
            {
                **x,
                **review,
                "matched_tier": x["match_tier"],
                "screening_rationale": review["rationale"],
                "field_provenance_summary": x["field_provenance"],
                "field_conflicts_summary": x["field_conflicts"],
                "linked_claims": [
                    q["id"]
                    for q in r["claims"]
                    if set(q["anchors"]) & set(x["merged_raw_ids"])
                ],
            }
        )
        for i in x["merged_raw_ids"]:
            by_raw[i] = x
    for raw, key in zip(inv["records"], d["raw_keys"]):
        x = by_raw.get(raw["raw_record_id"], {})
        audit.append(
            {
                **raw,
                **x,
                **{"raw_" + k: raw[k] for k in RULES["fields"]},
                "normalized_dedup_key": key,
                "disposition_action": x.get("disposition", "corrupt_or_unparseable"),
                "field_conflicts_count": len(x.get("field_conflicts", {})),
                "uncertainty_flags": x.get("missing_metadata_fields", ["unparseable"]),
            }
        )
    return {
        FILES[2]: csv_text(rows, FIELDS),
        FILES[3]: csv_text(audit, AUDIT),
        COVER: dump(cov) + "\n",
        REPRO: portable(inv, p, d, cov),
    }


def chain(x):
    return f"[{x['id']}] {x['text']} [{compact(x['anchors'])}]"


def brief(c, status):
    return (
        f"{status} · 本地候选 {c['total_raw_candidates']}，归并后 {c['total_canonical_works']}，纳入 {c['included_count']}，排除 {c['excluded_count']}，仲裁 {c['arbitration_count']}。\n"
        + "仅限现有响应，缺口与待核项见报告。\n"
        + "\n".join("/app/output/" + f for f in FILES)
        + "\n"
    )


def report(p, d, cov, r, draft, append, rb):
    lines = [
        "# 联合检索与溯源",
        "## 1 研究范围与检索式",
        p["research_question"],
        p["base_boolean_query"],
        draft,
    ]
    for q in p["db_dialect_queries"]:
        lines.append(
            "- {source_db} · {dialect_query} · {boolean_equivalence_note} · {pagination_or_quota_limit} [{anchor}]".format(
                **q
            )
        )
    lines += [
        "## 2 覆盖与缺口",
        "库 | 原始 | 去重后 | 独有 | 至少半数缺失的字段",
        "---|---|---|---|---",
    ]
    for db, s in cov["per_source_stats"].items():
        gap = ", ".join(k for k, v in s["field_completeness"].items() if v <= 0.5)
        lines.append(
            f"{db}|{s['raw_count']}|{s['canonical_count']}|{compact(s['single_source_exclusives']) or '无'}|{gap}"
        )
    lines += [
        "",
        "重叠矩阵 " + dump(cov["pairwise_overlap_matrix"]),
        "状态 " + dump(cov["import_states"]),
        "缺口 " + dump(r["boundary"]),
        "## 3 归并与字段来源",
        "优先级 " + " > ".join(p["dedup_merge_policy"]["source_priority_order"]),
    ]
    for x in d["clusters"]:
        lines.append(
            "- {canonical_work_id} · {match_tier} · {merged_raw_ids} · ".format(**x)
            + ", ".join(
                k + "=" + v["raw_record_id"] for k, v in x["field_provenance"].items()
            )
            + " · 冲突 "
            + dump(x["field_conflicts"])
        )
    lines += ["## 4 筛选与排序", "按处置、相关性、来源数、发表年及编号排序。"]
    for x in d["clusters"]:
        v = r["reviews"][x["canonical_work_id"]]
        lines.append(
            "- {rank_order} · {canonical_work_id} · {disposition} · {relevance_score} · ".format(
                **x
            )
            + x.get("title", "缺题名")
            + " — {rationale} [{evidence_anchor}] “{evidence_quote}”".format(**v)
        )
    lines += ["## 5 守恒与工作流", dump(r["conservation_summary"])]
    for q in r["workflow_responses"]:
        lines.append("- {id} · {answer} [{anchor}] “{quote}”".format(**q))
    lines += [
        "## 6 适用边界与人工仲裁",
        "仅限提供的本地快照，未核实全文或全网覆盖。",
        *r["uncertainty"],
    ]
    for x in d["clusters"]:
        if x["arbitration_needed"]:
            lines.append(
                "- {canonical_work_id} · {reason_codes} · {title_collision_distinct_works}".format(
                    **x
                )
            )
    lines += [
        "## 7 复跑与证据链",
        "```mermaid",
        "flowchart LR",
        "  DB[数据库快照] --> R[原始记录] --> CW[去重] --> F[字段溯源] --> S[筛选与仲裁]",
        "```",
        "--rollback-verify " + dump(rb),
    ]
    for x in r["claims"]:
        if chain(x) not in draft.splitlines():
            require(append, "missing claim " + x["id"])
            lines.append(chain(x))
    return "\n\n".join(lines[:5]) + "\n\n" + "\n".join(lines[5:]) + "\n"


def build(w, inv, p, d, cov, payload, r, draft, mapping, append):
    case = load(inv["case_path"])
    schema, notes = contract(case)
    rb = load(w / "rollback_verification.json")
    c = r["conservation_summary"]
    base = dict(
        case_id=inv["case_id"],
        summary=brief(c, "").splitlines()[0].strip(" ·"),
        conservation_summary=c,
        query_plan_summary=p,
        coverage_comparison={
            k: cov[k]
            for k in (
                "per_source_stats",
                "pairwise_overlap_matrix",
                "systematic_missing_fields",
                "coverage_blindspots",
            )
        },
        field_provenance_summary=cov["provenance"],
        source_health_and_gaps=dict(
            states=cov["import_states"],
            issues=inv["issues"],
            disclosures=r["source_gap_disclosures"],
        ),
        reference_graph_links=strip_private_raw_fields(inv["reference_graph_edges"]),
        workflow_responses=r["workflow_responses"],
        claims=r["claims"],
        uncertainty=r["uncertainty"],
        change_records=[
            "snapshotted",
            "dialects locked",
            "normalized and merged",
            "screening verified",
        ],
        sources=inv["assets"],
    )
    for key, disp in GROUPS.items():
        base[key.split("_")[0] + "_results"] = [
            dict(**x, screening=r["reviews"][x["canonical_work_id"]])
            for x in d["clusters"]
            if x["disposition"] == disp
        ]
    values = payload["contract_values"].copy()
    require(
        "status" not in values or values.pop("status") == status_of(schema, False),
        "reserved status",
    )
    result = project(schema, base, values, mapping)
    validate_against_contract(result, schema, notes)
    return dict(
        result=result,
        report=report(p, d, cov, r, draft, append, rb),
        mapping=mapping,
        append=append,
        advisory_issues=notes,
    )


def fingerprints(w):
    names = [
        "search_inventory.json",
        "search_digest.md",
        "source_chunks.jsonl",
        "snapshot_manifest.json",
        "search_plan.json",
        "rules_lock.json",
        MERGED,
        COVER,
        REPRO,
        "rollback_verification.json",
        "screening_payload.json",
        "reconciled_search.json",
        "verified_search_snippet.md",
        "draft.md",
        "candidate.json",
    ]
    return {n: sha(w / n) for n in names}


def main():
    ap = parser("case", "output", "draft-report")
    ap.add_argument("--append-missing-claims", action="store_true")
    ap.add_argument("--projection")
    a = ap.parse_args()
    w = a.work
    o = a.output
    inv, p, d, cov = check_merge(w)
    check_io(a, inv)
    path = a.draft_report or w / "draft.md"
    draft = readable(path).read_text() if a.draft_report or path.exists() else ""
    payload = load(w / "screening_payload.json")
    r = reconcile(w, payload, draft)
    require(r == load(w / "reconciled_search.json"), "reconcile drift")
    mapping = (
        {}
        if not a.projection
        else (
            json.loads(a.projection)
            if a.projection.strip().startswith("{")
            else load(Path(a.projection))
        )
    )
    cand = build(w, inv, p, d, cov, payload, r, draft, mapping, a.append_missing_claims)
    write(w / "draft.md", draft)
    write(w / "candidate.json", cand)
    if a.projection:
        write(w / "projection.json", mapping)
    for f, v in export(inv, p, d, cov, r).items():
        write(o / f, v)
    write(o / FILES[0], cand["result"])
    write(o / FILES[1], cand["report"])
    write(o / FILES[5], brief(r["conservation_summary"], "partial"))
    trace(w, "contract_compiler", r, cand, hashes=fingerprints(w))
    write(o / FILES[4], lines(w / "tool_trace.jsonl"))
    print("partial pending audit")


if __name__ == "__main__":
    execute(main)
