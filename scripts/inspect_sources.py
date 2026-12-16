from common import *


def main():
    ap = parser()
    for key in (
        "list",
        "workflows",
        "conflicts",
        "clusters",
        "ref-graph",
        "faults",
        "include-references",
    ):
        ap.add_argument("--" + key, action="store_true")
    for key in ("source", "record", "search", "regex"):
        ap.add_argument("--" + key)
    for k, n in [("limit", 20), ("max-chars", 6000), ("offset", 0)]:
        ap.add_argument("--" + k, type=int, default=n)
    a = ap.parse_args()
    w = a.work
    v = inventory(w)
    docs = lines(w / "source_chunks.jsonl")
    if a.workflows:
        rows = v["workflow_questions"]
    elif a.ref_graph:
        rows = v["reference_graph_edges"]
    elif a.faults:
        rows = v["issues"] + v["import_states"]
    elif a.clusters or a.conflicts:
        rows = load(w / "merged_search_results.json")["clusters"]
        if a.conflicts:
            rows = [x for x in rows if x["field_conflicts"] or x["arbitration_needed"]]
    elif a.list:
        rows = v["assets"]
    else:
        rows = docs
    pat = re.compile(a.regex or re.escape(a.search or ""), re.I)
    found = []
    excluded = 0
    for x in rows:
        if a.source and a.source not in [
            x.get("asset_id"),
            x.get("source_asset_id"),
        ] + as_list(x.get("source_dbs")):
            continue
        if x.get("in_references") and not a.include_references:
            excluded += 1
            continue
        if a.record and a.record not in [
            x.get("anchor", "").split(":")[-1],
            x.get("raw_record_id"),
            x.get("canonical_work_id"),
        ] + as_list(x.get("merged_raw_ids")):
            continue
        if pat.search(dump(x)):
            found.append(strip_private_raw_fields(x))
    offset = max(a.offset, 0)
    limit = min(50, max(1, a.limit))
    cap = min(6000, max(1, a.max_chars))
    scope = dict(
        searched_assets=sum(
            not a.source or a.source == x["asset_id"] for x in v["assets"]
        ),
        skipped_unreadable=sum("unreadable" in x["code"] for x in v["issues"]),
        excluded_references_chunks=excluded,
    )
    info = dict(retrieval_scope=scope, matches=len(found), offset=offset, rows=[])
    if not found:
        info.update(
            retrieval_diagnostics="zero matches",
            suggested_relaxations=["shorter term", "--list", "--faults"],
        )
    for x in found[offset : offset + limit]:
        y = dump(x)
        if len(y) > cap - 420:
            body = x.get("text") or y
            hit = pat.search(body)
            start = max(0, (hit.start() if hit else 0) - 120)
            x = dict(
                anchor=x.get("anchor"),
                excerpt=body[start : start + max(1, (cap - 420) // 2)],
                truncated=True,
            )
        info["rows"].append(x)
        if len(dump(info)) > cap - 55:
            info["rows"].pop()
            break
    j = offset + len(info["rows"])
    if j < len(found):
        info["next"] = "--offset " + str(j)
    trace(w, "source_inspect", sys.argv, info)
    print(dump(info)[: cap - 1])


if __name__ == "__main__":
    execute(main)
