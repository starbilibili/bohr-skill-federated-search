"""Single-entry Card A state machine wrapping the S17 multi-database federated search scripts."""

import argparse
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from common import *
from query_and_dialect_auditor import verify_plan
from federated_dedup_and_merge import COVER, MERGED, check_merge
from screening_and_evidence_reconciler import reconcile
from harness_core.bounded_io import truncate_text_bounded
from harness_core.skill_runner import STEPS, normalize_step_name

ENTRY = "python3 -B " + chr(34) + "$S/scripts/skill_runner.py" + chr(34)
PLAN_FILE = "search_plan.json"
PAYLOAD_FILE = "screening_payload.json"
DIALECT_TEMPLATES = {
    "crossref": ("query.bibliographic=({q})", ["title", "abstract", "published_date"]),
    "europepmc": ("TITLE_ABS:({q})", ["title", "abstract", "pmid", "pmcid"]),
    "pubmed": ("({q})[tiab]", ["title", "abstract", "pmid"]),
    "openalex": ("search=({q})", ["title", "abstract", "openalex_id"]),
    "scopus": ("TITLE-ABS-KEY({q})", ["title", "abstract", "scopus_eid"]),
    "arxiv": ("all:({q})", ["title", "abstract", "arxiv_id"]),
    "publisher": ("title:({q})", ["title", "doi"]),
    "local_bib_ris": ("local title ({q})", ["title", "authors", "doi"]),
}


def next_cmd(step, extra=""):
    return ENTRY + " " + step + " --work " + chr(34) + "$W" + chr(34) + extra


def trunc(s):
    return truncate_text_bounded(s, max_chars=3200)


def diag_write(w, stage, status, blocking, uncomputed, nxt):
    write(
        w / "partial_diagnostics.json",
        dict(
            status=status,
            stage=stage,
            blocking_issues=list(blocking)[:20],
            uncomputed_required_fields=list(uncomputed),
            next_cmd=nxt,
            timestamp=now_utc_iso(),
        ),
    )


def fail(acc, w, mgr, step, nxt, write_diag=True):
    payload = acc.to_dict()
    payload["blocking_issues"] = acc.blocking_issues(25)
    write(w / (step + "_errors.json"), payload)
    if write_diag:
        diag_write(w, step, "partial", acc.blocking_issues(20), [], nxt)
    if mgr.exists():
        mgr.record_step_fail(step, acc, next_cmd=nxt)
    print(acc.to_bounded_text(3200))
    return 2


def _resolve_dirs(args):
    w = absolute(args.work)
    mgr = StateManager(w)
    st = mgr.load() if mgr.exists() else {}
    inv = load(w / "search_inventory.json") if (w / "search_inventory.json").exists() else {}

    i_raw = getattr(args, "input", None) or inv.get("input") or as_dict(st.get("paths")).get("input")
    o_raw = getattr(args, "output", None) or inv.get("output") or as_dict(st.get("paths")).get("output")
    i = absolute(i_raw) if i_raw else None
    o = absolute(o_raw) if o_raw else None
    if i and o:
        separate(i, w, o)
    elif i:
        separate(i, w)
    elif o:
        separate(w, o)
    return w, i, o, mgr


def _resolve_case_and_task(args, i, inv):
    c_raw = getattr(args, "case", None) or inv.get("case_path")
    if not c_raw and i and (i / "case.json").is_file():
        c_raw = i / "case.json"
    t_raw = getattr(args, "task", None)
    if not t_raw and i and (i / "task.md").is_file():
        t_raw = i / "task.md"
    return (absolute(c_raw) if c_raw else None), (absolute(t_raw) if t_raw else None)


def _run_stage(script, flags):
    return subprocess.run(
        [sys.executable, "-B", str(HERE / (script + ".py")), *map(str, flags)],
        capture_output=True,
        text=True,
        timeout=300,
    )


def _stage_error(acc, proc, code, hint):
    msg = (proc.stderr.strip() or proc.stdout.strip() or "stage failed")[:400]
    acc.add(code, msg, fix_hint=hint)


def _required_fields(schema):
    return sorted(
        {
            k
            for group in schema_choices(schema, schema)
            for s in group
            for k in as_list(s.get("required"))
        }
    )


def _pick_scope_anchor(inv, chunks):
    by_asset = {a["asset_id"]: a for a in inv.get("assets", [])}
    non_ref = [c for c in chunks if not c.get("in_references") and as_str(c.get("text")).strip()]
    preferred = sorted(
        non_ref,
        key=lambda c: (
            0 if by_asset.get(c.get("asset_id"), {}).get("role") == "search_protocol" else (
                1 if by_asset.get(c.get("asset_id"), {}).get("role") == "control_meta" else 2
            ),
            len(as_str(c.get("text"))),
        ),
    )
    for c in preferred:
        txt = as_str(c.get("text")).strip()
        lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
        for ln in lines:
            if 4 <= len(ln) <= 180:
                return c["anchor"], ln
        if txt:
            return c["anchor"], txt[:140]
    return "A001:p1:l1", "case"


def _pick_quote_for_chunk(chunk_text):
    txt = as_str(chunk_text).strip()
    if txt.startswith("{"):
        try:
            obj = json.loads(txt)
            for k in ("title", "abstract", "status", "http_status"):
                val = obj.get(k)
                if isinstance(val, str) and val.strip():
                    return val.strip()[:160]
        except ValueError:
            pass
    for ln in txt.splitlines():
        s = ln.strip()
        if s:
            return s[:160]
    return txt[:120]


def _make_dialect_query(db, base_query, topic_terms):
    tmpl, fields = DIALECT_TEMPLATES.get(db, ("({q})", ["title", "abstract"]))
    q = base_query.strip()
    for term in topic_terms:
        if normalize(term) not in normalize(q):
            q = (f"({q})" if re.search(r"\bOR\b", q, re.I) else q) + " AND " + term
    if db == "pubmed":
        parts = []
        for tok in re.split(r"(\bAND\b|\bOR\b|\bNOT\b|\(|\))", q):
            t = tok.strip()
            if not t:
                continue
            if t.upper() in ("AND", "OR", "NOT") or t in ("(", ")"):
                parts.append(t)
            else:
                parts.append(t + "[tiab]")
        dq = " ".join(parts).replace("( ", "(").replace(" )", ")")
    else:
        dq = tmpl.format(q=q)
    return dq, fields


def emit_skeletons_for_s17(w, inv):
    case = load(inv["case_path"]) if (inv.get("case_path") and Path(inv["case_path"]).exists()) else {}
    chunks = load_chunks(w)
    docs = {c["anchor"]: c for c in chunks if not c.get("in_references")}
    scope_anchor, scope_quote = _pick_scope_anchor(inv, chunks)

    rq = as_str(case.get("research_question")) or "Which local records match the federated search protocol criteria?"
    topic_terms = [as_str(t) for t in as_list(case.get("topic_terms")) if as_str(t)]
    if not topic_terms:
        words = [t for t in re.findall(r"[A-Za-z0-9_-]{3,}", rq) if t.lower() not in ("which", "studies", "report", "study", "local", "the", "and", "for", "with")]
        topic_terms = words[:3] or ["search"]
    base_query = as_str(case.get("base_boolean_query")) or " AND ".join(topic_terms)
    excl_terms = [as_str(t) for t in as_list(case.get("exclusion_terms")) if as_str(t)]
    incl_crit = [as_str(t) for t in as_list(case.get("inclusion_criteria")) if as_str(t)] or ["Matches all core topic concepts in title, keywords, or abstract"]
    excl_crit = [as_str(t) for t in as_list(case.get("exclusion_criteria")) if as_str(t)]

    dbs = list(inv.get("databases") or ["local_bib_ris"])
    seen_sigs = set()
    dialect_queries = []
    for db in dbs:
        dq, mapped = _make_dialect_query(db, base_query, topic_terms)
        sig = re.sub(r"\s+", "", dq.lower())
        if sig in seen_sigs:
            dq = db + ":" + dq
            sig = re.sub(r"\s+", "", dq.lower())
        seen_sigs.add(sig)
        dialect_queries.append(
            dict(
                source_db=db,
                dialect_query=dq,
                mapped_fields=mapped,
                synonyms_expanded=[],
                pagination_or_quota_limit="local snapshot only; retained page bounds",
                boolean_equivalence_note="Translates base boolean concepts into " + db + " field syntax.",
                anchor=scope_anchor,
                quote=scope_quote,
            )
        )

    priority_order = list(dbs)
    for k in RULES["dialects"]:
        if k not in priority_order:
            priority_order.append(k)

    plan_skel = dict(
        research_question=rq,
        base_boolean_query=base_query,
        anchor=scope_anchor,
        quote=scope_quote,
        topic_terms=topic_terms,
        exclusion_terms=excl_terms,
        inclusion_criteria=incl_crit,
        exclusion_criteria=excl_crit,
        db_dialect_queries=dialect_queries,
        dedup_merge_policy=dict(
            keys=list(RULES["keys"]),
            source_priority_order=priority_order,
            preserve_field_conflicts=True,
            collision_arbitration=True,
        ),
        separate_publication_and_index_dates=True,
        fault_retry_policy=dict(max_retries=2, scope="retained states only"),
    )

    # Pre-fill screening_payload_skeleton.json grounded in merged_search_results if available
    merged_path = w / MERGED
    included_rat, excluded_rat, arb_items = [], [], []
    counts = dict(
        database_count=len(dbs),
        total_raw_candidates=len(inv.get("records", [])),
        total_canonical_works=0,
        included_count=0,
        excluded_count=0,
        arbitration_count=0,
    )
    raw_by_id = {r["raw_record_id"]: r for r in inv.get("records", [])}
    first_rec_anchor = next((r["raw_record_id"] for r in inv.get("records", [])), scope_anchor)

    if merged_path.exists():
        merged = load(merged_path)
        counts = merged["conservation_summary"]
        for cl in merged.get("clusters", []):
            cid = cl["canonical_work_id"]
            rid = cl["merged_raw_ids"][0]
            raw_rec = raw_by_id.get(rid, {})
            q_txt = as_str(raw_rec.get("title")) or _pick_quote_for_chunk(docs.get(rid, {}).get("text", ""))
            if rid in docs and not quote_in_text(q_txt, docs[rid]["text"]):
                q_txt = _pick_quote_for_chunk(docs[rid]["text"])
            if rid in docs and not quote_in_text(q_txt, docs[rid]["text"]):
                q_txt = rid
            dbs_tag = "/".join(cl.get("source_dbs") or ["local"])
            rc_tag = ",".join(cl.get("reason_codes") or [cl["disposition"]])
            raw_tag = ",".join(cl.get("merged_raw_ids") or [rid])
            item = dict(
                canonical_work_id=cid,
                evidence_anchor=rid,
                evidence_quote=q_txt or rid,
                rationale=f"Verified {cid} from {dbs_tag} ({cl['disposition']}; {rc_tag}; raw={raw_tag}).",
            )
            if cl["disposition"] == "INCLUDED":
                included_rat.append(item)
            elif cl["disposition"] == "EXCLUDED":
                excluded_rat.append(item)
            else:
                arb_items.append(item)

    wf_resps = []
    for q in inv.get("workflow_questions", []):
        wf_resps.append(
            dict(
                id=q["id"],
                answer="Grounded in local search snapshot and batch rules.",
                anchor=scope_anchor,
                quote=scope_quote,
            )
        )

    boundary = [x for x in inv.get("issues", []) if x.get("severity") == "boundary"]
    claims = [
        dict(
            id="C01",
            category="query_and_dialect_planning",
            text="共 " + str(counts["database_count"]) + " 个数据库使用受控方言本地核对。",
            anchors=[scope_anchor],
        ),
        dict(
            id="C02",
            category="source_inventory_and_faults",
            text="本次仅基于本地批次回放并记录导入状态与边界。",
            anchors=[scope_anchor],
        ),
        dict(
            id="C03",
            category="normalization_and_dedup",
            text="原始候选 " + str(counts["total_raw_candidates"]) + " 条，规范文献 " + str(counts["total_canonical_works"]) + " 篇。",
            anchors=[first_rec_anchor],
        ),
        dict(
            id="C04",
            category="field_provenance_and_conflicts",
            text="字段溯源与冲突候选已保留待人工复核。",
            anchors=[first_rec_anchor],
        ),
        dict(
            id="C05",
            category="screening_ranking_and_coverage",
            text="纳入 " + str(counts["included_count"]) + " 篇，排除 " + str(counts["excluded_count"]) + " 篇，仲裁 " + str(counts["arbitration_count"]) + " 篇。",
            anchors=[first_rec_anchor],
        ),
        dict(
            id="C06",
            category="boundaries_and_replay",
            text="复跑限定于当前快照边界且不宣称全网覆盖。",
            anchors=[scope_anchor],
        ),
    ]

    payload_skel = dict(
        included_rationales=included_rat,
        excluded_rationales=excluded_rat,
        arbitration_items=arb_items,
        source_gap_disclosures=boundary,
        workflow_responses=wf_resps,
        claims=claims,
        uncertainty=["仅使用本地导出与留存响应，未核实全文或全网实时覆盖。"],
        contract_values={},
    )

    plan_schema = load(ROOT / "schemas/search_plan.schema.json")
    payload_schema = load(ROOT / "schemas/screening_payload.schema.json")
    hints = dict(
        case_id=inv.get("case_id"),
        databases=dbs,
        dialects=RULES["dialects"],
        claim_categories=list(TAX["categories"]),
        available_anchors=[
            dict(anchor=c["anchor"], quote=_pick_quote_for_chunk(c.get("text", ""))[:100])
            for c in chunks[:20]
            if not c.get("in_references")
        ],
        plan_required=plan_schema["required"],
        payload_required=payload_schema["required"],
        contract_required_fields=_required_fields(contract(case)[0]),
        conservation_summary=counts,
        boundary_issues=boundary,
    )
    for obj in (plan_skel, payload_skel, hints):
        hits = has_placeholder_guard(obj)
        require(not hits, "skeleton placeholder token " + str(hits[:3]))

    write(w / "search_plan_skeleton.json", plan_skel)
    write(w / "screening_payload_skeleton.json", payload_skel)
    write(w / "skeleton_hints.json", hints)

    if merged_path.exists():
        c03_line = "- [C03] 原始候选 " + str(counts["total_raw_candidates"]) + " 条，规范文献 " + str(counts["total_canonical_works"]) + " 篇。 [" + first_rec_anchor + "]"
        c05_line = "- [C05] 纳入 " + str(counts["included_count"]) + " 篇，排除 " + str(counts["excluded_count"]) + " 篇，仲裁 " + str(counts["arbitration_count"]) + " 篇。 [" + first_rec_anchor + "]"
    else:
        c03_line = "- [C03] 原始候选共 " + str(counts["total_raw_candidates"]) + " 条，归并与去重统计待 execute 完成后生成。 [" + first_rec_anchor + "]"
        c05_line = "- [C05] 纳入、排除与仲裁结果待 execute 归并后由草稿脚手架回填。 [" + first_rec_anchor + "]"
        claims[2]["text"] = "原始候选共 " + str(counts["total_raw_candidates"]) + " 条，去重归并待 execute 执行。"
        claims[4]["text"] = "筛选处置统计待 execute 归并后核对。"
        payload_skel["claims"] = claims
        write(w / "screening_payload_skeleton.json", payload_skel)

    scaffold = "\n".join(
        [
            "# Federated Search Draft",
            "",
            "## 1 Query and Dialect Scope",
            "- [C01] 共 " + str(counts["database_count"]) + " 个数据库使用受控方言本地核对。 [" + scope_anchor + "]",
            "",
            "## 2 Deduplication and Screening Summary",
            c03_line,
            c05_line,
            "",
            "## 3 Boundaries",
            "- [C06] 复跑限定于当前快照边界且不宣称全网覆盖。 [" + scope_anchor + "]",
            "",
        ]
    )
    require(not has_placeholder_guard(scaffold), "scaffold placeholder token")
    prev_scaffold = (w / "draft_scaffold.md").read_text("utf-8") if (w / "draft_scaffold.md").exists() else ""
    write(w / "draft_scaffold.md", scaffold)
    if not (w / "draft.md").exists() or (merged_path.exists() and (w / "draft.md").read_text("utf-8") == prev_scaffold):
        write(w / "draft.md", scaffold)
    return dict(
        skeleton_written=True,
        databases=dbs,
        clusters_prefilled=len(included_rat) + len(excluded_rat) + len(arb_items),
        files=[
            "search_plan_skeleton.json",
            "screening_payload_skeleton.json",
            "skeleton_hints.json",
            "draft_scaffold.md",
        ],
    )


def cmd_bootstrap(args, ctx):
    w, i, o, mgr = ctx
    if not i or not o:
        acc = ErrorAccumulator("bootstrap")
        acc.add("MISSING_PATHS", "--input and --output are required on first bootstrap.", fix_hint="Provide --input DIR --output DIR.")
        return fail(acc, w, mgr, "bootstrap", next_cmd("bootstrap"))
    case_path, _ = _resolve_case_and_task(args, i, {})
    case = load(case_path) if case_path and case_path.is_file() else {}
    mgr.init_or_load(skill_dir=ROOT, input_dir=i, output_dir=o, case_id=case.get("case_id"))
    schema, _ = contract(case)
    stub = dict(case_id=case.get("case_id"), sources=[], uncertainty=["inventory pending"], change_records=["checkpoint"])
    res = bootstrap_outputs(
        w, o, stub, schema, current_step="bootstrap", next_cmd=next_cmd("inventory", " --bootstrap")
    )
    mgr.record_step_ok(
        "bootstrap",
        artifacts={"state": "state.json", "result": "result.json"},
        next_cmd=next_cmd("inventory", " --bootstrap"),
    )
    print(trunc(dump(dict(step="bootstrap", **res, next_cmd=next_cmd("inventory", " --bootstrap")))))
    return 0


def cmd_inventory(args, ctx):
    w, i, o, mgr = ctx
    if getattr(args, "bootstrap", False) or not mgr.exists() or not (o and (o / "result.json").exists()):
        rc = cmd_bootstrap(args, ctx)
        if rc:
            return rc
    inv_existing = load(w / "search_inventory.json") if (w / "search_inventory.json").exists() else {}
    case_path, task_path = _resolve_case_and_task(args, i, inv_existing)
    if not case_path:
        acc = ErrorAccumulator("inventory")
        acc.add("MISSING_CASE", "case.json not found in input directory.", fix_hint="Pass --case FILE or place case.json under --input.")
        return fail(acc, w, mgr, "inventory", next_cmd("inventory", " --bootstrap"))
    flags = ["--input", i, "--work", w, "--output", o, "--case", case_path]
    if task_path:
        flags += ["--task", task_path]
    if getattr(args, "stdlib_only", False):
        flags.append("--stdlib-only")
    proc = _run_stage("search_inventory", flags)
    if proc.returncode:
        acc = ErrorAccumulator("inventory")
        _stage_error(acc, proc, "INVENTORY_BLOCKED", "Check input readability and case.json, then rerun inventory.")
        return fail(acc, w, mgr, "inventory", next_cmd("inventory", " --bootstrap"))

    inv = load(w / "search_inventory.json")
    write(
        w / "data_inventory.json",
        dict(
            case_id=inv["case_id"],
            databases=inv["databases"],
            counts=dict(
                assets=len(inv["assets"]),
                records=len(inv["records"]),
                issues=len(inv["issues"]),
                edges=len(inv["reference_graph_edges"]),
                workflows=len(inv["workflow_questions"]),
            ),
            issues=inv["issues"],
            assets=[{k: v for k, v in a.items() if k != "pdf"} for a in inv["assets"]],
        ),
    )
    skel_info = emit_skeletons_for_s17(w, inv)
    case = load(case_path)
    schema, _ = contract(case)
    diag_write(w, "inventory", "partial", [x["code"] for x in inv["issues"][:8]], _required_fields(schema), next_cmd("plan", " --emit-skeleton"))
    mgr.record_step_ok(
        "inventory",
        artifacts={"inventory": "search_inventory.json", "data_inventory": "data_inventory.json"},
        next_cmd=next_cmd("plan", " --plan " + chr(34) + "$W/search_plan.json" + chr(34)),
    )
    out = {
        "step": "inventory",
        "case_id": inv["case_id"],
        "databases": inv["databases"],
        "records": len(inv["records"]),
        "issues": len(inv["issues"]),
        **skel_info,
        "next_cmd": next_cmd("plan", " --plan " + chr(34) + "$W/search_plan.json" + chr(34)),
    }
    print(trunc(dump(out)))
    return 0


def cmd_inspect(args, ctx):
    w, i, o, mgr = ctx
    inv = load(w / "search_inventory.json")
    cap = min(3200, max(1, int(getattr(args, "max_chars", 3200) or 3200)))
    if getattr(args, "summary", False):
        st = mgr.load() if mgr.exists() else {}
        res = dict(
            case_id=inv["case_id"],
            databases=inv["databases"],
            records=len(inv["records"]),
            issues=len(inv["issues"]),
            current_step=st.get("current_step"),
            completed_steps=st.get("completed_steps"),
            next_cmd=st.get("next_cmd"),
        )
        print(trunc(dump(res)))
        return 0
    if getattr(args, "state", False):
        items = [
            mgr.load() if mgr.exists() else {},
            load(w / "partial_diagnostics.json") if (w / "partial_diagnostics.json").exists() else {},
        ]
        print(trunc(dump(items)))
        return 0
    if getattr(args, "contract", False):
        case = load(inv["case_path"])
        schema, notes = contract(case)
        print(trunc(dump(dict(required=_required_fields(schema), notes=notes, schema=schema))))
        return 0
    if getattr(args, "hints", False) or getattr(args, "skeleton", False):
        if getattr(args, "hints", False):
            target = w / "skeleton_hints.json"
            flag_name = "--hints"
        else:
            target = w / ("screening_payload_skeleton.json" if (w / MERGED).exists() else "search_plan_skeleton.json")
            flag_name = "--skeleton"
        txt = target.read_text("utf-8") if target.exists() else "{}"
        off = max(0, int(args.offset or 0))
        if off == 0 and len(txt) <= cap:
            print(txt)
        else:
            body_cap = max(200, cap - 160)
            chunk = txt[off : off + body_cap]
            nxt = off + len(chunk)
            info = dict(file=target.name, total_chars=len(txt), offset=off, content=chunk)
            if nxt < len(txt):
                info["next"] = flag_name + " --offset " + str(nxt)
            print(dump(info)[:cap])
        return 0

    flags = ["--work", w, "--max-chars", cap, "--offset", max(0, int(args.offset or 0)), "--limit", max(1, int(args.limit or 20))]
    if getattr(args, "stdlib_only", False):
        flags.append("--stdlib-only")
    for key in ("list", "workflows", "conflicts", "clusters", "ref_graph", "faults", "include_references"):
        if getattr(args, key, False):
            flags.append("--" + key.replace("_", "-"))
    for key in ("source", "record", "search", "regex"):
        val = getattr(args, key, None)
        if val:
            flags += ["--" + key, val]
    proc = _run_stage("inspect_sources", flags)
    if proc.returncode:
        print(trunc(proc.stderr or proc.stdout), file=sys.stderr)
        return proc.returncode
    print(trunc(proc.stdout.strip()))
    return 0


def _validate_and_lock_plan(path, w, mgr):
    inv = inventory(w)
    acc = ErrorAccumulator("plan")
    try:
        plan = load(path)
    except (ValueError, OSError) as exc:
        acc.add("PLAN_UNREADABLE", str(exc)[:300], path=str(path), fix_hint="Write valid JSON at --plan path.")
        return fail(acc, w, mgr, "plan", next_cmd("plan", " --plan " + chr(34) + "$W/search_plan.json" + chr(34)))
    lock = verify_plan(w, inv, plan, acc=acc)
    if acc.has_errors:
        return fail(acc, w, mgr, "plan", next_cmd("plan", " --plan " + chr(34) + "$W/search_plan.json" + chr(34)))
    write(w / PLAN_FILE, plan)
    write(w / "rules_lock.json", lock)
    trace(w, "query_dialect_audit", plan, lock)
    diag_write(w, "plan", "partial", [], [], next_cmd("execute"))
    if mgr.exists():
        mgr.record_step_ok("plan", artifacts={"plan_lock": "rules_lock.json"}, next_cmd=next_cmd("execute"))
    print(trunc(dump(dict(step="plan", locked=lock["rules_sha256"], databases=inv["databases"], next_cmd=next_cmd("execute")))))
    return 0


def cmd_plan(args, ctx):
    w, i, o, mgr = ctx
    inv = load(w / "search_inventory.json")
    if getattr(args, "emit_skeleton", False):
        res = emit_skeletons_for_s17(w, inv)
        if mgr.exists():
            st = mgr.load()
            st["current_step"] = "plan"
            st["resume_from_hint"] = "plan"
            st["next_cmd"] = next_cmd("plan", " --plan " + chr(34) + "$W/search_plan.json" + chr(34))
            mgr.save(st)
        print(trunc(dump(dict(step="plan", **res, next_cmd=next_cmd("plan", " --plan " + chr(34) + "$W/search_plan.json" + chr(34))))))
        return 0
    if getattr(args, "reuse_plan", False):
        path = w / PLAN_FILE
    elif getattr(args, "plan", None):
        path = absolute(args.plan)
    else:
        path = w / PLAN_FILE
        skel_p = w / "search_plan_skeleton.json"
        if (getattr(args, "adopt_skeletons", False) or not path.exists()) and skel_p.exists():
            shutil.copyfile(skel_p, path)
    return _validate_and_lock_plan(path, w, mgr)


def cmd_execute(args, ctx):
    w, i, o, mgr = ctx
    if getattr(args, "rollback_to", None) and mgr.exists():
        mgr.rollback_to(normalize_step_name(args.rollback_to))
    resume = getattr(args, "resume_from", None)
    if resume:
        step = normalize_step_name(resume)
        if STEPS.index(step) > STEPS.index("execute"):
            print(trunc(dump(dict(step="execute", skipped=True, resume_from=step, next_cmd=next_cmd(step)))))
            return 0
    if getattr(args, "plan", None):
        rc = _validate_and_lock_plan(absolute(args.plan), w, mgr)
        if rc:
            return rc
    base_flags = ["--work", w]
    if getattr(args, "stdlib_only", False):
        base_flags.append("--stdlib-only")
    proc = _run_stage("federated_dedup_and_merge", base_flags)
    if proc.returncode:
        acc = ErrorAccumulator("execute")
        _stage_error(acc, proc, "EXECUTE_BLOCKED", "Fix locked plan or input snapshot integrity, then rerun execute.")
        return fail(acc, w, mgr, "execute", next_cmd("execute"))
    if not getattr(args, "no_rollback_verify", False):
        rb_proc = _run_stage("federated_dedup_and_merge", [*base_flags, "--rollback-verify"])
        if rb_proc.returncode:
            acc = ErrorAccumulator("execute")
            _stage_error(acc, rb_proc, "ROLLBACK_VERIFY_FAILED", "Snapshot restoration check failed.")
            return fail(acc, w, mgr, "execute", next_cmd("execute"))
    inv = load(w / "search_inventory.json")
    emit_skeletons_for_s17(w, inv)
    diag_write(w, "execute", "partial", [], [], next_cmd("reconcile", " --payload " + chr(34) + "$W/screening_payload.json" + chr(34)))
    if mgr.exists():
        mgr.record_step_ok("execute", artifacts={"merged": MERGED, "coverage": COVER}, next_cmd=next_cmd("reconcile"))
    print(trunc(proc.stdout.strip() or dump(dict(step="execute", ok=True))))
    return 0


def cmd_reconcile(args, ctx):
    w, i, o, mgr = ctx
    if getattr(args, "scaffold_draft", False):
        inv = load(w / "search_inventory.json")
        res = emit_skeletons_for_s17(w, inv)
        print(trunc(dump(dict(step="reconcile", **res))))
        return 0
    payload_path = absolute(args.payload) if getattr(args, "payload", None) else (w / PAYLOAD_FILE)
    skel_pay = w / "screening_payload_skeleton.json"
    if not getattr(args, "payload", None) and (getattr(args, "adopt_skeletons", False) or not payload_path.exists()) and skel_pay.exists():
        shutil.copyfile(skel_pay, payload_path)
    draft_path = absolute(args.draft) if getattr(args, "draft", None) else (w / "draft.md")
    if not getattr(args, "draft", None) and (getattr(args, "adopt_skeletons", False) or not draft_path.exists()) and (w / "draft_scaffold.md").exists():
        shutil.copyfile(w / "draft_scaffold.md", draft_path)
    acc = ErrorAccumulator("reconcile")
    try:
        payload = load(payload_path)
    except (ValueError, OSError) as exc:
        acc.add("PAYLOAD_UNREADABLE", str(exc)[:300], path=str(payload_path), fix_hint="Write valid JSON at screening_payload.json.")
        return fail(acc, w, mgr, "reconcile", next_cmd("reconcile"))
    draft = readable(draft_path).read_text("utf-8") if draft_path.exists() else ""
    r = reconcile(w, payload, draft, acc=acc)
    if acc.has_errors:
        return fail(acc, w, mgr, "reconcile", next_cmd("reconcile"))
    write(w / PAYLOAD_FILE, payload)
    if draft_path != (w / "draft.md") and draft:
        write(w / "draft.md", draft)
    write(w / "reconciled_search.json", r)
    from screening_and_evidence_reconciler import snippet
    write(w / "verified_search_snippet.md", snippet(r))
    trace(w, "screening_reconcile", payload, r)
    diag_write(w, "reconcile", "partial", [], [], next_cmd("compile"))
    if mgr.exists():
        mgr.record_step_ok("reconcile", artifacts={"reconciled": "reconciled_search.json"}, next_cmd=next_cmd("compile"))
    print(trunc(dump(dict(step="reconcile", verified=len(r["reviews"]), next_cmd=next_cmd("compile")))))
    return 0


def cmd_compile(args, ctx):
    w, i, o, mgr = ctx
    inv = load(w / "search_inventory.json")
    case_path, _ = _resolve_case_and_task(args, i, inv)
    flags = ["--work", w, "--case", case_path, "--output", o]
    draft_arg = getattr(args, "draft_report", None) or getattr(args, "draft", None)
    if draft_arg:
        flags += ["--draft-report", absolute(draft_arg)]
    if getattr(args, "projection", None):
        flags += ["--projection", args.projection]
    if not getattr(args, "no_append_missing_claims", False):
        flags.append("--append-missing-claims")
    if getattr(args, "stdlib_only", False):
        flags.append("--stdlib-only")
    proc = _run_stage("contract_compiler", flags)
    if proc.returncode:
        acc = ErrorAccumulator("compile")
        _stage_error(acc, proc, "COMPILE_BLOCKED", "Fix draft.md / screening_payload.json / projection and rerun compile.")
        return fail(acc, w, mgr, "compile", next_cmd("compile"))
    if mgr.exists():
        mgr.record_step_ok("compile", artifacts={"result": "result.json", "report": "report.md"}, next_cmd=next_cmd("audit"))
    print(trunc(proc.stdout.strip() or dump(dict(step="compile", ok=True))))
    return 0


def cmd_audit(args, ctx):
    w, i, o, mgr = ctx
    inv = load(w / "search_inventory.json")
    case_path, _ = _resolve_case_and_task(args, i, inv)
    flags = ["--work", w, "--case", case_path, "--output", o]
    if getattr(args, "stdlib_only", False):
        flags.append("--stdlib-only")
    proc = _run_stage("consistency_auditor", flags)
    if proc.returncode:
        acc = ErrorAccumulator("audit")
        _stage_error(acc, proc, "AUDIT_BLOCKED", "Inspect gate_report.json and rerun from failing upstream stage.")
        return fail(acc, w, mgr, "audit", next_cmd("audit"), write_diag=False)
    gate = load(w / "gate_report.json")
    print(trunc(dump(dict(step="audit", status=gate["status"], gates=gate["gates"]))))
    return 0


def cmd_run_auto(args, ctx):
    w, i, o, mgr = ctx
    order = ["bootstrap", "inventory", "plan", "execute", "reconcile", "compile", "audit"]
    start = normalize_step_name(getattr(args, "resume_from", None) or "bootstrap")
    idx = order.index(start) if start in order else 0
    for step in order[idx:]:
        if step == "bootstrap":
            if mgr.exists() and o and (o / "result.json").exists() and start != "bootstrap":
                continue
            rc = cmd_bootstrap(args, ctx)
        elif step == "inventory":
            rc = cmd_inventory(args, ctx)
        elif step == "plan":
            rc = cmd_plan(args, ctx)
        elif step == "execute":
            rc = cmd_execute(args, ctx)
        elif step == "reconcile":
            rc = cmd_reconcile(args, ctx)
        elif step == "compile":
            rc = cmd_compile(args, ctx)
        elif step == "audit":
            rc = cmd_audit(args, ctx)
        else:
            rc = 0
        if rc:
            return rc
    return 0


def cmd_status(args, ctx):
    w, i, o, mgr = ctx
    st = mgr.load() if mgr.exists() else {}
    diag = load(w / "partial_diagnostics.json") if (w / "partial_diagnostics.json").exists() else {}
    gate = load(w / "gate_report.json") if (w / "gate_report.json").exists() else {}
    view = dict(
        case_id=st.get("case_id") or diag.get("case_id"),
        status=st.get("status") or diag.get("status"),
        current_step=st.get("current_step") or diag.get("stage"),
        completed_steps=st.get("completed_steps"),
        failed_step=st.get("failed_step"),
        blocking_issues=diag.get("blocking_issues") or st.get("blocking_issues") or [],
        gate_status=gate.get("status"),
        next_cmd=st.get("next_cmd") or diag.get("next_cmd"),
    )
    cap = min(3200, max(1, int(getattr(args, "max_chars", 3200) or 3200)))
    print(truncate_text_bounded(dump(view), max_chars=cap))
    return 0


def cmd_tool(args, ctx):
    w, i, o, mgr = ctx
    cmd = list(args.cmd)
    if cmd[:1] == ["--"]:
        cmd = cmd[1:]
    flags = ["--work", w, "--timeout", args.timeout, "--retries", args.retries, "--", *cmd]
    proc = _run_stage("tool_runner", flags)
    if proc.stdout:
        print(trunc(proc.stdout.strip()))
    if proc.stderr:
        print(trunc(proc.stderr.strip()), file=sys.stderr)
    return proc.returncode


def build_parser():
    ap = argparse.ArgumentParser(description="S17 Multi-Database Federated Search Single-Entry Runner")
    sub = ap.add_subparsers(dest="subcommand", required=True)

    def add_common(p):
        p.add_argument("--work", type=Path, required=True)
        p.add_argument("--input", type=Path)
        p.add_argument("--output", type=Path)
        p.add_argument("--case", type=Path)
        p.add_argument("--task", type=Path)
        p.add_argument("--stdlib-only", action="store_true")
        p.add_argument("--max-chars", type=int, default=3200)

    p_boot = sub.add_parser("bootstrap")
    add_common(p_boot)

    p_inv = sub.add_parser("inventory")
    add_common(p_inv)
    p_inv.add_argument("--bootstrap", action="store_true")
    p_inv.add_argument("--emit-skeleton", action="store_true")

    p_ins = sub.add_parser("inspect")
    add_common(p_ins)
    for k in ("summary", "list", "workflows", "conflicts", "clusters", "ref-graph", "faults", "state", "contract", "skeleton", "hints", "include-references"):
        p_ins.add_argument("--" + k, action="store_true")
    for k in ("source", "record", "search", "regex"):
        p_ins.add_argument("--" + k)
    p_ins.add_argument("--offset", type=int, default=0)
    p_ins.add_argument("--limit", type=int, default=20)

    p_plan = sub.add_parser("plan")
    add_common(p_plan)
    p_plan.add_argument("--emit-skeleton", action="store_true")
    p_plan.add_argument("--reuse-plan", action="store_true")
    p_plan.add_argument("--plan", type=Path)
    p_plan.add_argument("--adopt-skeletons", action="store_true")

    p_exec = sub.add_parser("execute")
    add_common(p_exec)
    p_exec.add_argument("--plan", type=Path)
    p_exec.add_argument("--resume-from")
    p_exec.add_argument("--rollback-to")
    p_exec.add_argument("--no-rollback-verify", action="store_true")

    p_rec = sub.add_parser("reconcile")
    add_common(p_rec)
    p_rec.add_argument("--scaffold-draft", action="store_true")
    p_rec.add_argument("--payload", type=Path)
    p_rec.add_argument("--draft", type=Path)
    p_rec.add_argument("--adopt-skeletons", action="store_true")

    p_comp = sub.add_parser("compile")
    add_common(p_comp)
    p_comp.add_argument("--draft", type=Path)
    p_comp.add_argument("--draft-report", type=Path)
    p_comp.add_argument("--projection")
    p_comp.add_argument("--append-missing-claims", action="store_true")
    p_comp.add_argument("--no-append-missing-claims", action="store_true")

    p_aud = sub.add_parser("audit")
    add_common(p_aud)

    p_auto = sub.add_parser("run-auto")
    add_common(p_auto)
    p_auto.add_argument("--plan", type=Path)
    p_auto.add_argument("--payload", type=Path)
    p_auto.add_argument("--draft", type=Path)
    p_auto.add_argument("--draft-report", type=Path)
    p_auto.add_argument("--projection")
    p_auto.add_argument("--resume-from")
    p_auto.add_argument("--append-missing-claims", action="store_true")
    p_auto.add_argument("--no-append-missing-claims", action="store_true")
    p_auto.add_argument("--bootstrap", action="store_true")
    p_auto.add_argument("--adopt-skeletons", action="store_true")

    p_stat = sub.add_parser("status")
    add_common(p_stat)

    p_tool = sub.add_parser("tool")
    add_common(p_tool)
    p_tool.add_argument("--timeout", type=int, default=30)
    p_tool.add_argument("--retries", type=int, default=1)
    p_tool.add_argument("cmd", nargs=argparse.REMAINDER)
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    ctx = _resolve_dirs(args)
    dispatch = {
        "bootstrap": cmd_bootstrap,
        "inventory": cmd_inventory,
        "inspect": cmd_inspect,
        "plan": cmd_plan,
        "execute": cmd_execute,
        "reconcile": cmd_reconcile,
        "compile": cmd_compile,
        "audit": cmd_audit,
        "run-auto": cmd_run_auto,
        "status": cmd_status,
        "tool": cmd_tool,
    }
    return dispatch[args.subcommand](args, ctx)


if __name__ == "__main__":
    raise SystemExit(main())

