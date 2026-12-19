"""Offline release checks. All test fixtures live outside the package."""

import py_compile
from unittest.mock import patch
from common import *

sys.path.insert(0, str(ROOT / "examples"))
from run_minimal_demo import Demo

ALLOWED_SUFFIXES = {".md", ".py", ".json", ".yaml", ".yml", ".csv", ".bib", ".txt", ".tex"}
BANNED_SUFFIXES = {".ris", ".jsonl", ".tsv", ".xml", ".log", ".pyc"}
HARNESS_CORE_FILES = [
    "__init__.py",
    "bootstrap_skeleton.py",
    "bounded_io.py",
    "common_schema.py",
    "error_accumulator.py",
    "skill_runner.py",
]


def estimate(s):
    return sum(2 if ord(x) > 127 else 0 for x in s) + math.ceil(
        sum(ord(x) < 128 for x in s) / 3
    )


def package(root, strict=False, scratch=None):
    paths = list(root.rglob("*"))
    url = root / "GITHUB_URL.txt"
    require(
        not any(
            p.is_symlink() or p.name in (".git", "__pycache__", ".DS_Store")
            for p in paths
        ),
        "links/cache",
    )
    files = [p for p in paths if p.is_file()]
    expected_count = 42 + int((root / "GITHUB_URL.txt").is_file())
    require(len(files) == expected_count and len(files) <= 50, "file count " + str(len(files)))
    for name in HARNESS_CORE_FILES:
        require((root / "scripts/harness_core" / name).is_file(), "missing harness_core " + name)
    require((root / "scripts/skill_runner.py").is_file(), "missing skill_runner.py")

    size = 0
    forbidden = ["/Us" + "ers/", "/ho" + "me/", "C:" + chr(92)]
    for p in files:
        require(p.suffix.lower() not in BANNED_SUFFIXES, "banned extension " + p.name)
        require(
            p.name == "LICENSE"
            or p == url
            or p.suffix.lower() in ALLOWED_SUFFIXES,
            "extension " + p.name,
        )
        b = p.read_bytes()
        s = b.decode("utf8")
        size += len(b)
        require(
            len(b) <= 500000
            and "\0" not in s
            and not any(x in s for x in forbidden)
            and not re.search(
                r"(?i)(?:api[_-]?key|access[_-]?token|password)\\s*[:=]\\s*[\\x22\\x27]?[a-z0-9_-]{10,}|gh[pousr]_[a-zA-Z0-9]{20,}|sk-[a-zA-Z0-9_-]{20,}|-{5}BEGIN .*PRIVATE KEY|[\\w.-]+@[\\w.-]+\\.[a-z]{2,}",
                s,
            ),
            "sensitive or invalid " + p.name,
        )
        if p.suffix in (".json", ".yaml"):
            json.loads(s)
        if p.suffix == ".py" and scratch:
            py_compile.compile(
                str(p), cfile=str(scratch / (p.stem + ".pyc")), doraise=True
            )
    require(size <= 2000000, "size")

    skill = (root / "SKILL.md").read_text("utf8")
    sub = (root / "SUBMISSION.md").read_text("utf8")
    require(
        len(skill.encode("utf8")) <= 6800
        and 80 <= len(skill.splitlines()) <= 200
        and estimate(skill) < 3200,
        "skill budget " + str(len(skill.encode("utf8"))) + "/" + str(len(skill.splitlines())),
    )
    for required_tok in ("skill_runner.py", "--bootstrap", "--resume-from", "3200", "400"):
        require(required_tok in skill, "skill missing " + required_tok)
    for banned_tok in ("set -euo pipefail", "16384", "16,384", "tool_trace.jsonl", "source_chunks.jsonl"):
        require(banned_tok not in skill, "skill banned " + banned_tok)

    cc_report_src = (root / "scripts/contract_compiler.py").read_text("utf8").split("def report(")[1].split("def build(")[0]
    require("dump(" not in cc_report_src and "json.dumps(" not in cc_report_src, "dump in report()")

    require(
        50 <= len(sub.splitlines()) <= 70
        and re.findall("^## (.*)$", sub, re.M) == ["好任务", "好作品", "好效果"],
        "submission",
    )
    require(
        load(root / "examples/sample_outputs/expected_result_example.json")[
            "_example_notice"
        ]
        == "ILLUSTRATIVE_SYNTHETIC_EXAMPLE_ONLY",
        "notice",
    )
    if strict or url.is_file():
        require(url.is_file(), "missing GITHUB_URL.txt")
        ls = url.read_text().strip().splitlines()
        require(
            1 <= len(ls) <= 2
            and re.fullmatch(
                r"https://github\.com/[A-Za-z0-9-]+/[\w.-]+(?:/[\w.%/+~-]*)?", ls[0]
            )
            and not re.search(
                r"placeholder|your[-_]?name|example/|/\.{1,2}(?:/|$)", ls[0], re.I
            ),
            "invalid GITHUB_URL.txt",
        )
        if len(ls) == 2:
            require((root / safe(ls[1])).exists(), "missing URL target")
    return dict(
        files=len(files),
        bytes=size,
        skill_bytes=len(skill.encode("utf8")),
        skill_lines=len(skill.splitlines()),
        skill_estimate=estimate(skill),
    )


def sheet(path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "xl/styles.xml",
            "<styleSheet><numFmts><numFmt numFmtId=\"170\" formatCode=\"[Red]0\"/></numFmts><cellXfs><xf numFmtId=\"170\"/><xf numFmtId=\"14\"/></cellXfs></styleSheet>",
        )
        z.writestr(
            "xl/worksheets/sheet1.xml",
            "<worksheet><sheetData><row><c><v>42</v></c><c s=\"1\" t=\"str\"><v>123</v></c><c s=\"1\" t=\"e\"><v>Na</v></c><c t=\"s\"><v/></c><c s=\"1\"><v>45000</v></c></row></sheetData></worksheet>",
        )
    write(path, buf.getvalue())
    require(
        next(xlsx(path))[0] == ["42", "123", "Na", "", "2023-03-15"], "sheet styles"
    )


def pdf_probe(path):
    stream = b"BT /F1 12 Tf 10 20 Td (A synthetic readable page for analysis) Tj ET"
    for chained in (False, True):
        data = base64.a85encode(zlib.compress(stream) if chained else stream) + b"~>"
        filters = b"[/ASCII85Decode /FlateDecode]" if chained else b"/A85"
        write(
            path,
            b"%PDF-1.4\n1 0 obj << /Type /Page /Contents 2 0 R >> endobj\n2 0 obj << /Filter "
            + filters
            + b" /Length 3 0 R"
            + b" >> stream\n"
            + data
            + b"junk\nendstream\nendobj\n3 0 obj "
            + str(len(data)).encode()
            + b" endobj\n%%EOF"
            + b" " * 1500,
        )
        require("readable" in str(extract_pdf(path, True)["pages"]), "ASCII85")
    write(path, b"%PDF-1.4\n/Encrypt 3 0 R\n%%EOF")
    with patch(
        "subprocess.run",
        side_effect=[
            subprocess.CompletedProcess(
                [], 0, stdout=b"usable text across an encrypted page (cid:12)"
            )
        ]
        + [OSError()] * 4,
    ):
        pdf = extract_pdf(path)
        require(
            pdf["encrypted"]
            and len(pdf["attempts"]) == 5
            and "partial_glyph_loss" in pdf["issues"]
            and pdf["status"] == "ok",
            "empty password fallback",
        )
    require(extract_pdf(path, True)["status"] == "corrupt_or_encrypted", "encrypted")
    write(path, b"%PDF-1.4\n/Subtype /Image\n%%EOF")
    require(extract_pdf(path, True)["status"] == "unextractable_scan_layer", "scan")


def encrypted_pdf(path):
    stream = zlib.compress(
        b"BT /F1 12 Tf 10 20 Td (A verified synthetic readable empty password page) Tj ET"
    )
    owner = rc4(md5(PDF_PAD)[:5], PDF_PAD)
    key = md5(PDF_PAD + owner + b"\xfc\xff\xff\xff" + b"test")[:5]
    user = rc4(key, PDF_PAD)
    data = rc4(md5(key + b"\x02\0\0\0\0")[:10], stream)
    write(
        path,
        b"%PDF-1.4\n1 0 obj << /Type /Page /Contents 2 0 R >> endobj\n2 0 obj << /Filter /FlateDecode /Length 3 0 R >> stream\n"
        + data
        + b"\nendstream\nendobj\n3 0 obj "
        + str(len(data)).encode()
        + b" endobj\n4 0 obj << /Filter /Standard /V 1 /R 2 /P -4 /O <"
        + owner.hex().encode()
        + b"> /U <"
        + user.hex().encode()
        + b"> >> endobj\ntrailer << /Encrypt 4 0 R /ID [<74657374><74657374>] >>\n%%EOF",
    )
    for mode in (False, True):
        require(
            "readable" in str(extract_pdf(path, mode)["pages"]),
            "indirect encrypted stream",
        )


def probes(t):
    import sqlite3
    from search_inventory import md_tables, fault_codes

    sheet(t / "sheet.xlsx")
    pdf_probe(t / "demo.pdf")
    encrypted_pdf(t / "locked.pdf")
    for ext in (".json", ".yaml", ".yml"):
        s = json.dumps(list(range(70)), indent=2)
        require(list(chunks(s, "a", ext))[0]["text"] == s, "atomic config")
    long = "|title|year|\n|---|---|\n" + "|A|2020|\n" * 70
    fence = chr(96) * 3 + "\n" + long + chr(96) * 3
    require(
        len(list(chunks(fence, "a"))) == len(list(chunks(long, "a"))) == 1
        and not list(md_tables(fence)),
        "md",
    )
    require(len(next(md_tables(long))) == 71, "table")
    require(
        not any(
            fault_codes(dict(status=s))
            for s in TAX["healthy"] + ["4019283", "403-410", "10.1000/4291"]
        ),
        "health",
    )
    require(
        list(bib_entries("@string{type={bad}}\n@article{a,title=type}", []))[0]["title"]
        == "type",
        "macro",
    )
    link = t / "alias"
    link.symlink_to(t, target_is_directory=True)
    demo = Demo(link / "nested", True)
    blocked = demo.i / "zblocked"
    write(blocked, "hidden")
    private = demo.i / "zprivate"
    private.mkdir()
    write(demo.i / "zbad.ris", "garbage")
    write(demo.i / "zbom.ndjson", "{\"title\":\"BOM check\"}".encode("utf-16"))
    db = sqlite3.connect(demo.i / "z.db")
    try:
        db.executescript(
            "create table docs(id integer primary key autoincrement,title text);insert into docs(title) values (" + chr(39) + "SQL check" + chr(39) + ");"
        )
    finally:
        db.close()
    try:
        blocked.chmod(0)
        private.chmod(0)
        demo.plan["db_dialect_queries"].append(
            dict(
                demo.plan["db_dialect_queries"][0],
                source_db="local_bib_ris",
                dialect_query="local title " + demo.plan["base_boolean_query"],
            )
        )
        demo.start()
        demo.lock()
        demo.merge()
        inv = load(demo.w / "search_inventory.json")
        require(
            {x["code"] for x in inv["issues"]}
            == {"directory_unreadable", "file_unreadable", "corrupt_or_unparseable"},
            "permission or format",
        )
        require(
            len(inv["records"]) == 15 and "bdsk-url-1" in inv["records"][8]["raw"],
            "inventory",
        )
        require(
            all(
                stat.S_IMODE(p.stat().st_mode) == 0o644
                for p in demo.w.rglob("*")
                if p.is_file()
            ),
            "modes",
        )
    finally:
        blocked.chmod(0o644)
        private.chmod(0o755)


def main():
    ap = BatchParser()
    ap.add_argument("--strict-github", action="store_true")
    ap.add_argument("--stdlib-only", action="store_true")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp).resolve()
        info = package(ROOT, a.strict_github, t)
        probes(t)
        copy = t / "package"
        shutil.copytree(ROOT, copy)
        (copy / "GITHUB_URL.txt").unlink(missing_ok=True)
        package(copy)
        results = []
        for flags in ([], ["--stdlib-only"]):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(ROOT / "examples/run_minimal_demo.py"),
                    *flags,
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )
            require(proc.returncode == 0, proc.stderr)
            results.append(json.loads(proc.stdout))
        require(results[0] == results[1], "fingerprint mismatch")
        print(dump(dict(**info, **results[0], modes_matched=2)))


if __name__ == "__main__":
    execute(main)
