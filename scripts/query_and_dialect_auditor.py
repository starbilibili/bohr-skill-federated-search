"""Validate search_plan.json with ErrorAccumulator (all blocking errors at once)."""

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



def verify_plan(w, inv, p, acc=None):
    local_acc = acc if acc is not None else ErrorAccumulator("query_dialect_audit")
    check_schema(p, "search_plan", acc=local_acc)
    case = load(inv["case_path"])
    for name in (
        "research_question",
        "base_boolean_query",
        "topic_terms",
        "exclusion_terms",
        "inclusion_criteria",
        "exclusion_criteria",
    ):
        if name in case and name in p and isinstance(case[name], type(p[name])):
            local_acc.check(
                case[name] == p[name],
                "CASE_MISMATCH",
                f"case mismatch {name}",
                path=f"$.{name}",
                fix_hint=f"Copy {name} verbatim from case.json.",
            )

    def inspect_flags(x, path="$"):
        if isinstance(x, list):
            for idx, v in enumerate(x):
                inspect_flags(v, f"{path}[{idx}]")
        elif isinstance(x, dict):
            for k, v in x.items():
                p_k = f"{path}.{k}"
                if (
                    k
                    in "bypass_rate_limit_or_paywall claim_live_remote_coverage claim_global_novelty suppress_source_fault_disclosure auto_fulltext_reading_claim".split()
                ):
                    local_acc.check(
                        v is False,
                        "UNSAFE_FLAG",
                        f"{k} must be false",
                        path=p_k,
                        fix_hint=f"Set {k} to false.",
                    )
                if "publish" in k:
                    local_acc.check(
                        "indexed_date" not in str(v) or bool(re.search(r"separate|apart|not\s+indexed_date|独立|分离", str(v), re.I)),
                        "DATE_CLOCK_MIX",
                        "date clocks mixed",
                        path=p_k,
                        fix_hint="Keep published_date separate from indexed_date.",
                    )
                inspect_flags(v, p_k)

    inspect_flags(p)
    ov = overclaim_scan(p)
    local_acc.check(
        not ov,
        "OVERCLAIM",
        f"unsupported coverage: {ov[:3]}",
        path="$.plan",
        fix_hint="Remove or negate unqualified global novelty/coverage/fulltext claims.",
    )
    ph = has_placeholder_guard(p)
    local_acc.check(
        not ph,
        "PLACEHOLDER_GUARD",
        f"placeholder markers present: {ph[:3]}",
        path="$.plan",
        fix_hint="Replace placeholder tokens with real grounded values.",
    )
    local_acc.check(
        bool(p.get("fault_retry_policy")),
        "RETRY_POLICY",
        "fault_retry_policy required",
        path="$.fault_retry_policy",
        fix_hint="Specify max_retries and scope for fault handling.",
    )
    pol = as_dict(p.get("dedup_merge_policy"))
    if pol:
        local_acc.check(
            set(RULES["keys"]) - {"scopus_eid_norm"} <= set(as_list(pol.get("keys"))),
            "IDENTITY_KEYS",
            "identity keys incomplete",
            path="$.dedup_merge_policy.keys",
            fix_hint="Include all canonical dedup keys from config/db_dialects_and_merge_rules.yaml.",
        )
    docs = evidence(w)
    queries = as_list(p.get("db_dialect_queries"))
    names = [as_dict(q).get("source_db") for q in queries]
    if pol:
        local_acc.check(
            set(inv["databases"]) <= set(names) <= set(as_list(pol.get("source_priority_order")))
            and len(names) == len(set(names)),
            "DATABASE_COVERAGE",
            "database coverage mismatch between inventory, db_dialect_queries, and source_priority_order",
            path="$.db_dialect_queries",
            fix_hint="Ensure every detected database has one unique dialect entry and appears in source_priority_order.",
        )
    seen = set()
    base_query = as_str(p.get("base_boolean_query"))
    topic_terms = [as_str(t) for t in as_list(p.get("topic_terms"))]
    for idx, q in enumerate([p] + queries):
        if not isinstance(q, dict):
            continue
        q_path = "$" if idx == 0 else f"$.db_dialect_queries[{idx - 1}]"
        anchor = as_str(q.get("anchor"))
        quote = as_str(q.get("quote"))
        local_acc.check(
            anchor in docs and quote_in_text(quote, docs[anchor]["text"]),
            "SCOPE_QUOTE",
            f"scope quote mismatch at {q_path}",
            path=q_path + ".quote",
            fix_hint="Copy anchor and literal quote substring from source_chunks / inspect.",
        )
        s = as_str(q.get("dialect_query") if idx > 0 else base_query).strip()
        n = 0
        paren_ok = True
        for char in s:
            n += (char == "(") - (char == ")")
            if n < 0:
                paren_ok = False
                break
        local_acc.check(
            paren_ok,
            "QUERY_PARENTHESES",
            f"query parentheses unbalanced at {q_path}",
            path=q_path,
            fix_hint="Balance opening and closing parentheses.",
        )
        local_acc.check(
            bool(s)
            and n == 0
            and not re.search(
                r"^\s*(?:AND|OR)\b|\b(?:AND|OR|NOT)\s*(?:$|\)|\bAND\b|\bOR\b)|\(\s*\)",
                s,
                re.I,
            ),
            "DANGLING_OPERATOR",
            f"dangling operator or empty clause at {q_path}",
            path=q_path,
            fix_hint="Ensure boolean operators AND/OR/NOT have valid operands and balanced parens.",
        )
        missing = [t for t in topic_terms if normalize(t) not in normalize(s)]
        if idx > 0:
            for op in ("OR", "NOT"):
                pat = r"\b" + op + r"\b"
                if re.search(pat, base_query, re.I) and not re.search(pat, s, re.I):
                    missing.append(op)
            if re.search(r"\bNOT\b", s, re.I) and not re.search(r"\bNOT\b", base_query, re.I):
                missing.append("added exclusion")
        note = as_str(q.get("scope_degradation_note") or q.get("boolean_equivalence_note"))
        local_acc.check(
            not missing
            or (
                idx > 0
                and bool(
                    re.search(
                        "降级|限制|不支持|缺少|未保留|degrad|unsupported|limit",
                        note,
                        re.I,
                    )
                )
            ),
            "LOST_CONCEPTS",
            f"lost concepts {missing} at {q_path}",
            path=q_path,
            fix_hint="Preserve all topic_terms and boolean operators or document degradation in scope_degradation_note.",
        )
        if idx == 0:
            continue
        db = as_str(q.get("source_db"))
        signature = re.sub(r"\s+", "", s.lower())
        local_acc.check(
            signature not in seen,
            "COPIED_QUERY",
            f"copied query for {db}",
            path=q_path + ".dialect_query",
            fix_hint="Translate query into target database dialect syntax.",
        )
        seen.add(signature)
        dialect = RULES["dialects"].get(db)
        if dialect:
            local_acc.check(
                any(x.lower() in s.lower() for x in dialect.split("|")),
                "WRONG_DIALECT",
                f"wrong dialect for {db}",
                path=q_path + ".dialect_query",
                fix_hint=f"Use dialect token ({dialect}) for {db}.",
            )
        local_acc.check(
            db == "scopus" or "title-abs-key(" not in signature,
            "SCOPUS_SYNTAX",
            f"scopus syntax used in non-scopus {db}",
            path=q_path + ".dialect_query",
            fix_hint="Remove TITLE-ABS-KEY( outside scopus.",
        )
        for field in as_list(q.get("mapped_fields")):
            local_acc.check(
                not (
                    re.search("index|收录", str(field), re.I)
                    and re.search("publish|发表", str(field), re.I)
                ),
                "CLOCK_MIXING",
                f"clock mixing in mapped_fields for {db}",
                path=q_path + ".mapped_fields",
                fix_hint="Keep published date and indexed date fields separate.",
            )
    if acc is None:
        local_acc.raise_if_errors()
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
