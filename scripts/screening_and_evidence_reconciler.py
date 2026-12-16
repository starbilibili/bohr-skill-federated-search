from federated_dedup_and_merge import *

LABELS = {
    "total_raw_candidates": "原始候选|候选文献|候选|原始条目|raw candidates",
    "total_canonical_works": "规范文献|规范|去重后|归并后|canonical works",
    "included_count": "纳入|入选|included",
    "excluded_count": "排除|excluded",
    "arbitration_count": "仲裁|待复核|arbitration",
    "within_batch_dedup_merged_count": "合并|去重合并|merged",
    "corrupt_or_unparseable_count": "损坏|无法解析",
    "single_source_only_count": "单库独有|单库独占",
    "multi_source_corroborated_count": "跨库互证|多库互证",
    "database_count": "检索库|数据库|来源库",
    "conflict_count": "冲突|conflicts",
}
GROUPS = dict(
    included_rationales="INCLUDED",
    excluded_rationales="EXCLUDED",
    arbitration_items="ARBITRATION_REQUIRED",
)


def mask_quotes(s, quotes):
    for q in quotes:
        if q:
            s = s.replace("“" + q + "”", " ").replace('"' + q + '"', " ")
    return s


YEAR = r"(?:18|19|20)\d{2}"
WORK_UNIT = r"(?:文献|记录|候选|条目|研究|papers?\b|records?\b|stud(?:y|ies)\b|works?\b)"
NON_WORK = r"(?:terms?|criteria|steps?|rules?|标准|条件|步骤?|规则|术语|检索词|数据源|来源库|数据库)"
COUNT_LABELS = {a: k for k, v in LABELS.items() for a in [k] + v.split("|")}
LABELED_COUNT = re.compile(
    "(" + "|".join(sorted(COUNT_LABELS, key=len, reverse=True)) + ")"
    r"(?:总计数|总计|总数|数量|条数|数|共计|共|有|为|计|了|[:：=|\s*])*"
    r"(\d+(?:\.\d+)?)(?!\d|\.\d)\s*"
    r"(?=条|篇|个|项|次|种|份|$|[,，。；;.)）]|" + WORK_UNIT + r")",
    re.I,
)


def verify_search_numbers(s, counts, quotes=()):
    s = mask_quotes(s, quotes)
    # Keep a separator so numbers on opposite sides of a masked token never join.
    s = re.sub(TAX["whitelist"], "·", s, flags=re.I)
    def mask_token(m):
        if m["year"] and re.search(r"(?:_count|数|总计|共|[:：=])\s*$", s[:m.start()], re.I):
            return m[0]
        return "·"

    s = re.sub(
        rf"(?<!\d){YEAR}(?=\s*(?:年|[-–—]|vs\b|and\b|stud(?:y|ies)\b|papers?\b|[,，]\s*{YEAR}))"
        rf"|(?<!\d)(?P<year>{YEAR})(?=\s*$)"
        r"|\d+(?:\.\d+)?\s*[%％]|\b(?:database|step)\s+\d+\b|第\s*\d+\s*(?:个|步|条|项)?",
        mask_token, s, flags=re.I,
    )
    for m in LABELED_COUNT.finditer(s):
        if re.search(NON_WORK + r"\s*$", s[:m.start()], re.I):
            continue
        tail = s[m.end():]
        if re.match(r"[条个项次种份]\s*(?!" + WORK_UNIT + r")[\u4e00-\u9fff]{0,8}" + NON_WORK,
                    tail, re.I):
            continue
        require(float(m[2]) == counts[COUNT_LABELS[m[1].lower()]], "false count " + m[0])
    for m in re.finditer(r"(\d+)\s*(?:个|座)?\s*(?:数据库|库|databases\b)", s, re.I):
        require(int(m[1]) == counts["database_count"], "false database count")
    for m in re.finditer(r"(?:共计?|总计)\s*(\d+)\s*[条篇项个份]?\s*" + WORK_UNIT, s, re.I):
        require(int(m[1]) in counts.values(), "false total")
    for m in re.finditer(
        r"(\d+)\s*(?:条|篇|项)\s*(?:文献|记录)?\s*(?:被|获|需|待)?"
        r"(纳入|排除|仲裁|合并|损坏)(?!\s*" + NON_WORK + ")",
        s,
    ):
        require(int(m[1]) == counts[COUNT_LABELS[m[2]]], "false count " + m[0])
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
        record = records[obj["canonical_work_id"]]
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
    "doi": "doi", "pmid": "pmid", "发表年": "published_year", "year": "published_year",
    "published_year": "published_year", "被引数": "citation_count", "citation_count": "citation_count",
}


def verify_bibliography(s, works):
    for m in re.finditer(
        r"(CW\d+)\s*的?\s*(" + "|".join(CW_FIELDS) + r")\s*[:：为= ]*\s*"
        r"([\w.-]+(?:\s*(?:/|\bvs\.?\s+(?=\d))\s*[\w.-]+)*)", s, re.I
    ):
        work = works[m[1].upper()]
        field = CW_FIELDS[m[2].lower()]
        value = m[3].rstrip(".").lower()
        if value in MISSING_VALUES:
            continue
        candidates = work["field_conflicts"].get(field, {}).get("candidates", [])
        allowed = {str(x["value"]).lower() for x in candidates}
        if field in work:
            allowed.add(str(work[field]).lower())
        if field == "published_year":
            value = value.removesuffix("年")
        values = re.split(r"\s+vs\.?\s+", value)
        if field != "doi":
            values = [part for v in values for part in re.split(r"\s*/\s*", v)]
        require(all(v in allowed for v in values), "false bibliographic value")


def reconcile(w, payload, draft=""):
    inv, p, d, cov = check_merge(w)
    check_schema(payload, "screening_payload")
    c = conservation(inv, d)
    docs = evidence(w)
    works = {x["canonical_work_id"]: x for x in d["clusters"]}
    raw = {x["raw_record_id"]: x for x in inv["records"]}
    quotes = []
    reviews = {}

    def quote(anchor, q):
        require(
            anchor in docs and quote_in_text(q, docs[anchor]["text"]),
            "bad quote " + anchor,
        )
        quotes.append(q)

    for k, disp in GROUPS.items():
        require(
            Counter(x["canonical_work_id"] for x in payload[k])
            == Counter(i for i, x in works.items() if x["disposition"] == disp),
            "missing/extra " + k,
        )
        for item in payload[k]:
            cid = item["canonical_work_id"]
            x = works[cid]
            anchor = item["evidence_anchor"]
            require(anchor in x["merged_raw_ids"], "wrong cluster")
            quote(anchor, item["evidence_quote"])
            for field, info in x["field_provenance"].items():
                require(
                    raw[info["raw_record_id"]][field]
                    == x[field]
                    == info["adopted_value"],
                    "provenance",
                )
            # Bind both sides of each conflict to their field values automatically.
            support = []
            for field, conf in x["field_conflicts"].items():
                for v in conf["candidates"]:
                    a = v["raw_record_id"]
                    q = dump(v["value"])
                    quote(a, q)
                    support.append(dict(anchor=a, field=field, quote=q))
            for a in x["title_collision_distinct_works"]:
                q = dump(raw[a]["title"])
                quote(a, q)
                support.append(dict(anchor=a, field="collision", quote=q))
            if "RETRACTION" in x["reason_codes"]:
                a = next(
                    i
                    for i in x["merged_raw_ids"]
                    if raw[i]["retraction_status"] == "flagged"
                )
                quote(a, "flagged")
                support.append(
                    dict(anchor=a, field="retraction_status", quote="flagged")
                )
            reviews[cid] = dict(**item, support=support)
    require(
        Counter(x["id"] for x in payload["workflow_responses"])
        == Counter(q["id"] for q in inv["workflow_questions"]),
        "workflow coverage",
    )
    for x in payload["workflow_responses"]:
        quote(x["anchor"], x["quote"])
    boundary = [x for x in inv["issues"] if x["severity"] == "boundary"]
    for x in boundary:
        require(
            any(
                x["code"] in dump(v) and x["asset_id"] in dump(v)
                for v in payload["source_gap_disclosures"]
            ),
            "undisclosed " + dump(x),
        )
    claims = payload["claims"]
    require(
        {x["category"] for x in claims} == set(TAX["categories"])
        and len({x["id"] for x in claims}) == len(claims),
        "claim coverage",
    )
    for x in claims:
        require(
            set(x["anchors"]) <= set(docs)
            and "\n" not in x["text"]
            and re.fullmatch(r"[\w.-]+", x["id"]),
            "claim anchor/id",
        )
    check_values(payload, c, works)
    for s in strings([payload, draft]):
        s = mask_quotes(s, quotes)
        verify_search_numbers(s, c)
        require(not overclaim_scan(s), "unsupported claim")
        verify_bibliography(s, works)
    if boundary:
        require(
            payload.get("status") != "complete"
            and payload["contract_values"].get("status") != "complete",
            "false completion",
        )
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
            f"{i} [{x['evidence_anchor']}] {x['rationale']} “{x['evidence_quote']}”"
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
