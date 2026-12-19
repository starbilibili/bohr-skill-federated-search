"""Evidence-grounded screening reconciler with S18 prose-number & bibliography tolerance."""

from federated_dedup_and_merge import *

LABELS = {
    "total_raw_candidates": "原始候选|候选文献|候选|原始条目|raw candidates?",
    "total_canonical_works": "规范文献|规范|去重后|归并后|去重留存|留存文献|canonical works?",
    "included_count": "纳入|入选|included",
    "excluded_count": "排除|excluded",
    "arbitration_count": "仲裁|待复核|arbitration",
    "within_batch_dedup_merged_count": "合并|去重合并|merged",
    "corrupt_or_unparseable_count": "损坏|无法解析",
    "single_source_only_count": "单库独有|单库独占",
    "multi_source_corroborated_count": "跨库互证|多库互证",
    "database_count": "检索库|数据库|来源库",
    "conflict_count": "冲突|conflicts?",
}
GROUPS = dict(
    included_rationales="INCLUDED",
    excluded_rationales="EXCLUDED",
    arbitration_items="ARBITRATION_REQUIRED",
)

GLOBAL_ONLY_KEYS = {
    "total_raw_candidates",
    "total_canonical_works",
    "included_count",
    "excluded_count",
    "arbitration_count",
    "within_batch_dedup_merged_count",
    "corrupt_or_unparseable_count",
    "single_source_only_count",
    "multi_source_corroborated_count",
    "database_count",
    "conflict_count",
}


def mask_quotes(s, quotes):
    for q in quotes:
        if q and not str(q).strip().isdigit():
            s = s.replace("“" + q + "”", " ").replace(chr(34) + q + chr(34), " ")
    return s


YEAR = r"(?:18|19|20)\d{2}"
WORK_UNIT = r"(?:文献|记录|候选|条目|研究|papers?\b|records?\b|stud(?:y|ies)\b|works?\b)"
NON_WORK = r"(?:terms?|criteria|steps?|rules?|queries|标准|条件|步骤?|规则|术语|检索词|检索式|数据源|来源库|数据库|页|pages?|tokens?|chars?)"
COUNT_LABELS = {a: k for k, v in LABELS.items() for a in [k] + v.split("|")}
LABEL_ALT = "|".join(
    sorted(
        {a for k, v in LABELS.items() for a in [k] + v.split("|")},
        key=len,
        reverse=True,
    )
)
LABELED_COUNT = re.compile(
    "("
    + LABEL_ALT
    + ")"
    + r"(?:总计数|总计|总数|数量|条数|数|共计|共|有|为|计|了|[:：=|\s*])*"
    + r"(\d+(?:\.\d+)?)(?!\d|\.\d)\s*"
    + r"(?=条|篇|个|项|次|种|份|$|[,，。；;.)）]|"
    + WORK_UNIT
    + r")",
    re.I,
)
LOCAL_DB_SUBJECT = re.compile(
    r"\b(crossref|europepmc|pubmed|openalex|scopus|arxiv|publisher|local_bib_ris)\b"
    r"|(本地导出|本地Bib|本地RIS|CW\d+|R\d+)",
    re.I,
)
GLOBAL_MOD_RX = re.compile(
    r"(全局|总体|整体|全部|总计|汇总|合计|总数|总量|共计|总共有?|\b(?:all|total|overall|global)\b|_count)",
    re.I,
)


def _resolve_label_key(token):
    t = token.lower()
    if t in COUNT_LABELS:
        return COUNT_LABELS[t]
    for k, pat in LABELS.items():
        if re.fullmatch(k + "|" + pat, token, re.I):
            return k
    return None


def _per_source_value(db_stats, key):
    if not isinstance(db_stats, dict):
        return None
    mapping = {
        "total_raw_candidates": db_stats.get("raw_count"),
        "total_canonical_works": db_stats.get("canonical_count"),
        "included_count": db_stats.get("included_count"),
        "single_source_only_count": len(as_list(db_stats.get("single_source_exclusives"))),
    }
    return mapping.get(key)

def _active_local_subject(prefix):
    """Return the last local subject match if it is still in-scope (not closed inside parens and not a multi-db list)."""
    locs = list(LOCAL_DB_SUBJECT.finditer(prefix))
    if not locs:
        return None
    last_loc = locs[-1]
    between = prefix[last_loc.end() :]
    if GLOBAL_MOD_RX.search(between):
        return None
    # If the subject appeared inside parentheses that closed before this count (e.g. "6 库（a, b, scopus），原始候选 12"),
    # its scope ended at the closing paren.
    opens = between.count("(") + between.count("（")
    closes = between.count(")") + between.count("）")
    if closes > opens:
        return None
    # If multiple distinct local subjects are listed immediately together with commas/顿号 without per-item counts,
    # treat as an enumeration rather than a single local subject.
    if len(locs) >= 2:
        prev_loc = locs[-2]
        gap = prefix[prev_loc.end() : last_loc.start()]
        if not re.search(r"\d", gap) and re.fullmatch(r"[\s,，、/与和and]+", gap, re.I):
            return None
    return last_loc


def verify_search_numbers(s, counts, quotes=(), *, per_source=None):
    s = mask_quotes(s, quotes)
    s = re.sub(r"`[^`]+`", " · ", s)
    s = re.sub(r"\[(?:C|R|S|A|Q)\d+(?:[^\]]*)\]", " · ", s, flags=re.I)
    s = re.sub(TAX["whitelist"], "·", s, flags=re.I)
    s = re.sub(r"(?:^|(?<=[;；\s]))\d{1,3}\.\s+|(?:^|(?<=[;；\s]))\d{1,2}\)\s+", " ", s, flags=re.M)
    s = re.sub(
        r"(?i)(?:\b(?:limit|offset|page|per_page|max_chars|top|tier|L[12])\s*[:=≤<>]?\s*\d+"
        r"|\b\d+\s*(?:tokens?|chars?|字符|次请求|ms|s|秒|分钟)\b)",
        " · ",
        s,
    )

    def mask_token(m):
        if m["year"] and re.search(r"(?:_count|数|总计|共|[:：=])\s*$", s[: m.start()], re.I):
            return m[0]
        return "·"

    s = re.sub(
        rf"(?<!\d){YEAR}(?=\s*(?:年|[-–—]|vs\b|and\b|stud(?:y|ies)\b|papers?\b|[,，]\s*{YEAR}))"
        rf"|(?<!\d)(?P<year>{YEAR})(?=\s*$)"
        r"|\d+(?:\.\d+)?\s*[%％]|\b(?:database|step)\s+\d+\b|第\s*\d+\s*(?:个|步|条|项)?",
        mask_token,
        s,
        flags=re.I,
    )

    for clause in re.split(r"[。；;!?！？\n]+", s):
        if not clause.strip():
            continue
        for m in LABELED_COUNT.finditer(clause):
            if re.search(NON_WORK + r"\s*$", clause[: m.start()], re.I):
                continue
            tail = clause[m.end() :]
            if re.match(
                r"[条个项次种份]\s*(?!" + WORK_UNIT + r")[\u4e00-\u9fff]{0,8}" + NON_WORK,
                tail,
                re.I,
            ):
                continue
            key = _resolve_label_key(m[1])
            if not key:
                continue
            raw_tok = m[1]
            prefix = clause[: m.start()]
            last_loc = _active_local_subject(prefix)
            if last_loc and raw_tok.lower() not in GLOBAL_ONLY_KEYS:
                between = prefix[last_loc.end() :]
                if not GLOBAL_MOD_RX.search(between + " " + raw_tok):
                    db_name = (last_loc.group(1) or "").lower()
                    if per_source and db_name in per_source:
                        expected_local = _per_source_value(per_source[db_name], key)
                        if expected_local is not None:
                            require(float(m[2]) == float(expected_local), "false per-source count " + m[0])
                    continue
            require(key in counts and float(m[2]) == float(counts[key]), "false count " + m[0])

        for m in re.finditer(r"(\d+)\s*(?:个|座)?\s*(?:数据库|库|databases\b)", clause, re.I):
            require(int(m[1]) == counts["database_count"], "false database count")

        for m in re.finditer(r"(?:共计?|总计)\s*(\d+)\s*[条篇项个份]?\s*" + WORK_UNIT, clause, re.I):
            require(int(m[1]) in counts.values(), "false total")

        for m in re.finditer(
            r"(\d+)\s*(?:条|篇|项)\s*(?:文献|记录)?\s*(?:被|获|需|待)?"
            r"(纳入|排除|仲裁|合并|损坏)(?!\s*" + NON_WORK + ")",
            clause,
        ):
            key = _resolve_label_key(m[2])
            prefix = clause[: m.start()]
            last_loc = _active_local_subject(prefix)
            if last_loc:
                db_name = (last_loc.group(1) or "").lower()
                if per_source and db_name in per_source:
                    expected_local = _per_source_value(per_source[db_name], key)
                    if expected_local is not None:
                        require(int(m[1]) == int(expected_local), "false per-source count " + m[0])
                continue
            require(int(m[1]) == counts[key], "false count " + m[0])
    return True


def conservation(inv, d):
    c = d["conservation_summary"]
    xs = d["clusters"]
    n = len(xs)
    ids = [r["raw_record_id"] for r in inv["records"]]
    require(
        Counter(ids)
        == Counter(
            [i for x in xs for i in x["merged_raw_ids"]] + d["corrupt_or_unparseable"]
        ),
        "partition",
    )
    for disp in GROUPS.values():
        require(
            c[disp.split("_")[0].lower() + "_count"]
            == sum(x["disposition"] == disp for x in xs),
            "disposition",
        )
    require(
        len(ids)
        == c["total_raw_candidates"]
        == n + c["within_batch_dedup_merged_count"] + c["corrupt_or_unparseable_count"],
        "raw sum",
    )
    require(
        n
        == c["total_canonical_works"]
        == sum(c[k + "_count"] for k in ("included", "excluded", "arbitration")),
        "canonical sum",
    )
    require(
        c["single_source_only_count"] == sum(len(x["source_dbs"]) == 1 for x in xs)
        and n == c["single_source_only_count"] + c["multi_source_corroborated_count"],
        "source sum",
    )
    return c


def check_values(obj, c, records, record=None, metadata=False):
    if isinstance(obj, list):
        for v in obj:
            check_values(v, c, records, record, metadata)
    if not isinstance(obj, dict):
        return
    if "canonical_work_id" in obj:
        record = records.get(obj["canonical_work_id"])
        metadata = False
    for k, v in obj.items():
        if (
            k in ("advisory_issues", "text_spec", "raw", "sources")
            or metadata
            and k in ("title", "year", "version")
        ):
            continue
        if k in c:
            require(v == c[k], "false count " + k)
        field = {
            "year": "published_year",
            "cited_by_count": "citation_count",
            "DOI": "doi",
            "PMID": "pmid",
        }.get(k, k)
        if record and field in RULES["fields"] + [
            "disposition",
            "rank_order",
            "reason_codes",
            "source_dbs",
            "field_conflicts",
            "field_provenance",
        ]:
            require(record.get(field) == v, "forged " + field)
            continue
        if not record and field in (
            "doi",
            "pmid",
            "pmcid",
            "arxiv_id",
            "citation_count",
            "published_year",
            "indexed_date",
        ):
            require(
                any(x.get(field) == v for x in records.values()), "unknown " + field
            )
        check_values(v, c, records, record, metadata or (not record and k == "contract_values"))


MISSING_VALUES = {"missing", "none", "null", "unknown", "na", "n/a", "缺失", "未知", "空"}
CW_FIELDS = {
    "doi": "doi",
    "pmid": "pmid",
    "发表年": "published_year",
    "year": "published_year",
    "published_year": "published_year",
    "被引数": "citation_count",
    "citation_count": "citation_count",
}
DOI_TOKEN = r"10\.\d{4,}/[^\s，。,；;\]）)]+"
BIB_VAL_ITEM = r"(?:" + DOI_TOKEN + r"|[\w.-]+)"
BIB_PATTERN = re.compile(
    r"((?:CW\d+(?:\s*(?:[,、/]|\b(?:and|与|和)\b)\s*CW\d+)*))\s*的?\s*("
    + "|".join(CW_FIELDS)
    + r")(\s*(?:[:：=]|\b(?:is|are|was|were)\b|[为是]|\s)\s*)"
    + r"("
    + BIB_VAL_ITEM
    + r"(?:\s*(?:/|,|、|\b(?:vs\.?|或|and)\b)\s*"
    + BIB_VAL_ITEM
    + r")*)",
    re.I,
)


def verify_bibliography(s, works):
    for m in BIB_PATTERN.finditer(s):
        cids = [c.upper() for c in re.findall(r"CW\d+", m[1], re.I)]
        field = CW_FIELDS[m[2].lower()]
        sep = m[3]
        raw_val = m[4].rstrip(".").lower()
        if raw_val in MISSING_VALUES:
            continue
        if field == "published_year":
            raw_val = re.sub(r"(\d{4})年", r"\1", raw_val)
        if field == "doi":
            values = [
                v.strip().rstrip(".")
                for v in re.split(r"\s+(?:vs\.?|或|and)\s+|\s*[,、]\s*", raw_val)
                if v.strip()
            ]
        else:
            values = [
                v.strip().rstrip(".")
                for part in re.split(r"\s+(?:vs\.?|或|and)\s+", raw_val)
                for v in re.split(r"\s*[/,、]\s*", part)
                if v.strip()
            ]
        values = [v for v in values if v not in MISSING_VALUES]
        if not values:
            continue
        has_assign = bool(re.search(r"[:：=为是]|\b(?:is|are|was|were)\b", sep, re.I))
        if not has_assign and not any(re.search(r"\d", v) for v in values):
            # Prose phrase like "CW002 published_year conflicts" or "CW001 DOI differs", not a value assertion.
            continue
        allowed_per_work = []
        for cid in cids:
            require(cid in works, "unknown canonical_work_id " + cid)
            work = works[cid]
            candidates = work["field_conflicts"].get(field, {}).get("candidates", [])
            allowed = {str(x["value"]).lower() for x in candidates}
            if field in work and work[field] not in ("", None):
                allowed.add(str(work[field]).lower())
            allowed_per_work.append(allowed)
        if len(cids) == 1:
            allowed = allowed_per_work[0]
            require(all(v in allowed for v in values), "false bibliographic value: " + m[0][:80])
        elif len(values) == len(cids):
            for allowed, v in zip(allowed_per_work, values):
                require(v in allowed, "false bibliographic value: " + m[0][:80])
        else:
            union_allowed = set().union(*allowed_per_work)
            require(all(v in union_allowed for v in values), "false bibliographic value: " + m[0][:80])


def reconcile(w, payload, draft="", acc=None):
    local_acc = acc if acc is not None else ErrorAccumulator("screening_reconcile")
    inv, p, d, cov = check_merge(w)
    check_schema(payload, "screening_payload", acc=local_acc)
    ph = has_placeholder_guard(payload)
    local_acc.check(
        not ph,
        "PLACEHOLDER_GUARD",
        "placeholder markers in payload: " + str(ph[:3]),
        path="$.payload",
        fix_hint="Replace all placeholder strings with grounded evidence.",
    )
    if draft:
        dph = has_placeholder_guard(draft)
        local_acc.check(
            not dph,
            "DRAFT_PLACEHOLDER",
            "placeholder markers in draft: " + str(dph[:3]),
            path="$.draft",
            fix_hint="Remove placeholder markers from draft.md.",
        )
    if local_acc.has_errors and not all(k in payload for k in (*GROUPS, "workflow_responses", "claims", "uncertainty", "contract_values", "source_gap_disclosures")):
        local_acc.raise_if_errors()

    c = conservation(inv, d)
    docs = evidence(w)
    works = {x["canonical_work_id"]: x for x in d["clusters"]}
    raw = {x["raw_record_id"]: x for x in inv["records"]}
    quotes = []
    reviews = {}

    def quote(anchor, q, path):
        ok = anchor in docs and quote_in_text(q, docs[anchor]["text"])
        local_acc.check(
            ok,
            "BAD_QUOTE",
            "bad quote " + str(anchor) + " at " + path,
            path=path,
            fix_hint="Copy a literal substring from anchor " + str(anchor) + " in source_chunks/inspect.",
        )
        if ok:
            quotes.append(q)

    for k, disp in GROUPS.items():
        items = as_list(payload.get(k))
        expected_ids = Counter(i for i, x in works.items() if x["disposition"] == disp)
        actual_ids = Counter(as_dict(x).get("canonical_work_id") for x in items)
        local_acc.check(
            actual_ids == expected_ids,
            "CLUSTER_COVERAGE",
            "missing/extra " + k,
            path="$." + k,
            fix_hint="Provide exactly one entry per " + disp + " cluster from merged_search_results.json.",
        )
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            cid = item.get("canonical_work_id")
            if cid not in works:
                local_acc.add(
                    "UNKNOWN_CLUSTER",
                    "unknown canonical_work_id " + str(cid),
                    path="$." + k + "[" + str(idx) + "].canonical_work_id",
                    fix_hint="Use canonical_work_id values from merged_search_results.json.",
                )
                continue
            x = works[cid]
            anchor = as_str(item.get("evidence_anchor"))
            local_acc.check(
                anchor in x["merged_raw_ids"],
                "WRONG_CLUSTER_ANCHOR",
                "wrong cluster anchor " + anchor + " for " + str(cid),
                path="$." + k + "[" + str(idx) + "].evidence_anchor",
                fix_hint="Pick anchor from " + str(x["merged_raw_ids"]) + ".",
            )
            quote(anchor, as_str(item.get("evidence_quote")), "$." + k + "[" + str(idx) + "].evidence_quote")
            for field, info in x["field_provenance"].items():
                local_acc.check(
                    raw[info["raw_record_id"]][field] == x[field] == info["adopted_value"],
                    "PROVENANCE_MISMATCH",
                    "provenance mismatch on " + str(cid) + "." + field,
                    path="$." + k + "[" + str(idx) + "]",
                )
            support = []
            for field, conf in x["field_conflicts"].items():
                for v in conf["candidates"]:
                    a = v["raw_record_id"]
                    q = dump(v["value"])
                    quote(a, q, "$." + k + "[" + str(idx) + "].support")
                    support.append(dict(anchor=a, field=field, quote=q))
            for a in x["title_collision_distinct_works"]:
                q = dump(raw[a]["title"])
                quote(a, q, "$." + k + "[" + str(idx) + "].collision")
                support.append(dict(anchor=a, field="collision", quote=q))
            if "RETRACTION" in x["reason_codes"]:
                a = next(
                    i
                    for i in x["merged_raw_ids"]
                    if raw[i]["retraction_status"] == "flagged"
                )
                quote(a, "flagged", "$." + k + "[" + str(idx) + "].retraction")
                support.append(dict(anchor=a, field="retraction_status", quote="flagged"))
            reviews[cid] = dict(**item, support=support)

    wf_items = as_list(payload.get("workflow_responses"))
    local_acc.check(
        Counter(as_dict(x).get("id") for x in wf_items)
        == Counter(q["id"] for q in inv["workflow_questions"]),
        "WORKFLOW_COVERAGE",
        "workflow coverage mismatch",
        path="$.workflow_responses",
        fix_hint="Answer every workflow question from search_inventory.json.",
    )
    for idx, x in enumerate(wf_items):
        if isinstance(x, dict):
            quote(as_str(x.get("anchor")), as_str(x.get("quote")), "$.workflow_responses[" + str(idx) + "].quote")

    boundary = [x for x in inv["issues"] if x["severity"] == "boundary"]
    disclosures = as_list(payload.get("source_gap_disclosures"))
    for x in boundary:
        local_acc.check(
            any(x["code"] in dump(v) and x["asset_id"] in dump(v) for v in disclosures),
            "UNDISCLOSED_BOUNDARY",
            "undisclosed " + dump(x),
            path="$.source_gap_disclosures",
            fix_hint="Include all boundary issues from search_inventory.json in source_gap_disclosures.",
        )

    claims = as_list(payload.get("claims"))
    local_acc.check(
        {as_dict(x).get("category") for x in claims} == set(TAX["categories"])
        and len({as_dict(x).get("id") for x in claims}) == len(claims),
        "CLAIM_COVERAGE",
        "claim coverage incomplete or duplicate ids",
        path="$.claims",
        fix_hint="Cover all 6 taxonomy categories with unique claim ids.",
    )
    for idx, x in enumerate(claims):
        if isinstance(x, dict):
            local_acc.check(
                set(as_list(x.get("anchors"))) <= set(docs)
                and "\n" not in as_str(x.get("text"))
                and bool(re.fullmatch(r"[\w.-]+", as_str(x.get("id")))),
                "CLAIM_ANCHOR_OR_ID",
                "invalid claim anchor/id at $.claims[" + str(idx) + "]",
                path="$.claims[" + str(idx) + "]",
                fix_hint="Use valid anchors from evidence, single-line text, and alphanumeric/dash claim id.",
            )

    try:
        check_values(payload, c, works)
    except ValueError as exc:
        local_acc.add("FORGED_VALUE", str(exc)[:300], path="$.payload", fix_hint="Use exact counts/fields from merged_search_results.json.")

    per_src = cov.get("per_source_stats")
    for s in strings([payload, draft]):
        s_masked = mask_quotes(s, quotes)
        try:
            verify_search_numbers(s_masked, c, per_source=per_src)
        except ValueError as exc:
            local_acc.add("PROSE_NUMBER", str(exc)[:300], path="$.prose", fix_hint="Align counts with conservation_summary or qualify per-database/work context.")
        ov = overclaim_scan(s_masked)
        local_acc.check(
            not ov,
            "OVERCLAIM",
            "unsupported claim: " + str(ov[:3]),
            path="$.prose",
            fix_hint="Remove or negate unsupported coverage/global/fulltext claims.",
        )
        try:
            verify_bibliography(s_masked, works)
        except ValueError as exc:
            local_acc.add("BIBLIOGRAPHY", str(exc)[:300], path="$.prose", fix_hint="Use exact bibliographic values from merged_search_results.json.")

    if boundary:
        local_acc.check(
            payload.get("status") != "complete"
            and as_dict(payload.get("contract_values")).get("status") != "complete",
            "FALSE_COMPLETION",
            "false completion while boundary faults exist",
            path="$.contract_values.status",
            fix_hint="Leave status partial when boundary issues are present.",
        )

    if acc is None:
        local_acc.raise_if_errors()

    return dict(
        conservation_summary=c,
        reviews=reviews,
        workflow_responses=payload["workflow_responses"],
        claims=claims,
        boundary=boundary,
        uncertainty=payload["uncertainty"],
        source_gap_disclosures=payload["source_gap_disclosures"],
    )


def snippet(r):
    return (
        "\n".join(
            str(i) + " [" + str(x["evidence_anchor"]) + "] " + str(x["rationale"]) + " “" + str(x["evidence_quote"]) + "”"
            for i, x in sorted(r["reviews"].items())
        )
        + "\n"
    )


def main():
    a = parser("payload").parse_args()
    w = a.work
    payload = load(a.payload)
    r = reconcile(w, payload)
    write(w / "screening_payload.json", payload)
    write(w / "reconciled_search.json", r)
    write(w / "verified_search_snippet.md", snippet(r))
    trace(w, "screening_reconcile", payload, r)
    print("verified", len(r["reviews"]))


if __name__ == "__main__":
    execute(main)

