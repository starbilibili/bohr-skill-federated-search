from contract_compiler import *


def main():
    a = parser("case", "output").parse_args()
    w = a.work
    o = a.output
    inv = load(w / "search_inventory.json")
    separate(w, o, absolute(inv["input"]))
    require(inv["output"] == str(o) and inv["work"] == str(w), "batch mismatch")
    schema, notes = contract(load(a.case))
    gates = {}
    errors = []
    state = {}
    result = {}

    def gate(n, fn):
        try:
            fn()
            gates[n] = True
        except Exception as exc:
            gates[n] = False
            errors.append("Gate " + str(n) + " " + str(exc)[:180])

    def first():
        logged = lines(w / "tool_trace.jsonl")
        pos = max(i for i, t in enumerate(logged) if t["tool"] == "contract_compiler")
        state.update(logged=logged, pos=pos)
        require(
            sha(w / "candidate.json") == logged[pos]["hashes"]["candidate.json"],
            "candidate drift",
        )
        cand = load(w / "candidate.json")
        state["cand"] = cand
        result.update(cand["result"])
        check_io(a, inventory(w))
        require(fingerprints(w) == logged[pos]["hashes"], "stage drift")
        verify_snapshots(w, inv)
        out = load(o / FILES[0])
        last = next(
            (
                x
                for x in reversed(logged[pos + 1 :])
                if x["tool"] == "consistency_audit"
            ),
            {},
        )
        expected = (
            last.get("downgrade_sha256") or last.get("signed_sha256") or digest(result)
        )
        require(digest(out) == expected, "result drift")

    def second():
        _, p, d, cov = check_merge(w)
        state.update(p=p, d=d, cov=cov)

    def third():
        require(result.get("case_id") == inv["case_id"], "case_id")
        success = not any(x["severity"] == "boundary" for x in inv["issues"])
        state["success"] = success
        final = prune_closed(with_status(result, schema, success), schema, schema)
        require(final.get("case_id") == inv["case_id"], "projected case_id")
        violations = validate_against_contract(final, schema, notes)
        require(not violations, str(violations[:4]))
        state["final"] = final

    def fourth():
        cand = state["cand"]
        payload = load(w / "screening_payload.json")
        draft = readable(w / "draft.md").read_text()
        r = reconcile(w, payload, draft)
        state["r"] = r
        require(
            r == load(w / "reconciled_search.json")
            and snippet(r) == readable(w / "verified_search_snippet.md").read_text(),
            "reconcile drift",
        )
        require(
            cand
            == build(
                w,
                inv,
                state["p"],
                state["d"],
                state["cov"],
                payload,
                r,
                draft,
                cand["mapping"],
                cand["append"],
            ),
            "candidate rebuild",
        )

    def fifth():
        for name, value in export(
            inv, state["p"], state["d"], state["cov"], state["r"]
        ).items():
            require(readable(o / name).read_bytes() == value.encode(), name + " drift")
        run = subprocess.run(
            [sys.executable, "-B", "-I", str(o / REPRO)],
            capture_output=True,
            timeout=90,
        )
        require(
            not run.returncode
            and run.stdout.decode().strip() == digest([state["d"], state["cov"]]),
            "replay failure",
        )

    def sixth():
        report = readable(o / FILES[1]).read_text()
        require(report == state["cand"]["report"], "report drift")
        for claim in state["r"]["claims"]:
            require(chain(claim) in report.splitlines(), "claim chain")

    def seventh():
        logged = state["logged"]
        exported = load(o / FILES[4])
        require(
            len(exported) > state["pos"] and logged[: len(exported)] == exported,
            "trace drift",
        )
        require(
            all(
                x["tool"]
                in (
                    "source_inspect",
                    "tool_runner",
                    "consistency_audit",
                    "search_rollback_verify",
                )
                for x in logged[state["pos"] + 1 :]
            ),
            "recompile required",
        )
        stages = [
            "search_inventory",
            "query_dialect_audit",
            "federated_merge",
            "screening_reconcile",
            "contract_compiler",
        ]
        tools = [x["tool"] for x in logged]
        idx = -1
        for name in stages:
            idx = tools.index(name, idx + 1)
        rb = rollback(w, inv, state["d"], state["cov"])
        require(
            rb == load(w / "rollback_verification.json")
            and any(
                x["tool"] == "search_rollback_verify"
                and all(x.get(k) == v for k, v in rb.items())
                for x in logged
            ),
            "rollback evidence",
        )

    def eighth():
        text = readable(o / FILES[5]).read_text()
        require(
            text.strip() and len(text) <= 2500 and tokens(text) <= 400, "brief budget"
        )
        require(state["r"]["uncertainty"] and not overclaim_scan(text), "boundary")
        verify_search_numbers(text, state["r"]["conservation_summary"])
        if not state["success"]:
            require(
                not re.search(
                    r"\b(?:complete|completed|success)\b|全部完成", text, re.I
                )
                and load(o / FILES[0]).get("status")
                not in ("complete", "completed", "ok", "success"),
                "false completion",
            )

    for n, f in enumerate(
        (first, second, third, fourth, fifth, sixth, seventh, eighth), 1
    ):
        gate(n, f)
    if errors:
        final = downgrade(
            result or dict(case_id=inv["case_id"], uncertainty=[], change_records=[]),
            schema,
            errors,
        )
        signature = dict(downgrade_sha256=digest(final))
    else:
        final = state["final"]
        signature = dict(signed_sha256=digest(final))
    status = "complete" if not errors and state["success"] else "partial"
    write(o / FILES[0], final)
    if not errors or gates[8]:
        if "r" in state:
            write(o / FILES[5], brief(state["r"]["conservation_summary"], status))
    report = dict(
        gates={str(k): v for k, v in gates.items()},
        status=status,
        blocking_issues=errors,
        advisory_issues=notes,
    )
    write(w / "gate_report.json", report)
    trace(w, "consistency_audit", result, report, **signature)
    write(o / FILES[4], lines(w / "tool_trace.jsonl"))
    print(status, str(errors)[:420] if errors else "8/8")
    if errors:
        sys.exit(2)


if __name__ == "__main__":
    execute(main)
