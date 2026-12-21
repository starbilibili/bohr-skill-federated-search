from common import *
import sqlite3


def scan(i, exclude):
    stack = [i]
    while stack:
        d = stack.pop()
        try:
            mode = d.stat().st_mode
            if not mode & 0o444 or not mode & 0o111:
                raise PermissionError
            with os.scandir(d) as it:
                children = sorted(it, key=lambda e: e.name)
        except OSError:
            yield dict(
                relpath=d.relative_to(i).as_posix(), issue="directory_unreadable"
            )
            continue
        for e in children:
            p = Path(e.path)
            rel = p.relative_to(i).as_posix()
            a = dict(relpath=rel)
            try:
                a["mode"] = stat.S_IMODE(e.stat(follow_symlinks=False).st_mode)
                if e.is_symlink():
                    a["issue"] = "skipped_symlink"
                    try:
                        a["symlink_escapes_root"] = not p.resolve().is_relative_to(i)
                    except (OSError, RuntimeError):
                        a["symlink_escapes_root"] = True
                elif rel != "." and rel in exclude:
                    a["issue"] = "excluded"
                elif e.is_dir(follow_symlinks=False):
                    a["directory"] = True
                    stack.append(p)
                else:
                    a.update(sha256=sha(p), size_bytes=p.stat().st_size)
            except (OSError, ValueError):
                a["issue"] = "file_unreadable"
            yield a


def latex(s):
    return (
        re.sub(r"""\\['"\x60^~=.](?:\{)?([A-Za-z])\}?""", r"\1", s)
        .replace("{", "")
        .replace("}", "")
    )


def date_value(v):
    if isinstance(v, dict):
        parts = as_list(v.get("date-parts"))
        if parts:
            return "-".join(str(n).zfill(2) for n in as_list(parts[0]))
        v = v.get("date-time") or v.get("date")
    return scalar(v).replace("/", "-").rstrip("-")


def record(raw):
    d = {k.lower().replace("-", "_"): v for k, v in raw.items()}

    def get(*keys):
        return next(
            (d[k] for k in keys if d.get(k) is not None and d[k] != "" and d[k] != []),
            "",
        )

    def val(*keys):
        return scalar(get(*keys))

    authors = get(
        "authors",
        "dc:creator",
        "author",
        "au",
        "a1",
        "authorstring",
        "author_string",
        "authorships",
    ) or as_dict(d.get("authorlist")).get("author")
    names = []
    for a in many(authors):
        if isinstance(a, dict):
            a = as_dict(a.get("author")) or a
            name = (
                a.get("display_name")
                or a.get("fullName")
                or a.get("name")
                or ", ".join(
                    filter(
                        None,
                        [
                            a.get("family") or a.get("lastName"),
                            a.get("given") or a.get("firstName"),
                        ],
                    )
                )
            )
            if name:
                names.append(str(name))
        else:
            names.extend(
                re.split(
                    r"\s+and\s+|;\s*|,\s*(?=[^,]+ [A-Z]{1,3}(?:,|$))", latex(scalar(a))
                )
            )
    title = latex(val("title", "dc:title", "ti", "t1", "display_name", "article_title", "work_title", "paper_title", "publication_title", "document_title", "标题", "题名", "文献标题"))
    abstract = val("abstract", "abstracttext", "description", "ab", "n2", "摘要")
    for key, src in [("title", title), ("abstract", abstract)]:
        if "\n" in src:
            cleaned = "\n".join(
                c["text"] for c in chunks(src, "x") if not c["in_references"]
            )
            if key == "title":
                title = cleaned
            else:
                abstract = cleaned
    ids = as_dict(d.get("ids"))
    return dict(
        title=title,
        authors=names,
        abstract=abstract,
        doi=val("doi", "prism:doi", "do", "doi_norm") or scalar(ids.get("doi")),
        arxiv_id=val("arxiv", "arxiv_id", "eprint", "arxiv_base_id"),
        pmid=val("pmid")
        or scalar(ids.get("pmid"))
        or (val("id") if val("source") == "MED" else ""),
        pmcid=val("pmcid") or scalar(ids.get("pmcid")),
        journal=val(
            "container_title", "journal", "journaltitle", "jo", "jf", "t2", "期刊"
        ),
        **(lambda idx_v, pub_v, raw_d: {
            "published_date": pub_v or (raw_d if raw_d and raw_d != idx_v else ""),
            "indexed_date": idx_v,
        })(
            date_value(
                get(
                    *dict.fromkeys(
                        [k.lower().replace("-", "_") for k in RULES.get("clocks", {}).get("indexed_date", [])]
                        + [
                            "indexed_date",
                            "firstindexdate",
                            "indexed",
                            "created",
                            "deposited",
                            "updated_date",
                            "created_date",
                            "imported_at",
                            "import_date",
                            "date_added",
                            "local_import_time",
                            "indexed_at",
                            "edat",
                            "crdt",
                            "dcom",
                            "入库日期",
                        ]
                    )
                )
            ),
            date_value(
                get(
                    *dict.fromkeys(
                        [k.lower().replace("-", "_") for k in RULES.get("clocks", {}).get("published_date", [])]
                        + [
                            "published_date",
                            "firstpublicationdate",
                            "published_print",
                            "published_online",
                            "published",
                            "issued",
                            "publication_date",
                            "prism:coverdate",
                            "da",
                            "y1",
                            "py",
                            "dp",
                            "出版日期",
                        ]
                    )
                )
            ),
            date_value(get("date")),
        ),
        year=val("published_year", "year", "pubyear", "py", "publication_year"),
        type=val("type", "ty", "version_state"),
        version=val("version", "m1", "arxiv_version"),
        keywords=many(get("keywords", "kw", "keywordlist")),
        citation_count=get(
            "citedbycount", "cited_by_count", "is_referenced_by_count", "citation_count"
        ),
        raw=raw,
    )


def table(rows, issues, strict=True):
    if not rows:
        if strict:
            issues.append("empty_table")
        return []
    head = [s.strip() for s in rows[0]]
    if not set(x.lower().strip() for x in head) & set(
        "title ti article_title work_title paper_title publication_title document_title dc:title doi prism:doi arxiv_id pmid pmcid openalex_id scopus_eid eid 标题 题名 文献标题".split()
    ):
        if strict:
            issues.append("schema_drift")
        return []
    out = []
    for row in rows[1:]:
        if not any(row):
            continue
        if len(row) != len(head):
            issues.append("ragged_rows")
        out.append(dict(zip(head, row)))
    if strict and not out:
        issues.append("empty_table")
    return out


FAULTS = re.compile(TAX["faults"], re.I)
CANDIDATES = "candidates papers records articles items entries studies results".split()


def md_tables(text):
    fence = ""
    buf = []
    for block in chunks(text, "doc"):
        if block["in_references"]:
            continue
        for line in block["text"].splitlines() + [""]:
            s = line.strip()
            if s.startswith(("~~~", chr(96) * 3)) and (
                not fence or s.startswith(fence)
            ):
                fence = "" if fence else s[:3]
            if not fence and "|" in s:
                buf.append([t.strip() for t in s.strip("|").split("|")])
            else:
                if len(buf) >= 2 and all(re.fullmatch(":?-+:?", x) for x in buf[1]):
                    yield buf[:1] + buf[2:]
                buf = []


def fault_codes(x):
    if x.get("resolved") is True or x.get("recovered") is True:
        return []
    codes = set()
    for k in (
        "status",
        "feed_status",
        "error",
        "http_status",
        "status_code",
        "state",
        "code",
    ):
        s = scalar(x.get(k)).lower()
        if s in TAX["healthy"]:
            continue
        for m in FAULTS.finditer(s):
            if re.match(r"[-–]\d", s[m.end() :]) or s[: m.start()].endswith("/"):
                continue
            codes.add(
                {
                    "429": "rate_limited",
                    "http_429": "rate_limited",
                    "401": "permission_denied",
                    "403": "permission_denied",
                }.get(m[0], m[0])
            )
    return sorted(
        codes | {k for k, v in x.items() if v is True and FAULTS.fullmatch(k)}
    )


def dbname(name):
    name = scalar(name).lower().replace(" ", "")
    if name in ("localbib", "bibtex", "ris", "local", "bib"):
        return "local_bib_ris"
    return next((d for d in RULES["dialects"] if d in name), name or "local_bib_ris")


def adapt(raw, db):
    r = record(raw)
    ids = as_dict(raw.get("ids"))
    loc = as_dict(as_dict(raw.get("primary_location")).get("source"))
    inv = as_dict(raw.get("abstract_inverted_index"))
    if inv:
        r["abstract"] = " ".join(
            t
            for _, t in sorted(
                (i, t)
                for t, idx in inv.items()
                for i in as_list(idx)
                if isinstance(i, int)
            )
        )
    if not r["journal"]:
        r["journal"] = scalar(loc.get("display_name") or raw.get("publicationName"))
    if db == "pubmed" and not r["pmid"]:
        r["pmid"] = scalar(raw.get("AN") or raw.get("id"))
    if db == "arxiv" and not r["arxiv_id"]:
        r["arxiv_id"] = scalar(raw.get("id"))
    year = re.search(r"(?:18|19|20)\d\d", r["year"] or r["published_date"])

    def field(*keys):
        return next((scalar(raw[k]) for k in keys if scalar(raw.get(k))), "")

    alert = any(
        str(v).lower() in ("true", "yes", "y", "1", "retracted", "withdrawn")
        for k, v in raw.items()
        if k.lower()
        in (
            "isretracted",
            "is_retracted",
            "retracted",
            "withdrawn",
            "retraction_status",
        )
    )
    alert = (
        alert
        or re.search(
            r"retract|withdraw",
            dump(
                [
                    raw.get(k)
                    for k in ("relation", "update-to", "pubTypeList", "type", "status")
                ]
            ),
            re.I,
        )
        or re.match("retract.*:", r["title"], re.I)
    )
    r.update(
        published_year=int(year[0]) if year else "",
        openalex_id=field("openalex_id")
        or scalar(ids.get("openalex"))
        or (field("id") if db == "openalex" else ""),
        scopus_eid=field("eid", "scopus_eid"),
        volume=field("volume", "VL"),
        issue=field("issue", "IS", "number"),
        pages=field("page", "pages", "SP"),
        doc_type=r["type"]
        or scalar(
            as_dict(raw.get("pubTypeList")).get("pubType") or raw.get("pubTypeList")
        ),
        is_open_access=raw.get("isOpenAccess", ""),
        retraction_status=(
            "flagged"
            if alert
            else ("negative" if set(raw) & {"isRetracted", "is_retracted"} else "")
        ),
    )
    if scalar(r["citation_count"]).isdigit():
        r["citation_count"] = int(scalar(r["citation_count"]))
    return r


def workflows(case):
    out = []

    def add(x, key=""):
        if isinstance(x, list):
            for v in x:
                add(v, key)
        elif isinstance(x, dict) and not set(x) & {
            "id",
            "question",
            "prompt",
            "text",
            "instruction",
        }:
            for k, v in x.items():
                add(v, k)
        elif x:
            name = scalar(as_dict(x).get("id")) or key or "Q"
            if name == "Q" or any(y["id"] == name for y in out):
                name += str(len(out) + 1)
            out.append(dict(id=name, question=x))

    for k in (
        "workflow_questions",
        "workflows",
        "questions",
        "query",
        "reference",
        "iteration",
        "quality",
    ):
        if k in case:
            add(case[k], k)
    return out


class Collector:
    def __init__(self):
        self.records = []
        self.edges = []
        self.states = []
        self.blocks = []
        self.issues = []
        self.dbs = set()

    def issue(self, code, db=""):
        if db:
            self.dbs.add(db)
        self.issues.append(
            dict(
                asset_id=self.aid,
                code=code,
                source_db=db,
                severity="advisory" if code in TAX["advisory"] else "boundary",
            )
        )

    def add(self, x, db, request=None):
        x = as_dict(x)
        inferred_db = x.get("source_db") or x.get("database") or x.get("db")
        if not inferred_db and db == "local_bib_ris":
            if x.get("eid") or x.get("scopus_eid") or "2-s2.0-" in scalar(x.get("id")):
                inferred_db = "scopus"
            elif x.get("arxiv_id") or "arxiv.org/" in scalar(x.get("id")).lower():
                inferred_db = "arxiv"
            elif x.get("authorships") or x.get("abstract_inverted_index") or "openalex.org/" in scalar(x.get("id")).lower():
                inferred_db = "openalex"
            elif x.get("publisher_export") or x.get("crossmark") or x.get("citation_publisher"):
                inferred_db = "publisher"
        db = dbname(inferred_db or db)
        self.dbs.add(db)
        try:
            r = adapt(x, db)
        except (ValueError, TypeError, AttributeError):
            r = adapt({}, db)
        if not any(
            r[k]
            for k in (
                "title",
                "doi",
                "pmid",
                "pmcid",
                "arxiv_id",
                "openalex_id",
                "scopus_eid",
            )
        ):
            r["corrupt"] = True
            self.issue("corrupt_or_unparseable", db)
        r.update(source_asset_id=self.aid, source_db=db, request=request or {})
        self.records.append(r)
        for k in ("reference", "references", "referenced_works"):
            for v in many(x.get(k)):
                self.edges.append(
                    dict(
                        source_asset_id=self.aid,
                        record_index=len(self.records) - 1,
                        target=v,
                    )
                )

    def parse(self, x, db, request=None, expected=False):
        if isinstance(x, list):
            for y in x:
                self.parse(y, db, request, True)
            return
        if not isinstance(x, dict):
            if expected:
                self.add({}, db)
            return
        if "resultList" in x:
            db = "europepmc"
        elif isinstance(x.get("message"), dict):
            db = "crossref"
        elif "search-results" in x:
            db = "scopus"
        elif "arxiv_id" in x and db == "local_bib_ris":
            db = "arxiv"
        elif "meta" in x and "results" in x and db == "local_bib_ris":
            db = "openalex"
        elif (
            ("publisher_export" in x or "crossmark" in x or "publisher_records" in x)
            and db == "local_bib_ris"
        ):
            db = "publisher"
        elif ("PubmedArticle" in x or "MedlineCitation" in x) and db == "local_bib_ris":
            db = "pubmed"
        if (
            "abstract_inverted_index" in x
            or "authorships" in x
            or "openalex.org/" in scalar(x.get("id"))
        ):
            db = "openalex"
        db = dbname(x.get("source_db") or x.get("database") or x.get("db") or db)
        request = (
            x.get("request") or x.get("query_parameters") or x.get("query") or request
        )
        for k in ("reference_graph", "reference_graph_edges", "edges"):
            graph = x.get(k)
            for edge in many(as_dict(graph).get("edges", graph)):
                if isinstance(edge, dict) and "target" in edge:
                    self.edges.append(dict(edge, source_asset_id=self.aid))
                else:
                    self.edges.append(dict(source_asset_id=self.aid, target=edge))
        for k in (
            "import_states",
            "retry_states",
            "feed_status",
            "states",
            "import_state",
            "retry_state",
        ):
            if isinstance(x.get(k), (list, dict)):
                for item in many(x[k]):
                    if (
                        isinstance(item, dict)
                        and not fault_codes(item)
                        and not set(item)
                        & {
                            "source_db",
                            "status",
                            "http_status",
                            "state",
                            "error",
                            "retry_count",
                            "code",
                        }
                    ):
                        for name, v in item.items():
                            self.parse(
                                v if isinstance(v, dict) else dict(status=v),
                                dbname(name),
                            )
                    else:
                        self.parse(item, db)
        codes = fault_codes(x)
        if (
            codes
            or set(x)
            & {
                "http_status",
                "retry_count",
                "status",
                "state",
                "resolved",
                "imported_at",
                "local_import_time",
                "cursor",
                "watermark",
            }
            or isinstance(x.get("feed_status"), str)
        ):
            self.dbs.add(db)
            self.states.append(
                dict(
                    source_asset_id=self.aid,
                    source_db=db,
                    codes=codes,
                    state={
                        k: v
                        for k, v in x.items()
                        if k
                        in (
                            "status",
                            "state",
                            "http_status",
                            "retry_count",
                            "error",
                            "resolved",
                            "feed_status",
                            "imported_at",
                            "local_import_time",
                            "watermark",
                            "cursor",
                            "page",
                        )
                    },
                )
            )
            for code in codes:
                self.issue(code, db)
        if isinstance(x.get("message"), dict):
            return self.parse(x["message"], "crossref", request)
        for wrapper, key, source in (
            ("resultList", "result", "europepmc"),
            ("search-results", "entry", "scopus"),
        ):
            if wrapper in x:
                entries = as_dict(x[wrapper]).get(key)
                if entries == []:
                    self.issue("empty_response", source)
                elif not isinstance(entries, (dict, list)):
                    self.issue("schema_drift", source)
                else:
                    self.parse(entries, source, request)
                return
        for k in CANDIDATES + [
            "data",
            "response",
            "responses",
            "works",
            "batch",
            "payload",
            "body",
        ]:
            if isinstance(x.get(k), (list, dict)):
                if not x[k]:
                    self.issue("empty_response", db)
                return self.parse(x[k], db, request)
        for key in RULES["dialects"]:
            if isinstance(x.get(key), (list, dict)):
                self.parse(x[key], key, request)
        if set(x) & set(
            "title DOI doi pmid pmcid display_name arxiv_id dc:title".split()
        ) or (
            expected
            and not codes
            and not set(x)
            & {
                "status",
                "retry_count",
                "state",
                "http_status",
                "edges",
                "reference_graph",
            }
        ):
            self.add(x, db, request)

    def read(self, p, asset, control):
        ext = p.suffix.lower()
        db = next(
            (k for k in RULES["dialects"] if k in p.name.lower()), "local_bib_ris"
        )
        if control:
            asset["role"] = "control_meta"
        elif re.search(
            "protocol|policy|criteria|规则|协议|contract", p.name, re.I
        ) or ext in (".yaml", ".yml"):
            asset["role"] = "search_protocol"
        elif ext in (".pdf", ".md", ".txt") or "graph" in p.name:
            asset["role"] = "reference_graph_or_doc"
        elif re.search("retry|state|status", p.name):
            asset["role"] = "import_or_retry_state"
        else:
            asset["role"] = "db_response_batch"
        issues = []

        def rows(rs, strict=True):
            for r in table(rs, issues, strict):
                self.add(r, db)

        if ext == ".pdf":
            info = extract_pdf(p, self.stdlib)
            asset["pdf"] = {k: v for k, v in info.items() if k != "pages"}
            if info["status"] != "ok":
                self.issue(info["status"])
            for warning in info["issues"]:
                self.issue(warning)
            text = "\n".join("\n".join(ls) for _, ls in info["pages"])
        elif ext == ".xlsx":
            for rs in xlsx(p):
                rows(rs)
            for code in issues:
                self.issue(code, db)
            return
        elif ext in (".db", ".sqlite", ".sqlite3"):
            con = sqlite3.connect(p.as_uri() + "?mode=ro&immutable=1", uri=True)
            try:
                for (name,) in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                ).fetchall():
                    if name.lower().startswith("sqlite_"):
                        continue
                    cur = con.execute('SELECT * FROM "' + name.replace('"', '""') + '"')
                    rows(
                        [[d[0] for d in cur.description]]
                        + [
                            [
                                (
                                    v.decode(errors="replace")
                                    if isinstance(v, bytes)
                                    else v
                                )
                                for v in r
                            ]
                            for r in cur
                        ]
                    )
            finally:
                con.close()
            for code in issues:
                self.issue(code, db)
            return
        else:
            text, asset["encoding"] = decode(p.read_bytes())
        if (
            control
            or asset["role"] == "search_protocol"
            or ext in (".pdf", ".md", ".txt")
        ):
            self.blocks.extend(chunks(text, self.aid, ext))
        if control or asset["role"] == "search_protocol":
            return
        if ext == ".json":
            before = len(self.records), len(self.states), len(self.edges), len(self.issues)
            data = json.loads(text)
            if set(as_dict(data)) & {
                "$schema",
                "$defs",
                "output_contract",
                "properties",
                "rules",
                "protocol",
                "criteria",
            } and not set(data) & set(CANDIDATES):
                asset["role"] = "search_protocol"
                self.blocks.extend(chunks(text, self.aid, ext))
                return
            self.parse(data, db)
            if (
                before == (len(self.records), len(self.states), len(self.edges), len(self.issues))
                and data
                and not any(
                    k in as_dict(data) for k in CANDIDATES + ["message", "resultList"]
                )
            ):
                self.issue("schema_drift", db)
        elif ext in (".ndjson", ".jsonl"):
            for line in text.splitlines():
                if line.strip():
                    try:
                        self.parse(json.loads(line), db, expected=True)
                    except ValueError:
                        self.add({}, db)
        elif ext == ".bib":
            batch = list(bib_entries(text, issues))
            for x in batch or [{}]:
                self.add(x, db)
        elif ext == ".ris":
            for part in re.split(r"(?m)^\s*ER\s*-[^\n]*", text):
                if not part.strip():
                    continue
                marker = re.search(r"(?m)^TY\s+-\s*\S+", part)
                if not marker or part[: marker.start()].strip():
                    self.add({}, db)
                if marker:
                    for x in ris_entries(part[marker.start() :]):
                        self.add(x, db)
            if not text.strip():
                self.add({}, db)
        elif ext in (".tsv", ".csv"):
            rows(
                list(
                    csv.reader(
                        io.StringIO(text), delimiter="\t" if ext == ".tsv" else ","
                    )
                )
            )
        elif ext == ".xml":
            batch = list(xml_entries(text))
            for x in batch:
                self.add(x, x.get("source_db") or db)
            if not batch and text.strip():
                self.add({}, db)
        elif ext == ".nbib":
            batch = list(nbib_entries(text))
            for x in batch:
                self.add(x, x.get("source_db") or ("pubmed" if db == "local_bib_ris" else db))
            if not batch and text.strip():
                self.add({}, db)
        elif ext in (".html", ".htm"):
            recs, tbls = html_entries(text)
            for x in recs:
                self.add(x, x.get("source_db") or db)
            for rs in tbls:
                rows(rs, False)
            if not recs and not tbls:
                self.blocks.extend(chunks(re.sub(r"<[^>]+>", " ", text), self.aid, ".txt"))
        elif ext in (".md", ".txt", ".pdf"):
            for rs in md_tables(text):
                rows(rs, False)
            for s, t in re.findall(r"(?m)^(\S+)\s*->\s*(\S+)", text):
                self.edges.append(dict(source_asset_id=self.aid, source=s, target=t))
        else:
            self.issue("unsupported_format", db)
        for code in issues:
            if code != "bib_entry_malformed":
                self.issue(code, db)


def main():
    p = parser("input", "case", "task", "output")
    p.add_argument("--exclude", nargs="+", default=[])
    a = p.parse_args()
    i, w, o = a.input, a.work, a.output
    separate(i, w, o)
    require(
        a.case.is_relative_to(i) and (not a.task or a.task.is_relative_to(i)),
        "controls outside input",
    )
    case = load(a.case)
    if not (o / "result.json").exists():
        bootstrap_outputs(
            w,
            o,
            dict(
                case_id=case.get("case_id"),
                sources=[],
                uncertainty=["inventory pending"],
                change_records=["checkpoint"],
            ),
            contract(case)[0],
            current_step="inventory",
            next_cmd="python3 -B " + chr(34) + "$S/scripts/skill_runner.py" + chr(34) + " plan --work " + chr(34) + "$W" + chr(34) + " --emit-skeleton",
        )
    c = Collector()
    c.stdlib = a.stdlib_only
    assets = list(scan(i, a.exclude))
    for j, f in enumerate(assets, 1):
        aid = c.aid = f["asset_id"] = f"A{j:03}"
        rel = safe(f["relpath"])
        src = i / rel
        f["role"] = "noise_asset"
        if f.get("issue"):
            c.issue(f["issue"])
            continue
        if f.get("directory"):
            continue
        dest = "snapshots/raw/" + aid + "__" + re.sub(r"[^\w.-]", "_", src.name)[-72:]
        with atomic(w / dest) as t:
            shutil.copyfile(src, t)
        require(sha(w / dest) == f["sha256"], "snapshot drift")
        f["snapshot"] = dest
        if src.name in (".DS_Store", "Thumbs.db"):
            c.issue("noise_asset")
            continue
        try:
            c.read(
                w / dest,
                f,
                src in (a.case, a.task) or src.name in ("case.json", "task.md"),
            )
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            sqlite3.Error,
            ET.ParseError,
            zipfile.BadZipFile,
            csv.Error,
        ):
            c.add({}, "local_bib_ris")
    if not c.records and not any(f["role"] == "db_response_batch" for f in assets):
        c.aid = next(f["asset_id"] for f in assets if i / f["relpath"] == a.case)
        for k in CANDIDATES:
            if isinstance(case.get(k), list):
                c.parse(case[k], "local_bib_ris")
                break
    used = set()
    for j, r in enumerate(c.records, 1):
        rid = scalar(
            r["raw"].get("raw_record_id")
            or r["raw"].get("bibkey")
            or r["raw"].get("ID")
        )
        if not re.fullmatch("R[0-9]+", rid) or rid in used:
            rid = f"R{j:02}"
        while rid in used:
            rid += "x"
        used.add(rid)
        r["raw_record_id"] = rid
        r["anchor"] = rid
        body = {k: v for k, v in r.items() if k in RULES["fields"] and v != ""}
        for k in (
            "update-to",
            "relation",
            "isRetracted",
            "is_retracted",
            "status",
            "version",
        ):
            if k in r["raw"]:
                body[k] = r["raw"][k]
        c.blocks.append(
            dict(
                anchor=rid,
                text=dump(body),
                asset_id=r["source_asset_id"],
                in_references=False,
            )
        )
    for e in c.edges:
        if "record_index" in e:
            e["source"] = c.records[e.pop("record_index")]["raw_record_id"]
    for j, state in enumerate(c.states, 1):
        state["anchor"] = f"S{j:03}"
        c.blocks.append(
            dict(
                anchor=state["anchor"],
                text=dump(strip_private_raw_fields(state["state"])),
                asset_id=state["source_asset_id"],
                in_references=False,
            )
        )
    c.records.sort(key=lambda r: int(re.search(r"\d+", r["raw_record_id"])[0]))
    c.aid = next(f["asset_id"] for f in assets if i / f["relpath"] == a.case)
    required = case.get("databases") or case.get("sources_required")
    if isinstance(required, dict) and not {"source_db", "name"} & required.keys():
        required = list(required)
    for x in many(required):
        db = dbname(as_dict(x).get("source_db") or as_dict(x).get("name") or x)
        if db not in c.dbs:
            c.issue("missing_source", db)
    if not c.records:
        c.issue("no_candidates")
    write(w / CHUNKS_FILE, c.blocks)
    inv = dict(
        input=str(i),
        output=str(o),
        work=str(w),
        case_path=str(a.case),
        case_sha256=sha(a.case),
        case_id=case.get("case_id"),
        assets=assets,
        records=c.records,
        workflow_questions=workflows(case),
        reference_graph_edges=c.edges,
        import_states=c.states,
        databases=sorted(c.dbs),
        issues=c.issues,
        chunks_file=CHUNKS_FILE,
        chunks_sha256=sha(w / CHUNKS_FILE),
        exclude=a.exclude,
    )
    write(w / "search_inventory.json", inv)
    write(
        w / "snapshot_manifest.json",
        dict(assets=assets, inventory_sha256=sha(w / "search_inventory.json")),
    )
    db_list = ", ".join(inv["databases"]) or "none"
    iss_list = ", ".join(sorted({x["code"] for x in c.issues})) or "none"
    digest_lines = [
        "# Search inventory",
        md_bullets(
            [
                f"databases: {db_list}",
                f"records: {len(c.records)}",
                f"issues: {len(c.issues)} ({iss_list})",
                "workflows: " + str(len(inv["workflow_questions"])),
            ]
        ),
        md_table(
            ["asset_id", "role", "relpath"],
            [[f["asset_id"], f["role"], f["relpath"]] for f in assets[:20]],
        ),
    ]
    write(w / "search_digest.md", "\n\n".join(x for x in digest_lines if x)[:2400])
    trace(w, "search_inventory", inv["assets"], inv)
    print(len(assets), len(c.records), len(c.issues))

if __name__ == "__main__":
    execute(main)
