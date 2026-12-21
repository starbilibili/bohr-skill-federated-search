"""Compile schema-projected result.json, 0-dump() report.md, and <=400-token brief."""

from screening_and_evidence_reconciler import *
import copy


def csv_text(rows, keys):
    buf = io.StringIO()
    out = csv.writer(buf, lineterminator="\n")
    out.writerow(keys)

    def cell(v):
        s = dump(v) if isinstance(v, (dict, list)) else str(v)
        return chr(39) + s if s.lstrip().startswith(("=", "+", "-", "@")) else s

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
        specs = [s for s in property_specs(schema, "summary") if isinstance(s, dict) and s.get("allOf")]
        if specs:
            options = [base["summary"]]
            if "conservation_summary" in base:
                options.append(base["conservation_summary"])
            options.append([base["summary"]])
            fallback = None
            for v in options:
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


RESULT_HARD_BYTES = 72000
RESULT_TARGET_BYTES = 62000
FULL_RESULT_REL = "_index/result_full.json"
MAX_OUTPUT_FILES = 200
MAX_SINGLE_FILE_BYTES = 20 * 1024 * 1024
_RESULT_GROUPS = ("included_results", "arbitration_results", "excluded_results")
_TRIMMED_ITEM_DROP = (
    "abstract",
    "version_facts",
    "reference_links",
    "field_provenance",
    "field_conflicts",
    "matched_keys",
    "topic_hits",
    "exclusion_hits",
    "missing_metadata_fields",
)


def json_bytes(value):
    return len(dump(value).encode("utf-8"))


def _worst_status_bytes(obj, schema):
    if not isinstance(obj, dict):
        return json_bytes(obj)
    b_cur = json_bytes(obj)
    b_true = json_bytes(prune_closed(with_status(obj, schema, True), schema, schema))
    b_false = json_bytes(prune_closed(with_status(obj, schema, False), schema, schema))
    return max(b_cur, b_true, b_false)


def _schema_required(schema):
    return {
        k
        for g in schema_choices(schema, schema)
        for s in g
        for k in as_list(s.get("required"))
    }


def _walk_schema_nodes(spec, root, seen=None):
    if seen is None:
        seen = set()
    if not isinstance(spec, dict):
        return
    ident = id(spec)
    if ident in seen:
        return
    seen.add(ident)
    resolved = deref(spec, root)
    if isinstance(resolved, dict):
        yield resolved
        for comb in ("allOf", "anyOf", "oneOf"):
            for sub in as_list(resolved.get(comb)):
                yield from _walk_schema_nodes(sub, root, seen)


def _prop_constraints(schema, prop_name):
    min_items = 0
    item_declared = set()
    item_required = set()
    for spec in property_specs(schema, prop_name):
        for node in _walk_schema_nodes(spec, schema):
            mi = node.get("minItems")
            if isinstance(mi, int) and not isinstance(mi, bool) and mi > min_items:
                min_items = mi
            items = node.get("items")
            if isinstance(items, dict):
                for inode in _walk_schema_nodes(items, schema):
                    item_declared.update(as_dict(inode.get("properties")).keys())
                    item_required.update(as_list(inode.get("required")))
    return dict(
        min_items=min_items,
        item_declared=item_declared,
        item_required=item_required,
    )


def _clip_text(text, limit, min_len=0):
    if not isinstance(text, str):
        return text
    cap = max(int(limit), int(min_len or 0))
    if cap <= 0 or len(text) <= cap:
        return text
    head = text[: max(1, cap - 1)].rstrip() or text[: max(1, cap - 1)]
    out = head + "…"
    if len(out) < min_len:
        out = text[:cap]
    if (not overclaim_scan(text) and overclaim_scan(out)) or (
        not has_placeholder_guard(text) and has_placeholder_guard(out)
    ):
        return text
    return out


def _deduplicate_result(result, schema):
    if not isinstance(result, dict):
        return result
    pre_errs = set(validate_against_contract(result, schema, []))
    dedup = copy.deepcopy(result)
    has_fps = isinstance(dedup.get("field_provenance_summary"), dict)
    has_rgl = isinstance(dedup.get("reference_graph_links"), list)
    work_items_by_id = {}
    for rk in _RESULT_GROUPS:
        rows = dedup.get(rk)
        if not isinstance(rows, list):
            continue
        info = _prop_constraints(schema, rk)
        declared = info["item_declared"] | info["item_required"]
        drop_keys = set()
        if has_fps:
            for k in ("field_provenance", "field_conflicts"):
                if k not in declared:
                    drop_keys.add(k)
        if has_rgl and "reference_links" not in declared:
            drop_keys.add("reference_links")
        new_rows = []
        for item in rows:
            if isinstance(item, dict):
                ni = {k: v for k, v in item.items() if k not in drop_keys} if drop_keys else dict(item)
                cid = ni.get("canonical_work_id")
                if isinstance(cid, str) and cid:
                    work_items_by_id[cid] = ni
                new_rows.append(ni)
            else:
                new_rows.append(item)
        dedup[rk] = new_rows
    if has_fps:
        fps_info = _prop_constraints(schema, "field_provenance_summary")
        if not (fps_info["item_declared"] | fps_info["item_required"]):
            new_fps = {}
            for cid, entry in dedup["field_provenance_summary"].items():
                if not isinstance(entry, dict):
                    new_fps[cid] = entry
                    continue
                ne = dict(entry)
                cluster_item = work_items_by_id.get(cid, {})
                fp = ne.get("field_provenance")
                if isinstance(fp, dict) and isinstance(cluster_item, dict):
                    slim_fp = {}
                    for fname, fmeta in fp.items():
                        if (
                            isinstance(fmeta, dict)
                            and fname in cluster_item
                            and fmeta.get("adopted_value") == cluster_item.get(fname)
                        ):
                            slim_fp[fname] = {
                                k: v for k, v in fmeta.items() if k != "adopted_value"
                            }
                        else:
                            slim_fp[fname] = fmeta
                    ne["field_provenance"] = slim_fp
                new_fps[cid] = ne
            dedup["field_provenance_summary"] = new_fps
    if (
        dedup.get("case_id") == result.get("case_id")
        and set(validate_against_contract(dedup, schema, [])) <= pre_errs
    ):
        return dedup
    return result


def _work_salience(item):
    if not isinstance(item, dict):
        return (0, 0, 0, 0, 0, 0.0)
    reasons = [str(r).upper() for r in as_list(item.get("reason_codes"))]
    retracted = int(any("RETRACT" in r for r in reasons) or as_str(item.get("retraction_status")).lower() == "flagged")
    collision = int(bool(as_list(item.get("title_collision_distinct_works"))))
    conflicts = len(as_dict(item.get("field_conflicts")))
    arb = int(bool(item.get("arbitration_needed")))
    dbs = len(as_list(item.get("source_dbs")))
    rel = float(item.get("relevance_score") or 0.0)
    return (retracted, collision, conflicts, arb, dbs, rel)


def _work_stratum(item):
    if not isinstance(item, dict):
        return ("other",)
    reasons = as_list(item.get("reason_codes"))
    dbs = as_list(item.get("source_dbs"))
    return (
        str(reasons[0]) if reasons else "none",
        str(dbs[0]) if dbs else "unknown",
        bool(as_dict(item.get("field_conflicts"))),
        bool(as_list(item.get("title_collision_distinct_works"))),
    )


def _stratified_select(rows, k, stratum_fn=_work_stratum, salience_fn=_work_salience):
    if not isinstance(rows, list) or k >= len(rows):
        return list(rows) if isinstance(rows, list) else rows
    if k <= 0:
        return []
    indexed = list(enumerate(rows))
    buckets = {}
    for idx, item in indexed:
        buckets.setdefault(str(stratum_fn(item)), []).append((idx, item))
    for bkey in buckets:
        buckets[bkey].sort(key=lambda pair: (salience_fn(pair[1]), -pair[0]), reverse=True)
    order = sorted(buckets.keys(), key=lambda b: salience_fn(buckets[b][0][1]), reverse=True)
    picked = []
    pos = {b: 0 for b in order}
    while len(picked) < k:
        progressed = False
        for b in order:
            if pos[b] < len(buckets[b]):
                picked.append(buckets[b][pos[b]])
                pos[b] += 1
                progressed = True
                if len(picked) >= k:
                    break
        if not progressed:
            break
    picked.sort(key=lambda pair: pair[0])
    return [item for _, item in picked]


def _slim_work_item(item, level=1, item_req=(), full_ref=None):
    if not isinstance(item, dict):
        return item
    req = set(item_req or ())
    if level >= 2:
        keep = {
            "canonical_work_id",
            "title",
            "disposition",
            "rank_order",
            "relevance_score",
            "doi",
            "source_dbs",
            "reason_codes",
            "arbitration_needed",
            "title_collision_distinct_works",
            "screening",
        } | req
        ni = {k: item[k] for k in keep if k in item}
        if "title" in item and isinstance(item["title"], str):
            ni["title"] = _clip_text(item["title"], 100, min_len=1 if "title" in req else 0)
        if isinstance(item.get("source_dbs"), list) and "source_dbs" not in req:
            ni["source_dbs"] = item["source_dbs"][:4]
        if isinstance(item.get("reason_codes"), list) and "reason_codes" not in req:
            ni["reason_codes"] = item["reason_codes"][:4]
        if isinstance(item.get("title_collision_distinct_works"), list) and "title_collision_distinct_works" not in req:
            ni["title_collision_distinct_works"] = item["title_collision_distinct_works"][:4]
        if isinstance(item.get("screening"), dict):
            sc = item["screening"]
            nsc = {}
            for sk in ("disposition", "evidence_anchor", "evidence_quote", "arbitration_decision"):
                if sk in sc:
                    nsc[sk] = sc[sk]
            if "rationale" in sc:
                nsc["rationale"] = _clip_text(str(sc["rationale"]), 80, min_len=1)
            ni["screening"] = nsc
        if full_ref and "full_ref" not in ni:
            ni["full_ref"] = full_ref
        return ni
    ni = {k: v for k, v in item.items() if k not in _TRIMMED_ITEM_DROP or k in req}
    if isinstance(ni.get("title"), str):
        ni["title"] = _clip_text(ni["title"], 150, min_len=1 if "title" in req else 0)
    if isinstance(ni.get("abstract"), str):
        ni["abstract"] = _clip_text(ni["abstract"], 140, min_len=1 if "abstract" in req else 0)
    if isinstance(ni.get("journal"), str):
        ni["journal"] = _clip_text(ni["journal"], 80, min_len=1 if "journal" in req else 0)
    if isinstance(ni.get("authors"), list) and "authors" not in req:
        ni["authors"] = [_clip_text(str(a), 48) for a in ni["authors"][:3]]
    if isinstance(ni.get("merged_raw_ids"), list) and "merged_raw_ids" not in req:
        ni["merged_raw_ids"] = ni["merged_raw_ids"][:8]
    if isinstance(ni.get("reason_codes"), list) and "reason_codes" not in req:
        ni["reason_codes"] = ni["reason_codes"][:5]
    if isinstance(ni.get("title_collision_distinct_works"), list) and "title_collision_distinct_works" not in req:
        ni["title_collision_distinct_works"] = item["title_collision_distinct_works"][:5]
    if isinstance(ni.get("screening"), dict):
        sc = dict(ni["screening"])
        if isinstance(sc.get("rationale"), str):
            sc["rationale"] = _clip_text(sc["rationale"], 140, min_len=1)
        ni["screening"] = sc
    if full_ref and "full_ref" not in ni:
        ni["full_ref"] = full_ref
    return ni


def _slim_fps_entry(entry):
    if not isinstance(entry, dict):
        return entry
    out = {}
    if isinstance(entry.get("merged_raw_ids"), list):
        out["merged_raw_ids"] = entry["merged_raw_ids"][:6]
    if isinstance(entry.get("missing_metadata_fields"), list):
        out["missing_metadata_fields"] = entry["missing_metadata_fields"][:6]
    fc = entry.get("field_conflicts")
    if isinstance(fc, dict) and fc:
        out["field_conflicts"] = {
            fk: {
                "adopted": _clip_text(str(fmeta.get("adopted_value", "")), 80)
                if isinstance(fmeta, dict)
                else fmeta,
                "sources": [
                    c.get("source_db")
                    for c in as_list(as_dict(fmeta).get("candidates"))[:4]
                    if isinstance(c, dict)
                ],
            }
            for fk, fmeta in list(fc.items())[:8]
        }
    fp = entry.get("field_provenance")
    if isinstance(fp, dict):
        out["provenance_sources"] = sorted(
            {
                fmeta.get("source_db")
                for fmeta in fp.values()
                if isinstance(fmeta, dict) and fmeta.get("source_db")
            }
        )
    return out


def _retained_counts(obj):
    out = {
        k: len(obj[k])
        for k in (
            "included_results",
            "arbitration_results",
            "excluded_results",
            "reference_graph_links",
            "sources",
            "claims",
            "workflow_responses",
        )
        if isinstance(obj.get(k), list)
    }
    if isinstance(obj.get("field_provenance_summary"), dict):
        out["field_provenance_summary"] = len(
            [k for k in obj["field_provenance_summary"] if k != "_summary"]
        )
    return out


def compact_result(
    result,
    schema,
    full_source=None,
    target_bytes=RESULT_TARGET_BYTES,
    hard_bytes=RESULT_HARD_BYTES,
    allow_full_index=True,
):
    if not isinstance(result, dict) or _worst_status_bytes(result, schema) <= hard_bytes:
        return result, None
    full_snapshot = copy.deepcopy(full_source if full_source is not None else result)
    orig_bytes = json_bytes(full_snapshot)
    work = copy.deepcopy(result)
    pre_errs = set(validate_against_contract(work, schema, []))
    req_keys = _schema_required(schema)
    core_present = [
        k
        for k in ("case_id", "summary", "conservation_summary", "coverage_comparison", "uncertainty")
        if k in work
    ]
    orig_counts = _retained_counts(full_snapshot)
    nonempty_lists = {
        k for k in (
            "included_results",
            "arbitration_results",
            "excluded_results",
            "reference_graph_links",
            "sources",
            "claims",
            "workflow_responses",
        )
        if isinstance(full_snapshot.get(k), list) and len(full_snapshot[k]) > 0
    }
    trimmed_fields = []
    eff_target = max(1024, target_bytes - 768)

    def valid_candidate(cand):
        if not isinstance(cand, dict):
            return False
        if "case_id" in result and cand.get("case_id") != result["case_id"]:
            return False
        if "conservation_summary" in result and cand.get("conservation_summary") != result["conservation_summary"]:
            return False
        for k in core_present:
            if k not in cand:
                return False
        for k in req_keys:
            if k in result and k not in cand:
                return False
        for k in nonempty_lists:
            if k in cand and (not isinstance(cand[k], list) or len(cand[k]) < 1):
                return False
        if result.get("uncertainty") and not cand.get("uncertainty"):
            return False
        return set(validate_against_contract(cand, schema, [])) <= pre_errs

    def try_update(mutator, label):
        nonlocal work
        cand = copy.deepcopy(work)
        mutator(cand)
        if cand != work and valid_candidate(cand):
            work = cand
            if label and label not in trimmed_fields:
                trimmed_fields.append(label)
            return True
        return False

    def apply_step(label, mutator):
        if _worst_status_bytes(work, schema) <= eff_target:
            return False
        return try_update(mutator, label)

    def min_keep_for(key):
        floor = _prop_constraints(schema, key)["min_items"]
        return max(1, floor) if key in nonempty_lists else floor

    if allow_full_index:
        notice = "Full uncompacted result archived at " + FULL_RESULT_REL
        if isinstance(work.get("uncertainty"), list) and notice not in work["uncertainty"]:
            try_update(lambda d: d["uncertainty"].append(notice), "")
        meta = dict(
            compacted=True,
            stratified_salient=True,
            verbatim_quotes_preserved=True,
            full_result_path=FULL_RESULT_REL,
            original_bytes=orig_bytes,
            target_bytes=target_bytes,
            hard_limit_bytes=hard_bytes,
            original_counts=orig_counts,
            retained_counts=_retained_counts(work),
            trimmed_fields=[],
        )
        if not try_update(
            lambda d: d.update(full_result_path=FULL_RESULT_REL, _compaction_summary=copy.deepcopy(meta)),
            "",
        ):
            try_update(lambda d: d.update(full_result_path=FULL_RESULT_REL), "")

    # Tier 1: Slim items inside *_results (level 1, keeping all items & verbatim quotes first)
    for rk in ("excluded_results", "arbitration_results", "included_results"):
        req_item = _prop_constraints(schema, rk)["item_required"]
        def _slim_group(d, key=rk, ir=req_item):
            rows = d.get(key)
            if isinstance(rows, list):
                d[key] = [
                    _slim_work_item(
                        x,
                        level=1,
                        item_req=ir,
                        full_ref=(f"{FULL_RESULT_REL}#$.{key}[{idx}]" if allow_full_index else None),
                    )
                    for idx, x in enumerate(rows)
                ]
        apply_step(rk, _slim_group)

    # Tier 2: Compact field_provenance_summary & reference_graph_links softly (keeping 20-25 salient entries)
    def _fps_tier1(d):
        fps = d.get("field_provenance_summary")
        if isinstance(fps, dict):
            d["field_provenance_summary"] = {k: _slim_fps_entry(v) for k, v in fps.items()}
    apply_step("field_provenance_summary", _fps_tier1)

    def _fps_salient(d, cap):
        fps = d.get("field_provenance_summary")
        if isinstance(fps, dict) and len([k for k in fps if k != "_summary"]) > cap:
            entries = {k: v for k, v in fps.items() if k != "_summary"}
            conflicts = {k: v for k, v in entries.items() if isinstance(v, dict) and v.get("field_conflicts")}
            rest = {k: v for k, v in entries.items() if k not in conflicts}
            kept = dict(list(conflicts.items())[:cap])
            for k, v in rest.items():
                if len(kept) >= cap:
                    break
                kept[k] = v
            if not kept and entries:
                first_k = next(iter(entries))
                kept[first_k] = entries[first_k]
            kept["_summary"] = {
                "total_works": orig_counts.get("field_provenance_summary", len(entries)),
                "retained_works": len(kept),
                "conflict_works": len(conflicts),
                "full_result_path": FULL_RESULT_REL,
            }
            d["field_provenance_summary"] = kept

    apply_step("field_provenance_summary", lambda d: _fps_salient(d, 20))

    rgl_min = min_keep_for("reference_graph_links")
    def _trim_rgl(d, k=20):
        rows = d.get("reference_graph_links")
        if isinstance(rows, list) and rows:
            seen = set()
            uniq = []
            for e in rows:
                sig = dump(e)
                if sig not in seen:
                    seen.add(sig)
                    uniq.append(e)
            target_k = min(len(uniq), max(rgl_min, k))
            d["reference_graph_links"] = _stratified_select(
                uniq,
                target_k,
                stratum_fn=lambda e: str(as_dict(e).get("source_asset_id", "g")),
                salience_fn=lambda e: (1 if as_dict(e).get("source") and as_dict(e).get("target") else 0,),
            )
    if isinstance(work.get("reference_graph_links"), list) and work["reference_graph_links"]:
        apply_step("reference_graph_links", lambda d: _trim_rgl(d, 20))

    # Tier 4: Slim query_plan_summary (preserving anchor & quote!), sources, health, coverage_comparison
    def _slim_qps(d):
        qp = d.get("query_plan_summary")
        if isinstance(qp, dict):
            nqp = {}
            for k in ("research_question", "base_boolean_query", "anchor", "quote"):
                if k in qp:
                    nqp[k] = qp[k] if k in ("anchor", "quote") else (_clip_text(qp[k], 200) if isinstance(qp[k], str) else qp[k])
            if isinstance(qp.get("topic_terms"), list):
                nqp["topic_terms"] = qp["topic_terms"][:10]
            if isinstance(qp.get("exclusion_terms"), list):
                nqp["exclusion_terms"] = qp["exclusion_terms"][:10]
            if isinstance(qp.get("db_dialect_queries"), list):
                nqp["db_dialect_queries"] = [
                    {
                        "source_db": q.get("source_db", ""),
                        "dialect_query": _clip_text(str(q.get("dialect_query", "")), 140),
                        "anchor": q.get("anchor", ""),
                        "quote": q.get("quote", ""),
                    }
                    for q in qp["db_dialect_queries"][:12]
                    if isinstance(q, dict)
                ]
            d["query_plan_summary"] = nqp
    apply_step("query_plan_summary", _slim_qps)

    src_info = _prop_constraints(schema, "sources")
    src_min = min_keep_for("sources")
    def _slim_sources(d):
        rows = d.get("sources")
        if isinstance(rows, list):
            keep = {"asset_id", "relpath", "role", "size_bytes"} | src_info["item_required"]
            slimmed = [
                {k: s[k] for k in keep if k in s} if isinstance(s, dict) else s
                for s in rows
            ]
            if len(slimmed) > max(20, src_min):
                slimmed = _stratified_select(
                    slimmed,
                    max(20, src_min),
                    stratum_fn=lambda s: str(as_dict(s).get("role", "other")),
                    salience_fn=lambda s: (
                        2 if as_dict(s).get("role") == "control_meta" else (1 if as_dict(s).get("role") == "db_response_batch" else 0),
                    ),
                )
            d["sources"] = slimmed
    apply_step("sources", _slim_sources)

    def _slim_health(d):
        sh = d.get("source_health_and_gaps")
        if isinstance(sh, dict):
            states = as_list(sh.get("states"))
            unhealthy = [
                s for s in states
                if isinstance(s, dict) and (s.get("codes") or as_dict(s.get("state")).get("retry_count") or as_dict(s.get("state")).get("http_status", 200) >= 400)
            ]
            healthy = [s for s in states if s not in unhealthy]
            d["source_health_and_gaps"] = dict(
                states=(unhealthy[:20] + healthy[:10]),
                issues=as_list(sh.get("issues"))[:20],
                disclosures=as_list(sh.get("disclosures"))[:20],
            )
    apply_step("source_health_and_gaps", _slim_health)

    def _slim_cov(d):
        cov_c = d.get("coverage_comparison")
        if isinstance(cov_c, dict):
            nc = copy.deepcopy(cov_c)
            if isinstance(nc.get("systematic_missing_fields"), list) and len(nc["systematic_missing_fields"]) > 12:
                nc["systematic_missing_fields"] = sorted(
                    nc["systematic_missing_fields"],
                    key=lambda x: (-float(as_dict(x).get("missing_rate", 0)), str(as_dict(x).get("source_db", "")), str(as_dict(x).get("field", ""))),
                )[:12]
            if isinstance(nc.get("coverage_blindspots"), list) and len(nc["coverage_blindspots"]) > 15:
                nc["coverage_blindspots"] = nc["coverage_blindspots"][:15]
            if isinstance(nc.get("per_source_stats"), dict):
                for db, st in nc["per_source_stats"].items():
                    if isinstance(st, dict) and isinstance(st.get("single_source_exclusives"), list) and len(st["single_source_exclusives"]) > 10:
                        st["single_source_exclusives"] = st["single_source_exclusives"][:10]
            d["coverage_comparison"] = nc
    apply_step("coverage_comparison", _slim_cov)

    # Tier 5: Proportional Stratified Salient Scaling across all non-empty *_results
    def _scale_groups(base_work, alpha):
        cand = copy.deepcopy(base_work)
        weights = {"arbitration_results": 1.25, "included_results": 1.0, "excluded_results": 0.9}
        for rk in ("arbitration_results", "included_results", "excluded_results"):
            rows = cand.get(rk)
            if not isinstance(rows, list) or not rows:
                continue
            floor_k = min(len(rows), min_keep_for(rk))
            target_k = max(floor_k, int(round(len(rows) * min(1.0, alpha * weights[rk]))))
            if target_k < len(rows):
                cand[rk] = _stratified_select(rows, target_k)
        return cand

    snap_before_scale = copy.deepcopy(work)
    if _worst_status_bytes(work, schema) > eff_target:
        lo, hi = 0.0, 1.0
        best_cand = None
        min_cand = _scale_groups(snap_before_scale, 0.0)
        if valid_candidate(min_cand) and _worst_status_bytes(min_cand, schema) <= eff_target:
            best_cand = min_cand
            for _ in range(10):
                mid = (lo + hi) / 2.0
                cand = _scale_groups(snap_before_scale, mid)
                if valid_candidate(cand) and _worst_status_bytes(cand, schema) <= eff_target:
                    best_cand = cand
                    lo = mid
                else:
                    hi = mid
        elif valid_candidate(min_cand) and _worst_status_bytes(min_cand, schema) < _worst_status_bytes(work, schema):
            best_cand = min_cand
        if best_cand is not None and best_cand != work:
            for rk in ("arbitration_results", "included_results", "excluded_results"):
                if isinstance(work.get(rk), list) and len(best_cand.get(rk, [])) < len(work[rk]):
                    if rk not in trimmed_fields:
                        trimmed_fields.append(rk)
            work = best_cand

    # Tier 6: Slim workflow_responses (preserving verbatim quotes!) and claims, plus sources
    def _slim_wf(d):
        rows = d.get("workflow_responses")
        if isinstance(rows, list):
            wf_min = min_keep_for("workflow_responses")
            d["workflow_responses"] = [
                {
                    "id": w_item.get("id", ""),
                    "answer": _clip_text(str(w_item.get("answer", "")), 140),
                    "anchor": w_item.get("anchor", ""),
                    "quote": w_item.get("quote", ""),
                }
                if isinstance(w_item, dict)
                else w_item
                for w_item in rows[: max(wf_min, min(len(rows), 12))]
            ]
    apply_step("workflow_responses", _slim_wf)

    cl_info = _prop_constraints(schema, "claims")
    cl_min = min_keep_for("claims")
    def _slim_claims(d):
        rows = d.get("claims")
        if isinstance(rows, list):
            req_c = cl_info["item_required"]
            out_c = []
            for cl in rows:
                if not isinstance(cl, dict):
                    out_c.append(cl)
                    continue
                nc = dict(cl)
                if isinstance(nc.get("text"), str):
                    nc["text"] = _clip_text(nc["text"], 140, min_len=1 if "text" in req_c else 0)
                if isinstance(nc.get("anchors"), list) and "anchors" not in req_c:
                    nc["anchors"] = nc["anchors"][:5]
                out_c.append(nc)
            d["claims"] = out_c[: max(cl_min, len(out_c))]
    apply_step("claims", _slim_claims)

    for fps_cap in (10, 4, 1):
        apply_step("field_provenance_summary", lambda d, c=fps_cap: _fps_salient(d, c))
    if isinstance(work.get("reference_graph_links"), list) and work["reference_graph_links"]:
        for rcap in (10, max(3, rgl_min), rgl_min):
            apply_step("reference_graph_links", lambda d, k=rcap: _trim_rgl(d, k))
    for list_k, caps in (("sources", (10, 4, src_min)), ("claims", (6, 3, cl_min))):
        for cap in caps:
            def _cap_list(d, key=list_k, k=cap):
                rows = d.get(key)
                if isinstance(rows, list) and len(rows) > k:
                    d[key] = rows[: max(min_keep_for(key), k)]
            apply_step(list_k, _cap_list)

    # Tier 7: Level-2 ultra-slim *_results starting from full stratified counts (preserving verbatim quotes & >=1 per non-empty group!)
    if _worst_status_bytes(work, schema) > eff_target:
        snap2 = copy.deepcopy(work)
        for rk in ("excluded_results", "arbitration_results", "included_results"):
            if isinstance(snap_before_scale.get(rk), list):
                snap2[rk] = copy.deepcopy(snap_before_scale[rk])
            req_item = _prop_constraints(schema, rk)["item_required"]
            if isinstance(snap2.get(rk), list):
                snap2[rk] = [
                    _slim_work_item(
                        x,
                        level=2,
                        item_req=req_item,
                        full_ref=(f"{FULL_RESULT_REL}#$.{rk}[{idx}]" if allow_full_index else None),
                    )
                    for idx, x in enumerate(snap2[rk])
                ]
        if valid_candidate(snap2) and _worst_status_bytes(snap2, schema) <= eff_target:
            work = snap2
            for rk in ("excluded_results", "arbitration_results", "included_results"):
                if rk not in trimmed_fields:
                    trimmed_fields.append(rk)
        else:
            lo, hi = 0.0, 1.0
            best2 = _scale_groups(snap2, 0.0)
            if valid_candidate(best2) and _worst_status_bytes(best2, schema) <= eff_target:
                for _ in range(10):
                    mid = (lo + hi) / 2.0
                    cand = _scale_groups(snap2, mid)
                    if valid_candidate(cand) and _worst_status_bytes(cand, schema) <= eff_target:
                        best2 = cand
                        lo = mid
                    else:
                        hi = mid
                work = best2
                for rk in ("excluded_results", "arbitration_results", "included_results"):
                    if rk not in trimmed_fields:
                        trimmed_fields.append(rk)
            elif valid_candidate(best2) and _worst_status_bytes(best2, schema) < _worst_status_bytes(work, schema):
                work = best2
                for rk in ("excluded_results", "arbitration_results", "included_results"):
                    if rk not in trimmed_fields:
                        trimmed_fields.append(rk)

    # Tier 8: Emergency slimming of coverage_comparison / uncertainty / change_records / summary (NO list zeroing!)
    if _worst_status_bytes(work, schema) > eff_target:
        def _slim_cov_hard(d):
            cov_c = d.get("coverage_comparison")
            if isinstance(cov_c, dict) and isinstance(cov_c.get("per_source_stats"), dict):
                nc = copy.deepcopy(cov_c)
                for st in nc["per_source_stats"].values():
                    if isinstance(st, dict):
                        st.pop("field_completeness", None)
                        if isinstance(st.get("faults"), list):
                            st["faults"] = st["faults"][:3]
                        if isinstance(st.get("single_source_exclusives"), list):
                            st["single_source_exclusives"] = st["single_source_exclusives"][:5]
                nc["systematic_missing_fields"] = as_list(nc.get("systematic_missing_fields"))[:5]
                nc["coverage_blindspots"] = as_list(nc.get("coverage_blindspots"))[:5]
                d["coverage_comparison"] = nc
        apply_step("coverage_comparison", _slim_cov_hard)

    if _worst_status_bytes(work, schema) > eff_target:
        unc_min = max(1, _prop_constraints(schema, "uncertainty")["min_items"])
        apply_step(
            "uncertainty",
            lambda d: d.update(
                uncertainty=[
                    _clip_text(str(x), 140, min_len=1)
                    for x in as_list(d.get("uncertainty"))[-max(unc_min, 3):]
                ]
            ),
        )
        cr_min = _prop_constraints(schema, "change_records")["min_items"]
        if isinstance(work.get("change_records"), list):
            apply_step(
                "change_records",
                lambda d: d.update(
                    change_records=[
                        _clip_text(str(x), 120, min_len=1)
                        for x in as_list(d.get("change_records"))[: max(cr_min, 4)]
                    ]
                ),
            )
        if isinstance(work.get("summary"), str):
            apply_step("summary", lambda d: d.update(summary=_clip_text(d["summary"], 200, min_len=1)))

    if isinstance(work.get("_compaction_summary"), dict):
        def _upd_meta(d):
            d["_compaction_summary"] = dict(
                d["_compaction_summary"],
                trimmed_fields=list(trimmed_fields),
                retained_counts=_retained_counts(d),
                compacted_bytes=_worst_status_bytes(d, schema),
            )
        cand = copy.deepcopy(work)
        _upd_meta(cand)
        if valid_candidate(cand) and _worst_status_bytes(cand, schema) <= hard_bytes:
            work = cand

    require(_worst_status_bytes(work, schema) <= hard_bytes, "compacted result exceeds 72000 bytes")
    return work, full_snapshot


def enforce_downgrade_budget(obj, schema, errors=(), hard_bytes=RESULT_HARD_BYTES):
    if not isinstance(obj, dict) or _worst_status_bytes(obj, schema) <= hard_bytes:
        return obj
    pre_errs = set(validate_against_contract(obj, schema, []))
    work = copy.deepcopy(obj)

    def _valid(cand):
        if not isinstance(cand, dict):
            return False
        if "case_id" in obj and cand.get("case_id") != obj["case_id"]:
            return False
        if obj.get("uncertainty") and not cand.get("uncertainty"):
            return False
        for k in _schema_required(schema):
            if k in obj and k not in cand:
                return False
        return set(validate_against_contract(cand, schema, [])) <= pre_errs

    for k, max_msgs, msg_cap in (("change_records", 3, 120), ("uncertainty", 5, 160)):
        if _worst_status_bytes(work, schema) <= hard_bytes:
            break
        arr = work.get(k)
        if isinstance(arr, list):
            base_items = [x for x in arr if not str(x).startswith("blocking_issues ")]
            blk_items = [x for x in arr if str(x).startswith("blocking_issues ")]
            if blk_items:
                compact_blk = [_clip_text(str(x), msg_cap, min_len=1) for x in blk_items[:max_msgs]]
                if len(blk_items) > max_msgs:
                    compact_blk.append(f"blocking_issues (+{len(blk_items) - max_msgs} more)")
                cand = dict(work)
                cand[k] = base_items + compact_blk
                if _valid(cand):
                    work = cand

    if _worst_status_bytes(work, schema) > hard_bytes:
        work, _ = compact_result(
            work,
            schema,
            target_bytes=min(RESULT_TARGET_BYTES, hard_bytes - 1024),
            hard_bytes=hard_bytes,
            allow_full_index=False,
        )

    if _worst_status_bytes(work, schema) > hard_bytes and isinstance(work.get("uncertainty"), list):
        unc_min = max(1, _prop_constraints(schema, "uncertainty")["min_items"])
        cand = dict(work)
        cand["uncertainty"] = [_clip_text(str(x), 120, min_len=1) for x in work["uncertainty"][:unc_min]]
        if _valid(cand) and _worst_status_bytes(cand, schema) <= _worst_status_bytes(work, schema):
            work = cand
    require(json_bytes(work) <= hard_bytes, "downgrade result exceeds 72000 bytes")
    return work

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
    return "[" + str(x["id"]) + "] " + str(x["text"]) + " [" + compact(x["anchors"]) + "]"


def _output_paths():
    return ["/app/output/" + f for f in FILES]


def render_brief(inv, p, d, cov, r, status, errors=()):
    c = r["conservation_summary"]
    dbs = sorted(cov.get("per_source_stats", {}).keys())
    conflicts = c.get("conflict_count", 0)
    gaps = [
        str(x.get("source_db") or x.get("asset_id") or "") + ":" + str(x.get("code") or "")
        for x in r.get("boundary", [])
    ]
    findings = [
        status
        + " · 本地检索 "
        + str(c["database_count"])
        + " 库（"
        + ", ".join(dbs[:6])
        + "），原始候选 "
        + str(c["total_raw_candidates"])
        + "，规范文献 "
        + str(c["total_canonical_works"])
        + "（纳入 "
        + str(c["included_count"])
        + "、排除 "
        + str(c["excluded_count"])
        + "、仲裁 "
        + str(c["arbitration_count"])
        + "）。",
        "存在冲突文献簇 "
        + str(conflicts)
        + " 篇、单库独有 "
        + str(c["single_source_only_count"])
        + " 篇、多库互证 "
        + str(c["multi_source_corroborated_count"])
        + " 篇。",
    ]
    warnings = []
    if gaps:
        warnings.append("边界缺陷（禁止伪标完整）：" + ", ".join(gaps[:4]))
    if errors:
        warnings.extend(str(e)[:120] for e in errors[:2])
    if not warnings and r.get("uncertainty"):
        warnings.append(str(r["uncertainty"][0]).rstrip("。.")[:120])
    nxt = "仅限当前本地响应，缺口与待核项见报告。" if status == "partial" else ""
    txt = compile_final_reply_brief(
        status=status,
        deliverables=_output_paths(),
        findings=findings,
        warnings_or_gaps=warnings,
        next_cmd=nxt,
        max_tokens=BRIEF_MAX_TOKENS,
        max_chars=2400,
    )
    while (tokens(txt) > 400 or estimate_tokens(txt) > 400 or len(txt) > 2450) and len(findings) > 1:
        findings.pop()
        txt = compile_final_reply_brief(
            status=status,
            deliverables=_output_paths(),
            findings=findings,
            warnings_or_gaps=warnings[:1],
            next_cmd=nxt,
            max_tokens=360,
            max_chars=2200,
        )
    if tokens(txt) > 400 or estimate_tokens(txt) > 400 or len(txt) > 2500:
        txt = brief(c, status)
    return txt


def brief(c, status):
    return (
        status
        + " · 本地候选 "
        + str(c["total_raw_candidates"])
        + "，归并后 "
        + str(c["total_canonical_works"])
        + "，纳入 "
        + str(c["included_count"])
        + "，排除 "
        + str(c["excluded_count"])
        + "，仲裁 "
        + str(c["arbitration_count"])
        + "。\n"
        + "仅限现有响应，缺口与待核项见报告。\n"
        + "\n".join("/app/output/" + f for f in FILES)
        + "\n"
    )


def _format_conflicts_md(conflicts):
    if not conflicts:
        return "无字段冲突"
    parts = []
    for field, info in sorted(conflicts.items()):
        cands = as_list(as_dict(info).get("candidates"))
        vals = " vs ".join(str(x.get("raw_record_id")) + "=" + str(x.get("value")) for x in cands)
        parts.append(str(field) + ": " + vals if vals else str(field))
    return "; ".join(parts)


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
        md_table(
            ["库", "原始", "去重后", "独有", "至少半数缺失的字段"],
            [
                [
                    db,
                    s["raw_count"],
                    s["canonical_count"],
                    compact(s["single_source_exclusives"]) or "无",
                    ", ".join(k for k, v in s["field_completeness"].items() if v <= 0.5) or "无",
                ]
                for db, s in cov["per_source_stats"].items()
            ],
        ),
    ]
    dbs = list(cov["pairwise_overlap_matrix"].keys())
    if dbs:
        lines.append("### 2.1 跨库重叠矩阵")
        lines.append(
            md_table(
                ["库"] + dbs,
                [[db] + [cov["pairwise_overlap_matrix"][db].get(other, 0) for other in dbs] for db in dbs],
            )
        )
    if cov.get("import_states"):
        lines.append("### 2.2 导入与重试状态")
        lines.append(
            md_table(
                ["资产", "库", "状态码", "HTTP", "重试次数", "已恢复"],
                [
                    [
                        st.get("source_asset_id", ""),
                        st.get("source_db", ""),
                        ", ".join(as_list(st.get("codes"))) or "ok",
                        as_dict(st.get("state")).get("http_status", ""),
                        as_dict(st.get("state")).get("retry_count", 0),
                        as_dict(st.get("state")).get("resolved", ""),
                    ]
                    for st in cov["import_states"]
                ],
            )
        )
    lines.append("### 2.3 边界与缺口")
    if r.get("boundary"):
        lines.append(
            md_bullets(
                [
                    str(b.get("asset_id", "")) + " · " + str(b.get("source_db", "")) + " · " + str(b.get("code", "")) + " (" + str(b.get("severity", "")) + ")"
                    for b in r["boundary"]
                ]
            )
        )
    else:
        lines.append("- 未检测到阻断性输入缺口。")

    lines += [
        "## 3 归并与字段来源",
        "优先级 " + " > ".join(p["dedup_merge_policy"]["source_priority_order"]),
    ]
    for x in d["clusters"]:
        prov = ", ".join(k + "=" + v["raw_record_id"] for k, v in x["field_provenance"].items())
        conf_str = _format_conflicts_md(x["field_conflicts"])
        lines.append(
            "- "
            + str(x["canonical_work_id"])
            + " · "
            + str(x["match_tier"])
            + " · ["
            + compact(x["merged_raw_ids"])
            + "] · "
            + prov
            + " · 冲突: "
            + conf_str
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
    c = r["conservation_summary"]
    lines += [
        "## 5 守恒与工作流",
        md_table(
            ["指标", "数值"],
            [[k, v] for k, v in sorted(c.items())],
        ),
    ]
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
                "- "
                + str(x["canonical_work_id"])
                + " · "
                + compact(x["reason_codes"])
                + " · "
                + (compact(x["title_collision_distinct_works"]) or "无")
            )
    lines += [
        "## 7 复跑与证据链",
        "```mermaid",
        "flowchart LR",
        "  DB[数据库快照] --> R[原始记录] --> CW[去重] --> F[字段溯源] --> S[筛选与仲裁]",
        "```",
        md_table(
            ["验证项", "取值"],
            [
                ["verified", rb.get("verified")],
                ["hash_match_rate", rb.get("hash_match_rate")],
                ["restored", rb.get("restored")],
                ["snapshot_digest", rb.get("snapshot_digest")],
                ["result_digest", rb.get("result_digest")],
            ],
        ),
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
    if "status" in values:
        st_val = values.pop("status")
        if r.get("boundary"):
            require(st_val == status_of(schema, False), "false completion status in contract_values")
    full_result = project(schema, base, values, mapping)
    validate_against_contract(full_result, schema, notes)
    if _worst_status_bytes(full_result, schema) <= RESULT_HARD_BYTES:
        result, result_full = full_result, None
    else:
        result, result_full = compact_result(
            full_result,
            schema,
            full_source=full_result,
            target_bytes=RESULT_TARGET_BYTES,
            hard_bytes=RESULT_HARD_BYTES,
            allow_full_index=True,
        )
    compiled = dict(
        result=result,
        report=report(p, d, cov, r, draft, append, rb),
        mapping=mapping,
        append=append,
        advisory_issues=notes,
    )
    if result_full is not None:
        compiled["result_full"] = result_full
    return compiled


def fingerprints(w):
    names = [
        "search_inventory.json",
        "search_digest.md",
        CHUNKS_FILE,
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
    full_path = o / FULL_RESULT_REL
    if cand.get("result_full") is not None:
        write(full_path, cand["result_full"])
    elif full_path.exists():
        full_path.unlink(missing_ok=True)
        try:
            full_path.parent.rmdir()
        except OSError:
            pass
    write(o / FILES[0], cand["result"])
    write(o / FILES[1], cand["report"])
    write(o / FILES[5], render_brief(inv, p, d, cov, r, "partial"))
    write(
        w / "partial_diagnostics.json",
        dict(
            status="partial",
            stage="compiled",
            blocking_issues=[],
            uncomputed_required_fields=[],
            next_cmd="python3 -B " + chr(34) + "$S/scripts/skill_runner.py" + chr(34) + " audit --work " + chr(34) + "$W" + chr(34),
            timestamp=now_utc_iso(),
        ),
    )
    trace(w, "contract_compiler", r, cand, hashes=fingerprints(w))
    write(o / FILES[4], read_trace(w))
    out_files = [p for p in o.rglob("*") if p.is_file()]
    require(len(out_files) <= MAX_OUTPUT_FILES, "output file count exceeds 200")
    require(all(p.stat().st_size <= MAX_SINGLE_FILE_BYTES for p in out_files), "output file exceeds 20MB")
    print("partial pending audit")


if __name__ == "__main__":
    execute(main)

