---
name: multi-database-federated-search
description: "多库联合检索、联邦检索、文献去重、证据溯源、引文审计。Reconcile local exports (Crossref, EuropePMC, PubMed, OpenAlex, Scopus, arXiv, RIS/Bib/CSL/CSV/HTML/PDF) with provenance, dual clocks, collision arbitration, replay. Negative: no live scraping, paywall bypass, or unread full text."
---

# 多库联合检索与证据溯源

Local exports and saved API batches only.
Read `$I` read-only;
no web calls, limit bypass, or unread full-text claims.

## Core Rules

1. Init POSIX vars per shell block:
   `S="${S:-${SKILL_DIR:-/skills/weekly-skill}}" I="${I:-/input}" W="${W:-/app/work}" O="${O:-/app/output}"`
2. One `python3 -B "$S/scripts/skill_runner.py" ...` call per block;
   no bare `cat`, `&&`, `;`, inline `python3 -c`, or heredocs.
3. CLI output `<= 3200` chars;
   brief `<= 400` tokens (`<= 2500` chars).
   No `.jsonl`, `.ris`, `.tsv`, or `.xml` in `$O`.
4. Two-Tier 72KB fidelity:

   - Tier 0 (`<= 72,000 B`): lossless `$O/result.json`.
   - Tier 1 (`> 72,000 B`): archive `_index/result_full.json` first,
     stratified salient compaction, zero dropped lists, verbatim quotes.

## Step 1: Zero-Friction Main Path (`run-auto`)

1. Bootstrap inventory, fallback `result.json`, `state.json`, skeletons:

```sh
S="${S:-${SKILL_DIR:-/skills/weekly-skill}}" I="${I:-/input}" W="${W:-/app/work}" O="${O:-/app/output}"
python3 -B "$S/scripts/skill_runner.py" inventory --work "$W" --input "$I" --output "$O" --bootstrap --stdlib-only
```

2. Run automated pipeline (`plan -> execute -> reconcile -> compile -> audit`):

```sh
S="${S:-${SKILL_DIR:-/skills/weekly-skill}}" I="${I:-/input}" W="${W:-/app/work}" O="${O:-/app/output}"
python3 -B "$S/scripts/skill_runner.py" run-auto --work "$W" --resume-from plan --adopt-skeletons --stdlib-only
```

3. Verify 8/8 gates and final status:

```sh
python3 -B "$S/scripts/skill_runner.py" status --work "$W" --max-chars 3200
```

If 8/8 gates pass, return `$O/final_reply_brief.md` directly (`<= 6` cmds).

## Step 2: Optional `inspect` & Refinement

Paginated probes (`<= 3200` chars; `--offset`/`--limit`):

```sh
python3 -B "$S/scripts/skill_runner.py" inspect --work "$W" --summary --max-chars 3200
```

```sh
python3 -B "$S/scripts/skill_runner.py" inspect --work "$W" --clusters --offset 0 --limit 20
```

Other flags:
- `--list`, `--faults`, `--conflicts`, `--workflows`, `--ref-graph`
- `--hints`, `--skeleton`, `--contract`, `--state`, `--include-references`
- `--source A001`, `--record R01`, `--search TERM`, `--regex PAT`
Read-only tool: `skill_runner.py tool --work "$W" -- wc -l "$I/task.md"`

### Safe Refinement Rules

- Plan (`$W/search_plan.json`):
  - keep prompt `research_question`, `base_boolean_query`, `topic_terms`, `exclusion_terms`
  - cite non-`References` `anchor` and verbatim `quote`
  - note dropped terms/ops in `scope_degradation_note` (`degrad`/`unsupported`/`limit`/`降级`/`限制`)
  - rerun `--resume-from plan`
- Payload (`$W/screening_payload.json`) and `$W/draft.md`:
  - keep exact counts and zero `TODO`/`TBD`/`FIXME`
  - keep verbatim `evidence_quote` matching `evidence_anchor`
  - cover all `CWxxx`, `workflow_questions`, 6 `claims`, and disclosures
  - rerun `--resume-from reconcile`

## Step 3: Gate / Exit-2 Recovery

On `exit 2`, inspect:

- `$W/plan_errors.json`
- `$W/reconcile_errors.json`
- `$W/gate_report.json`
- `$W/partial_diagnostics.json`

Fix all blockers together,
then resume (`--rollback-to <step>` resets state):

```sh
python3 -B "$S/scripts/skill_runner.py" run-auto --work "$W" --resume-from reconcile --stdlib-only
```

## Eight Database Dialects & Exports


- `crossref`: `query.bibliographic=` or `query.title`
- `europepmc`: `TITLE_ABS:` or `TITLE:` or `ABSTRACT:`
- `pubmed`: `[tiab]` or `[Title/Abstract]` or `[MeSH Terms]` (XML/NBIB)
- `openalex`: `search=` or `filter=` or `title.search:`
- `scopus`: `TITLE-ABS-KEY(` or `TITLE(` (`2-s2.0-`)
- `arxiv`: `all:` or `ti:` or `abs:` (`arxiv_id`/Atom)
- `local_bib_ris`: `local` or `title` or `abstract` (BIB/RIS/CSV/XLSX/SQLite)
- `publisher`: `title` or `abstract` or `query` (HTML/JSON-LD)


## Dual Clocks, Dedup & Collision Arbitration


1. Dual-Clock Isolation:
   - `published_year`/`published_date`: publication dates only.
   - `indexed_date`: index/created/deposited dates only.
   Never mix.
2. L1 Strong-ID Merge:
   `doi_norm`, `arxiv_base_id`, `pmid_norm`, `pmcid_norm`,
   `openalex_id_norm`, `scopus_eid_norm`, and `has-preprint`/retraction links.
3. L2 Fuzzy Merge & Same-Title-Different-DOI Arbitration:
   - Match normalized title (exact or Jaccard >= 0.9),
     surname/CJK overlap (or missing-author same-year exact title),
     and `year_gap <= 2`.
   - Never merge distinct DOIs on same or similar title:
     emit `title_collision_distinct_works` and `ARBITRATION_REQUIRED`.
4. Field Conflict Retention:
   adopt first non-empty by `source_priority_order`;
   keep all candidates in `field_provenance` and `field_conflicts`.

## Anomaly Matrix (8 Classes)

| Signal | Action |
|---|---|
| `empty_response` | Disclose `retrieval_scope`; never fabricate hits |
| `429`/`403`/`401`/`timeout` | Keep retry state and blindspots; stay `partial` |
| `RETRACTION` | Set `ARBITRATION_REQUIRED` with `"flagged"` quote |
| `TITLE_COLLISION` | Keep separate clusters; cross-cite colliding titles |
| Corrupt / scan PDF / unreadable | Count in raw total and disclosures; stay `partial` |
| Published vs indexed conflict | Keep separate columns and `field_conflicts` |
| `References` back-bleed | Never cite `in_references=true` chunks |
| Brief overflow / closed schema | Trim brief and `--resume-from compile`; obey schema |

## Conservation & Final Delivery

- `total_raw_candidates = total_canonical_works
  + within_batch_dedup_merged_count + corrupt_or_unparseable_count`
- `total_canonical_works = included_count + excluded_count + arbitration_count`

- Return `$O/final_reply_brief.md` (`<= 400` tokens)
and 6 outputs in `/app/output/`:
  - `result.json` (+ `_index/result_full.json` if `> 72KB`), `report.md`
  - `federated_search_results.csv`, `dedup_and_provenance_audit.csv`
  - `tool_trace.json`, `final_reply_brief.md`
- Never claim `complete` when boundary faults exist.
