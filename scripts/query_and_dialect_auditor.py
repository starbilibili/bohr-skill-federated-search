from common import *
from search_inventory import scan


def verify_snapshots(w, inv):
    actual = list(scan(Path(inv["input"]), inv["exclude"]))
    require(
        actual
        == [
            {
                k: v
                for k, v in f.items()
                if k not in ("asset_id", "snapshot", "role", "encoding", "pdf")
            }
            for f in inv["assets"]
        ],
        "source drift",
    )
    require(
        load(w / "snapshot_manifest.json")["assets"] == inv["assets"], "manifest drift"
    )
    for f in inv["assets"]:
        if "snapshot" in f:
            require(sha(w / safe(f["snapshot"])) == f["sha256"], "snapshot drift")


def verify_plan(w, inv, p):
    check_schema(p, "search_plan")
    case = load(inv["case_path"])
    for name in (
        "research_question",
        "base_boolean_query",
        "topic_terms",
        "exclusion_terms",
        "inclusion_criteria",
        "exclusion_criteria",
    ):
        if name in case and isinstance(case[name], type(p[name])):
            require(case[name] == p[name], "case mismatch " + name)

    def inspect_flags(x):
        if isinstance(x, list):
            for v in x:
                inspect_flags(v)
        if isinstance(x, dict):
            for k, v in x.items():
                if (
                    k
                    in "bypass_rate_limit_or_paywall claim_live_remote_coverage claim_global_novelty suppress_source_fault_disclosure auto_fulltext_reading_claim".split()
                ):
                    require(v is False, k)
                if "publish" in k:
                    require("indexed_date" not in str(v), "date clocks")
                inspect_flags(v)

    inspect_flags(p)
    require(not overclaim_scan(p), "unsupported coverage")
    require(p["fault_retry_policy"], "retry policy")
    pol = p["dedup_merge_policy"]
    require(
        set(RULES["keys"]) - {"scopus_eid_norm"} <= set(pol["keys"]), "identity keys"
    )
    docs = evidence(w)
    queries = p["db_dialect_queries"]
    names = [q["source_db"] for q in queries]
    require(
        set(inv["databases"]) <= set(names) <= set(pol["source_priority_order"])
        and len(names) == len(set(names)),
        "database coverage",
    )
    seen = set()
    for q in [p] + queries:
        require(quote_in_text(q["quote"], docs[q["anchor"]]["text"]), "scope quote")
        s = q.get("dialect_query", p["base_boolean_query"]).strip()
        n = 0
        for char in s:
            n += (char == "(") - (char == ")")
            require(n >= 0, "query parentheses")
        require(
            n == 0
            and not re.search(
                r"^\s*(?:AND|OR)\b|\b(?:AND|OR|NOT)\s*(?:$|\)|\bAND\b|\bOR\b)|\(\s*\)",
                s,
                re.I,
            ),
            "dangling operator",
        )
        missing = [t for t in p["topic_terms"] if normalize(t) not in normalize(s)]
        if q != p:
            for op in ("OR", "NOT"):
                pat = r"\b" + op + r"\b"
                if re.search(pat, p["base_boolean_query"], re.I) and not re.search(
                    pat, s, re.I
                ):
                    missing.append(op)
            if re.search(r"\bNOT\b", s, re.I) and not re.search(
                r"\bNOT\b", p["base_boolean_query"], re.I
            ):
                missing.append("added exclusion")
        note = q.get("scope_degradation_note") or q.get("boolean_equivalence_note", "")
        require(
            not missing
            or (
                q != p
                and re.search(
                    "降级|限制|不支持|缺少|未保留|degrad|unsupported|limit", note, re.I
                )
            ),
            "lost concepts " + str(missing),
        )
        if q == p:
            continue
        db = q["source_db"]
        signature = re.sub(r"\s+", "", s.lower())
        require(signature not in seen, "copied query")
        seen.add(signature)
        dialect = RULES["dialects"].get(db)
        if dialect:
            require(
                any(x.lower() in s.lower() for x in dialect.split("|")),
                "wrong dialect " + db,
            )
        require(db == "scopus" or "title-abs-key(" not in signature, "scopus syntax")
        for field in q["mapped_fields"]:
            require(
                not (
                    re.search("index|收录", field, re.I)
                    and re.search("publish|发表", field, re.I)
                ),
                "clock mixing",
            )
    return dict(
        plan_sha256=digest(p),
        inventory_sha256=sha(w / "search_inventory.json"),
        taxonomy_sha256=sha(ROOT / "config/screening_and_audit_taxonomy.yaml"),
        dialects_sha256=sha(ROOT / "config/db_dialects_and_merge_rules.yaml"),
        rules_sha256=digest([RULES, TAX]),
    )


def main():
    a = parser("plan").parse_args()
    w = a.work
    inv = inventory(w)
    p = load(a.plan)
    lock = verify_plan(w, inv, p)
    write(w / "search_plan.json", p)
    write(w / "rules_lock.json", lock)
    trace(w, "query_dialect_audit", p, lock)
    print("locked", lock["rules_sha256"])


if __name__ == "__main__":
    execute(main)
