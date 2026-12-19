"""Eight-gate auditor with PASS sync for final_reply_brief.md, partial_diagnostics.json, and state.json."""

from contract_compiler import *


def _required_fields(schema):
    return sorted(
        {
            k
            for group in schema_choices(schema, schema)
            for s in group
            for k in as_list(s.get("required"))
        }
    )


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
        logged = read_trace(w)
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
        last = next(
            (
                x
                for x in reversed(logged[pos + 1 :])
                if x["tool"] == "consistency_audit"
            ),
            {},
        )
        state["last_audit"] = last
        cand_full = cand.get("result_full")
        expected_full = last.get("expected_full_sha256") or (
            digest(cand_full) if cand_full is not None else None
        )
        if expected_full:
            state["expected_full_sha256"] = expected_full
        out = load(o / FILES[0])
        require(json_bytes(out) <= RESULT_HARD_BYTES, "result exceeds 72000 bytes")
        expected = (
            last.get("downgrade_sha256") or last.get("signed_sha256") or digest(result)
        )
        require(digest(out) == expected, "result drift")
        full_path = o / FULL_RESULT_REL
        if cand_full is not None:
            require(
                full_path.exists() and not full_path.is_symlink() and full_path.is_file(),
                "missing result_full",
            )
            full_disk = load(full_path)
            require(digest(full_disk) == expected_full, "result_full drift")
        else:
            require(not full_path.exists(), "unexpected result_full")

    def second():
        _, p, d, cov = check_merge(w)
        state.update(p=p, d=d, cov=cov)

    def third():
        require(result.get("case_id") == inv["case_id"], "case_id")
        success = not any(x["severity"] == "boundary" for x in inv["issues"])
        state["success"] = success
        final = prune_closed(with_status(result, schema, success), schema, schema)
        require(final.get("case_id") == inv["case_id"], "projected case_id")
        require(json_bytes(final) <= RESULT_HARD_BYTES, "projected result exceeds 72000 bytes")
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
        out_files = [p for p in o.rglob("*") if p.is_file()]
        require(len(out_files) <= MAX_OUTPUT_FILES, "output file count exceeds 200")
        require(
            all(p.stat().st_size <= MAX_SINGLE_FILE_BYTES for p in out_files),
            "output file exceeds 20MB",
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
            text.strip()
            and len(text) <= 2500
            and tokens(text) <= 400
            and estimate_tokens(text) <= 400,
            "brief budget",
        )
        require(not has_placeholder_guard(text), "brief placeholder")
        require(state["r"]["uncertainty"] and not overclaim_scan(text), "boundary")
        per_src = state["cov"].get("per_source_stats") if "cov" in state else None
        verify_search_numbers(text, state["r"]["conservation_summary"], per_source=per_src)
        verify_bibliography(text, {x["canonical_work_id"]: x for x in state["d"]["clusters"]})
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
        final = enforce_downgrade_budget(
            downgrade(
                result or dict(case_id=inv["case_id"], uncertainty=[], change_records=[]),
                schema,
                errors,
            ),
            schema,
            errors,
        )
        signature = dict(downgrade_sha256=digest(final))
        kept_full_sha = state.get("expected_full_sha256") or as_dict(state.get("last_audit")).get("expected_full_sha256")
        if kept_full_sha:
            signature["expected_full_sha256"] = kept_full_sha
    else:
        final = state["final"]
        signature = dict(signed_sha256=digest(final))
        cand_full = as_dict(state.get("cand")).get("result_full")
        if cand_full is not None:
            full_final = prune_closed(
                with_status(cand_full, schema, state["success"]), schema, schema
            )
            write(o / FULL_RESULT_REL, full_final)
            signature["expected_full_sha256"] = digest(full_final)
    require(json_bytes(final) <= RESULT_HARD_BYTES, "final result exceeds 72000 bytes")
    status = "complete" if not errors and state["success"] else "partial"
    write(o / FILES[0], final)

    if not errors and "r" in state:
        refreshed_brief = render_brief(
            inv, state["p"], state["d"], state["cov"], state["r"], status
        )
        require(
            refreshed_brief.strip()
            and len(refreshed_brief) <= 2500
            and tokens(refreshed_brief) <= 400
            and estimate_tokens(refreshed_brief) <= 400
            and not overclaim_scan(refreshed_brief),
            "refreshed brief invalid",
        )
        write(o / FILES[5], refreshed_brief)
    elif gates.get(8) and "r" in state:
        write(o / FILES[5], render_brief(inv, state["p"], state["d"], state["cov"], state["r"], status, errors))

    report_obj = dict(
        gates={str(k): v for k, v in gates.items()},
        status=status,
        blocking_issues=errors,
        advisory_issues=notes,
    )
    write(w / "gate_report.json", report_obj)
    req_fields = _required_fields(schema)
    uncomputed = [k for k in req_fields if k not in final]
    write(
        w / "partial_diagnostics.json",
        dict(
            status=status,
            stage="audited",
            gates=report_obj["gates"],
            blocking_issues=errors,
            uncomputed_required_fields=uncomputed,
            next_cmd=""
            if not errors
            else "python3 -B " + chr(34) + "$S/scripts/skill_runner.py" + chr(34) + " audit --work " + chr(34) + "$W" + chr(34),
            timestamp=now_utc_iso(),
        ),
    )

    mgr = StateManager(w)
    if mgr.exists():
        if errors:
            acc_aud = ErrorAccumulator("audit")
            for msg in errors[:25]:
                acc_aud.add("AUDIT_GATE_FAILED", msg, fix_hint="Inspect gate_report.json and rerun from failing upstream step.")
            mgr.record_step_fail(
                "audit",
                acc_aud,
                next_cmd="python3 -B " + chr(34) + "$S/scripts/skill_runner.py" + chr(34) + " audit --work " + chr(34) + "$W" + chr(34),
            )
        else:
            mgr.record_step_ok(
                "audit",
                artifacts={"gate_report": "gate_report.json", "result": FILES[0], "brief": FILES[5]},
                next_cmd="",
                status=status,
                advisory_issues=[str(n) for n in notes[:15]],
                case_id=inv.get("case_id"),
            )

    trace(w, "consistency_audit", result, report_obj, **signature)
    write(o / FILES[4], read_trace(w))
    print(status, str(errors)[:420] if errors else "8/8")
    if errors:
        sys.exit(2)


if __name__ == "__main__":
    execute(main)

