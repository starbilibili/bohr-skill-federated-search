from query_and_dialect_auditor import *
import inspect


# BEGIN PORTABLE
def norm(s):
    s = unicodedata.normalize("NFKD", normalize(s))
    return re.sub(
        r"[\W_]+", " ", "".join(c for c in s if not unicodedata.combining(c))
    ).strip()


def doi(v):
    m = re.search(RULES["doi"], re.sub(r"\s+", "", scalar(v)).lower())
    if not m:
        return ""
    value = m[0].rstrip(".,;:]}。")
    while value.endswith(")") and value.count(")") > value.count("("):
        value = value[:-1]
    return value


def preprint_doi_id(value):
    match = re.fullmatch(r"10\.48550/arxiv\." + RULES["arxiv"], value)
    return match[1] if match else ""


def relation_ids(link):
    ref = as_dict(link)
    value = scalar(ref.get("DOI") or ref.get("doi") or ref.get("id") or link).lower()
    linked_doi = doi(value)
    if linked_doi:
        return linked_doi, preprint_doi_id(linked_doi)
    match = re.fullmatch(
        r"(?:arxiv:\s*|https?://(?:www\.|export\.)?arxiv\.org/(?:abs|pdf|html)/)?"
        + RULES["arxiv"] + r"(?:\.pdf)?", value
    )
    return "", match[1] if match else ""


def embedded_arxiv(r):
    # Restrict fallback matching to arXiv identifiers, not arbitrary DOI suffixes.
    links = [r["doi"]]
    for key, value in r["raw"].items():
        if key.lower() in ("url", "ur"):
            links.extend(many(value))
    for link in links:
        match = re.search(
            r"(?:10\.48550/arxiv\.|(?:^|//)(?:www\.|export\.)?arxiv\.org/(?:abs|pdf|html)/)"
            + RULES["arxiv"]
            + r"(?![a-z0-9])",
            scalar(link).lower(),
        )
        if match:
            return match


def normalize_work_keys(r):
    raw = r["raw"]
    authors = []
    author_tokens = set()
    for a in r["authors"]:
        for tok in norm(a).split():
            if len(tok) >= 2:
                author_tokens.add(tok)
        if "," in a:
            parts = norm(a.split(",")[0]).split()
            if parts:
                authors.append(parts[-1])
        else:
            parts = norm(a).split()
            if parts:
                authors.append(
                    parts[0] if len(parts) > 1 and len(parts[-1]) <= 2 else parts[-1]
                )
    ax = re.search(RULES["arxiv"], r["arxiv_id"].lower()) or embedded_arxiv(r)
    ver = re.search(r"\d+", r["version"])
    keys = dict(
        doi_norm=doi(r["doi"]),
        title_norm=norm(r["title"]),
        arxiv_base_id=ax[1] if ax else "",
        arxiv_version=int((ax and ax[2]) or (ver and ver[0]) or 0),
        pmid_norm=re.sub(
            r"^pmid\s*:?\s*", "", r["pmid"].strip("/").split("/")[-1].lower()
        ),
        pmcid_norm=re.sub(
            r"^PMCID\s*:?\s*", "", r["pmcid"].strip("/").split("/")[-1].upper()
        ),
        first_author_surname=next(iter(authors), ""),
        surnames=sorted(set(authors)),
        author_tokens=sorted(author_tokens),
        published_year_int=r["published_year"] or None,
        openalex_id_norm=r["openalex_id"].rstrip("/").split("/")[-1].upper(),
        scopus_eid_norm=r["scopus_eid"].lower(),
    )
    ids = set()
    for k in RULES["keys"][:-1]:
        if keys[k]:
            ids.add(k + ":" + keys[k])
    rel = as_dict(raw.get("relation"))
    for k, vals in {**rel, "update-to": raw.get("update-to")}.items():
        if not re.search("preprint|retract", k, re.I):
            continue
        for x in many(vals):
            linked_doi, base_id = relation_ids(x)
            if linked_doi:
                ids.add("doi_norm:" + linked_doi)
            if base_id:
                ids.add("arxiv_base_id:" + base_id)
    keys["strong"] = sorted(ids)
    return keys


RETRACTION_FIELDS = {
    "isretracted",
    "is_retracted",
    "retracted",
    "retraction_alerted",
    "iswithdrawn",
    "is_withdrawn",
    "withdrawn",
}
UPDATE_FIELDS = ("pubtypelist", "pubtype", "update_type", "type", "version_state")
RETRACTION_TITLE = r"(?:retraction|retracted|withdrawn)\s*:"
CORRECTION_TITLE = r"(?:erratum|corrigendum|correction)\b"


def version_facts(r):
    fields = RETRACTION_FIELDS.union(
        UPDATE_FIELDS,
        (
            "relation",
            "update-to",
            "eprint",
            "arxiv_id",
            "arxiv",
            "arxiv_base_id",
            "arxiv_version",
            "version",
            "m1",
            "doi",
            "do",
            "doi_norm",
            "ty",
            "journal",
        ),
    )
    facts = {k: v for k, v in r["raw"].items() if k.lower() in fields}
    if embedded_arxiv(r):
        facts.update({k: v for k, v in r["raw"].items() if k.lower() in ("url", "ur")})
    if re.match(RETRACTION_TITLE, r["title"], re.I) or re.match(
        CORRECTION_TITLE, r["title"], re.I
    ):
        facts["title"] = r["title"]
    return facts


def dedup_and_arbitrate(records, keys):
    valid = [i for i, r in enumerate(records) if not r.get("corrupt")]
    parent = {i: i for i in valid}
    members = {i: [i] for i in valid}
    matches = defaultdict(list)
    collision = defaultdict(set)

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def conflict(a, b):
        return bool(a["doi_norm"] and b["doi_norm"] and a["doi_norm"] != b["doi_norm"])

    # Copies of a published DOI may omit the relation present in another feed.
    # Only explicit arXiv fields/URLs and has-preprint relations attest a pair.
    versions = set()
    for i in valid:
        key = keys[i]
        published = key["doi_norm"]
        if not published or published.startswith("10.48550/arxiv."):
            continue
        if key["arxiv_base_id"]:
            versions.add((published, key["arxiv_base_id"]))
        rel = as_dict(records[i]["raw"].get("relation"))
        for link in many(rel.get("has-preprint")):
            _, base = relation_ids(link)
            if base:
                versions.add((published, base))

    def version_pair(a, b):
        base = preprint_doi_id(a["doi_norm"])
        return (
            base and base == a["arxiv_base_id"]
            and (b["doi_norm"], base) in versions
        )

    exact = []
    fuzzy = []
    by_key = defaultdict(list)
    for i in valid:
        a = keys[i]
        for k in a["strong"]:
            for j in by_key[k]:
                exact.append((j, i, k))
            by_key[k].append(i)
    for pos, i in enumerate(valid):
        a = keys[i]
        if not a["title_norm"]:
            continue
        words = set(a["title_norm"].split())
        for j in valid[pos + 1 :]:
            b = keys[j]
            same = a["title_norm"] == b["title_norm"]
            authors = set(a["surnames"]) & set(b["surnames"])
            if not authors and same:
                authors = set(a.get("author_tokens", [])) & set(b.get("author_tokens", []))
            missing_auth = not a["surnames"] or not b["surnames"]
            y, z = a["published_year_int"], b["published_year_int"]
            far = y and z and abs(y - z) > RULES["year_gap"]
            if same and (version_pair(a, b) or version_pair(b, a)):
                continue  # The shared identifier is already in the exact links.
            other = set(b["title_norm"].split())
            title_sim = same or (len(words & other) / len(words | other) >= RULES["jaccard"])
            if (same and (conflict(a, b) or (not authors and far))) or (not same and title_sim and authors and conflict(a, b)):
                collision[i].add(j)
                collision[j].add(i)
            elif title_sim and not far and not conflict(a, b) and (authors or (same and missing_auth and (y == z or not (y and z)))):
                tier_key = (
                    "missing_author_fuzzy_merge"
                    if not authors
                    else ("title+surname+year" if y and z else "missing_year_fuzzy_merge")
                )
                fuzzy.append((i, j, tier_key))
    for tier, links in (("L1_EXACT_ID", exact), ("L2_BIBLIO_FUZZY", fuzzy)):
        for i, j, key in links:
            u, v = sorted((root(i), root(j)))
            if u == v:
                continue
            if any(
                b in collision[a]
                or (tier.startswith("L2") and conflict(keys[a], keys[b]))
                for a in members[u]
                for b in members[v]
            ):
                collision[i].add(j)
                collision[j].add(i)
                continue
            parent[v] = u
            members[u] += members.pop(v)
            matches[u] += matches.pop(v, []) + [(tier, key)]
    for u, idx in sorted(members.items()):
        yield sorted(idx), matches[u], sorted(set().union(*(collision[i] for i in idx)))


def merge_with_provenance(rs, priority):
    values = {}
    proof = {}
    conflicts = {}
    for k in RULES["fields"]:
        options = []
        for r in sorted(rs, key=lambda r: priority.index(r["source_db"])):
            if r[k] in (None, "", []):
                continue
            options.append(
                dict(
                    value=r[k],
                    **{
                        a: r[a]
                        for a in ("source_db", "source_asset_id", "raw_record_id")
                    },
                )
            )
        if not options:
            continue
        selected = options[0].copy()
        values[k] = selected.pop("value")
        proof[k] = dict(
            **selected,
            adopted_value=values[k],
            selection_rule="first nonempty by source_priority_order",
        )

        def key(v):
            if k == "doi":
                return doi(v) or normalize(v)
            if k in ("pmid", "pmcid", "openalex_id"):
                return str(v).strip("/").split("/")[-1].lower()
            return normalize(dump(v))

        rejected = [o for o in options if key(o["value"]) != key(values[k])]
        if rejected:
            conflicts[k] = dict(
                adopted_value=values[k], candidates=options, rejected=rejected
            )
    return dict(
        **values,
        field_provenance=proof,
        field_conflicts=conflicts,
        missing_metadata_fields=[k for k in RULES["missing"] if k not in values],
    )


def boolean_match(query, body):
    # Evaluate a local phrase/AND/OR/NOT grammar without executing input.
    seq = re.split(r'("[^"]+"|\(|\)|\b(?:AND|OR|NOT)\b)', query, flags=re.I)
    ops = []
    stack = []
    priority = {"(": 0, "OR": 1, "AND": 2, "NOT": 3}

    def apply():
        op = ops.pop()
        b = stack.pop()
        if op == "NOT":
            stack.append(not b)
        else:
            a = stack.pop()
            stack.append(a and b if op == "AND" else a or b)

    previous = False
    for part in seq:
        v = part.strip().upper()
        if not v:
            continue
        if previous and v not in ("AND", "OR", ")"):
            while ops and priority[ops[-1]] >= 2:
                apply()
            ops.append("AND")
        if v == "(":
            ops.append(v)
        elif v == ")":
            while ops[-1] != "(":
                apply()
            ops.pop()
        elif v in priority:
            while ops and priority[ops[-1]] >= priority[v] and v != "NOT":
                apply()
            ops.append(v)
        else:
            stack.append(" " + norm(v) + " " in body)
        previous = v == ")" or v not in priority
    while ops:
        apply()
    return len(stack) == 1 and stack[0]


def compute(inv, p):
    inv = _strip_private(inv)
    records = inv["records"]
    keys = list(map(normalize_work_keys, records))
    clusters = []
    policy = p["dedup_merge_policy"]
    edge_dois = [
        {doi(v) for v in re.findall(RULES["doi"], dump(edge).lower())}
        for edge in inv["reference_graph_edges"]
    ]
    for number, (idx, matches, others) in enumerate(
        dedup_and_arbitrate(records, keys), 1
    ):
        rs = [records[j] for j in idx]
        x = merge_with_provenance(rs, policy["source_priority_order"])
        ids = [r["raw_record_id"] for r in rs]
        dois = {keys[j]["doi_norm"] for j in idx} - {""}
        dbs = sorted({r["source_db"] for r in rs})
        linked = [
            e
            for e, links in zip(inv["reference_graph_edges"], edge_dois)
            if e.get("source") in ids or e.get("target") in ids or dois & links
        ]
        body = (
            " "
            + norm(
                " ".join(
                    str(r[k])
                    for r in rs
                    for k in ("title", "abstract", "keywords", "doc_type")
                )
            )
            + " "
        )
        hits = [t for t in p["topic_terms"] if " " + norm(t) + " " in body]
        exclusions = [t for t in p["exclusion_terms"] if " " + norm(t) + " " in body]
        ok = boolean_match(p["base_boolean_query"], body)
        reasons = []
        if others:
            reasons.append("TITLE_COLLISION_DISTINCT_OR_AMBIGUOUS")
        if (
            set(x["field_conflicts"])
            & set(
                "doi pmid pmcid published_year openalex_id scopus_eid retraction_status".split()
            )
            or len({keys[i]["arxiv_base_id"] for i in idx if keys[i]["arxiv_base_id"]})
            > 1
        ):
            reasons.append("FIELD_CONFLICT_DETECTED")
        if any(r["retraction_status"] == "flagged" for r in rs):
            reasons.append("RETRACTION")
        arb = bool(reasons)
        if exclusions:
            reasons.append("EXCLUSION_TERM")
        if not ok:
            reasons.append("OFF_TOPIC")
        if not reasons:
            reasons.append("TOPIC_MATCH")
        disp = (
            "ARBITRATION_REQUIRED"
            if arb
            else "EXCLUDED" if exclusions or not ok else "INCLUDED"
        )
        weight = RULES["weights"]
        score = (
            weight["topic"] * len(hits) / len(p["topic_terms"])
            + weight["sources"] * min(1, (len(dbs) - 1) / 2)
            + weight["graph"] * bool(linked)
        )
        x.update(
            canonical_work_id=f"CW{number:03}",
            merged_raw_ids=ids,
            source_dbs=dbs,
            source_db_count=len(dbs),
            match_tier=max((t for t, k in matches), default="SINGLETON"),
            matched_keys=[k for t, k in matches],
            title_collision_distinct_works=[
                records[i]["raw_record_id"] for i in others
            ],
            arbitration_needed=arb,
            reason_codes=reasons,
            topic_hits=hits,
            exclusion_hits=exclusions,
            boolean_match=ok,
            relevance_score=round(score, 3),
            disposition=disp,
            reference_links=linked,
            version_facts={r["raw_record_id"]: version_facts(r) for r in rs},
        )
        clusters.append(x)
    order = ["INCLUDED", "ARBITRATION_REQUIRED", "EXCLUDED"]
    clusters.sort(
        key=lambda x: (
            order.index(x["disposition"]),
            -x["relevance_score"],
            -x["source_db_count"],
            -x.get("published_year", 0),
            x["canonical_work_id"],
        )
    )
    for n, x in enumerate(clusters, 1):
        x["rank_order"] = n
    corrupt = [r["raw_record_id"] for r in records if r.get("corrupt")]
    single = sum(x["source_db_count"] == 1 for x in clusters)
    c = dict(
        total_raw_candidates=len(records),
        total_canonical_works=len(clusters),
        within_batch_dedup_merged_count=len(records) - len(corrupt) - len(clusters),
        corrupt_or_unparseable_count=len(corrupt),
        single_source_only_count=single,
        multi_source_corroborated_count=len(clusters) - single,
        conflict_count=sum(bool(x["field_conflicts"]) for x in clusters),
        database_count=len(inv["databases"]),
    )
    for name in order:
        c[name.split("_")[0].lower() + "_count"] = sum(
            x["disposition"] == name for x in clusters
        )
    stats = {}
    matrix = {}
    gaps = []
    for db in inv["databases"]:
        raw = [r for r in records if r["source_db"] == db]
        works = [x for x in clusters if db in x["source_dbs"]]
        rates = {
            k: sum(r[k] not in ("", None, []) for r in raw) / max(1, len(raw))
            for k in RULES["fields"]
        }
        gaps.extend(
            dict(source_db=db, field=k, missing_rate=1 - rate)
            for k, rate in rates.items()
            if rate <= 0.5
        )
        stats[db] = dict(
            raw_count=len(raw),
            canonical_count=len(works),
            included_count=sum(x["disposition"] == "INCLUDED" for x in works),
            single_source_exclusives=[
                x["canonical_work_id"] for x in works if x["source_db_count"] == 1
            ],
            field_completeness=rates,
            faults=[v for v in inv["issues"] if v["source_db"] == db],
        )
        matrix[db] = {
            b: sum(b in x["source_dbs"] for x in works) for b in inv["databases"]
        }
    cov = dict(
        per_source_stats=stats,
        pairwise_overlap_matrix=matrix,
        systematic_missing_fields=gaps,
        coverage_blindspots=inv["issues"],
        import_states=inv["import_states"],
        requests=p["db_dialect_queries"],
        records=records,
        provenance={
            x["canonical_work_id"]: {
                k: x[k]
                for k in (
                    "field_provenance",
                    "field_conflicts",
                    "missing_metadata_fields",
                    "merged_raw_ids",
                )
            }
            for x in clusters
        },
    )
    return (
        dict(
            clusters=clusters,
            raw_keys=keys,
            corrupt_or_unparseable=corrupt,
            conservation_summary=c,
        ),
        cov,
    )


# END PORTABLE


_strip_private = strip_private_raw_fields
MERGED = "merged_search_results.json"
COVER = "coverage_and_provenance.json"
REPRO = "repro_federated_search.py"


def portable(inv, p, d, cov):
    source = (
        Path(__file__)
        .read_text()
        .split("# BEGIN PORTABLE\n")[1]
        .split("# END PORTABLE")[0]
    )
    helpers = "\n".join(
        inspect.getsource(f)
        for f in (
            strip_private_raw_fields,
            normalize,
            scalar,
            many,
            as_dict,
            as_list,
            as_str,
            dump,
            digest,
        )
    )
    return (
        "import hashlib,json,re,unicodedata\nfrom collections import defaultdict\n"
        + helpers
        + "\nPRIVATE_RAW_KEYS="
        + repr(PRIVATE_RAW_KEYS)
        + "\n_strip_private=strip_private_raw_fields\nRULES="
        + repr(RULES)
        + "\n"
        + source
        + "\nargs=json.loads("
        + repr(dump([sanitize_compute_inputs(inv), p]))
        + ")\nactual=digest(compute(*args))\nif actual!="
        + repr(digest([d, cov]))
        + ":raise SystemExit(2)\nprint(actual)\n"
    )


def recalc(w):
    inv = inventory(w)
    p = load(w / "search_plan.json")
    verify_snapshots(w, inv)
    require(verify_plan(w, inv, p) == load(w / "rules_lock.json"), "lock drift")
    d, cov = compute(sanitize_compute_inputs(inv), p)
    return inv, p, d, cov


def check_merge(w):
    inv, p, d, cov = recalc(w)
    require(
        d == load(w / MERGED)
        and cov == load(w / COVER)
        and portable(inv, p, d, cov) == readable(w / REPRO).read_text(),
        "merge drift",
    )
    return inv, p, d, cov


def rollback(w, inv, d, cov):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        hashes = []
        for f in inv["assets"]:
            if "snapshot" not in f:
                continue
            target = root / safe(f["relpath"])
            with atomic(target) as t:
                shutil.copyfile(w / f["snapshot"], t)
            require(sha(target) == f["sha256"], "restore drift")
            hashes.append(sha(target))
        return dict(
            verified=True,
            hash_match_rate=1.0,
            restored=len(hashes),
            snapshot_digest=digest(hashes),
            result_digest=digest([d, cov]),
        )


def main():
    parser_ = parser()
    parser_.add_argument("--rollback-verify", action="store_true")
    a = parser_.parse_args()
    w = a.work
    if a.rollback_verify:
        inv, p, d, cov = check_merge(w)
        result = rollback(w, inv, d, cov)
        write(w / "rollback_verification.json", result)
        trace(w, "search_rollback_verify", d, result, **result)
        print(dump(result))
        return
    inv, p, d, cov = recalc(w)
    write(w / MERGED, d)
    write(w / COVER, cov)
    write(w / REPRO, portable(inv, p, d, cov))
    trace(w, "federated_merge", p, [d, cov])
    print(dump(d["conservation_summary"]))


if __name__ == "__main__":
    execute(main)
