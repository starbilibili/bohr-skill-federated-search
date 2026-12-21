"""Shared file boundaries, evidence matching and portable readers."""

import argparse, base64, csv, datetime, hashlib, io, json, math, os, re, shlex
import shutil, stat, subprocess, sys, tempfile, unicodedata, zipfile, zlib
import xml.etree.ElementTree as ET
from collections import defaultdict, Counter
from pathlib import Path
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness_core.error_accumulator import AccumulatedValidationError, ErrorAccumulator
from harness_core.bounded_io import (
    BRIEF_MAX_CHARS,
    BRIEF_MAX_TOKENS,
    HARD_MAX_CHARS,
    HARD_MAX_TOKENS,
    compile_final_reply_brief,
    decode_text,
    estimate_tokens,
    md_bullets,
    md_table,
    now_utc_iso,
    paginate_items,
    read_json,
    read_records,
    write_atomic,
    write_json,
    write_json_records,
)
from harness_core.common_schema import (
    build_schema_placeholder,
    deref,
    discover_output_contract,
    downgrade,
    property_specs,
    prune_closed,
    schema_choices,
    status_of,
    validate_against_contract,
    with_status,
)
from harness_core.bootstrap_skeleton import (
    bootstrap_outputs,
    has_placeholder_guard,
    overclaim_guard,
)
from harness_core.skill_runner import StateManager

TRACE_FILE = "tool_trace.json"
LEGACY_TRACE_FILE = "tool_trace.jsonl"
CHUNKS_FILE = "source_chunks.json"
LEGACY_CHUNKS_FILE = "source_chunks.jsonl"



def as_dict(v):
    return v if isinstance(v, dict) else {}


def as_list(v):
    return v if isinstance(v, list) else []


def as_str(v):
    return v if isinstance(v, str) else ""


def dump(v):
    return json.dumps(
        v, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
    )


def digest(v):
    return hashlib.sha256(v if isinstance(v, bytes) else dump(v).encode()).hexdigest()


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


# Each CLI process handles one batch. Keep the resolved roots for subsequent
# reads and writes, including paths reconstructed from the inventory.
_batch_roots = set()


def absolute(p):
    raw = Path(p).absolute()
    require(not raw.is_symlink(), "symlink boundary " + str(raw))
    require(".." not in raw.parts, "unsafe parent")
    if _batch_roots:
        for parent in raw.parents:
            if parent in _batch_roots:
                require(not parent.is_symlink(), "symlink boundary " + str(parent))
                break
            if parent.is_symlink():
                # Resolve only the prefix preceding this link. An ancestor
                # outside the batch (e.g. the system temp alias) is allowed.
                base = parent.parent.resolve()
                require(
                    not any(base.is_relative_to(root) for root in _batch_roots),
                    "symlink boundary " + str(parent),
                )
    return raw.resolve()


def safe(rel):
    require(
        isinstance(rel, str)
        and rel
        and not re.search(r"(^/|\\|^[A-Za-z]:|[\x00])", rel)
        and all(t not in (".", "..", "") for t in rel.split("/")),
        "unsafe path " + str(rel),
    )
    return rel


def readable(p):
    p = absolute(p)
    m = p.stat().st_mode
    require(stat.S_ISREG(m) and m & 0o444, "file_unreadable " + str(p))
    return p


def sha(p):
    h = hashlib.sha256()
    with readable(p).open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def load(p):
    return json.loads(readable(p).read_text("utf-8-sig"))


def lines(p):
    return [json.loads(l) for l in readable(p).read_text().splitlines() if l]


def chmod(p, m):
    try:
        os.chmod(p, m)
    except OSError:
        pass


def mkdir(p):
    p = absolute(p)
    if not p.exists():
        mkdir(p.parent)
        p.mkdir(exist_ok=True)
        chmod(p, 0o755)
    return p


@contextmanager
def atomic(p):
    p = absolute(p)
    require(not p.is_relative_to("/input"), "read-only input")
    mkdir(p.parent)
    fd, tmp = tempfile.mkstemp(dir=p.parent, suffix=".tmp")
    os.close(fd)
    try:
        yield Path(tmp)
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    finally:
        Path(tmp).unlink(missing_ok=True)


def write(p, v):
    with atomic(p) as t:
        if isinstance(v, bytes):
            t.write_bytes(v)
        else:
            t.write_text(v if isinstance(v, str) else dump(v) + "\n", "utf8")


def write_lines(p, rows):
    write(p, "".join(dump(x) + "\n" for x in rows))


def replay_command(w):
    """Use the SKILL.md shell variables for the package and batch directories."""
    inv = load(w / "search_inventory.json")
    roots = [
        (Path(inv[k]), name)
        for k, name in (("input", "I"), ("work", "W"), ("output", "O"))
    ]
    roots.append((ROOT, "S"))

    path_flags = {
        "--input",
        "--output",
        "--work",
        "--case",
        "--task",
        "--plan",
        "--payload",
        "--draft",
        "--draft-report",
        "--projection",
        "--review-overlay",
    }

    def argument(previous, arg):
        flag, sep, value = arg.partition("=")
        if not sep or flag not in path_flags:
            flag, sep, value = "", "", arg
        if value.startswith("/") or (
            (flag or previous) in path_flags and not value.strip().startswith("{")
        ):
            path = Path(value).resolve()
            for root, name in roots:
                if path.is_relative_to(root):
                    rel = path.relative_to(root)
                    suffix = "/" + shlex.quote(str(rel)) if rel.parts else ""
                    return flag + sep + chr(34) + "$" + name + chr(34) + suffix
            canonical = {
                "--draft": "draft.md",
                "--draft-report": "draft.md",
                "--plan": "search_plan.json",
                "--payload": "screening_payload.json",
                "--projection": "projection.json",
            }
            if (flag or previous) in canonical:
                return flag + sep + chr(34) + "$W" + chr(34) + "/" + canonical[flag or previous]
            return shlex.quote("<external-path>")
        for root, name in roots:
            if str(root) in arg:
                return (chr(34) + "$" + name + chr(34)).join(
                    shlex.quote(s) for s in arg.split(str(root))
                )
        return shlex.quote(arg)

    script = chr(34) + "$S" + chr(34) + "/scripts/" + shlex.quote(Path(sys.argv[0]).name)
    args = [argument(prev, arg) for prev, arg in zip(sys.argv, sys.argv[1:])]
    return " ".join(["python3", "-B", script, *args])


def read_trace(w):
    p = w / TRACE_FILE
    if p.exists():
        return as_list(load(p))
    legacy = w / LEGACY_TRACE_FILE
    if legacy.exists():
        return lines(legacy)
    return []


def load_chunks(w):
    p = w / CHUNKS_FILE
    if p.exists():
        return as_list(load(p))
    legacy = w / LEGACY_CHUNKS_FILE
    if legacy.exists():
        return lines(legacy)
    return []


def trace(w, tool, inputs, outputs, **extra):
    p = w / TRACE_FILE
    row = dict(
        tool=tool,
        timestamp=now(),
        input_sha256=digest(inputs),
        output_sha256=digest(outputs),
        replay_cmd=replay_command(w),
        **extra,
    )
    write(p, read_trace(w) + [row])


class BatchParser(argparse.ArgumentParser):
    def parse_args(self, *args, **kwargs):
        opts = super().parse_args(*args, **kwargs)
        _batch_roots.clear()
        for name in ("work", "input", "output"):
            path = getattr(opts, name, None)
            if path:
                _batch_roots.add(absolute(path))
        # Resolve the roots together, independent of argument order. During
        # replay keep auxiliary paths intact until inventory() registers the
        # input and output roots and readable() can check every component.
        for name, value in vars(opts).items():
            if isinstance(value, Path):
                if hasattr(opts, "input") or name in (
                    "work",
                    "output",
                ):
                    setattr(opts, name, absolute(value))
                else:
                    absolute(value)
                    setattr(opts, name, value.absolute())
        return opts


def parser(*names):
    a = BatchParser()
    a.add_argument("--work", type=Path, required=True)
    a.add_argument("--stdlib-only", action="store_true")
    for n in names:
        a.add_argument("--" + n, type=Path)
    return a


def separate(*paths):
    for a in paths:
        for b in paths:
            if a is not b:
                require(not a.is_relative_to(b), "overlapping roots")
    require(len(set(paths)) == len(paths), "duplicate root")


def normalize(s, join=False):
    s = (
        unicodedata.normalize("NFKC", s)
        .translate(str.maketrans("–—−‐‑“”’‘", '-----""' + "''"))
        .replace("\xad", "")
    )
    s = re.sub(r"(?<=\w)-[ \t]*\r?\n\s*(?=\w)", "\ue000", s)
    return " ".join(s.replace("\ue000", "" if join else "-").split()).casefold()


def quote_in_text(quote, text):
    if not as_str(quote):
        return False
    for join in (True, False):
        bits = [
            b.strip()
            for b in re.split(r"\.{3,}|…", normalize(quote, join))
            if b.strip()
        ]
        pos = 0
        body = normalize(text, join)
        for b in bits:
            m = re.search(
                (r"(?<!\d)" if b[0].isdigit() else "")
                + re.escape(b)
                + (r"(?!\d)" if b[-1].isdigit() else ""),
                body[pos:],
            )
            i = m.start() + pos if m else -1
            if i < 0:
                break
            pos = i + len(b)
        else:
            if bits:
                return True
    return False


def compact(anchors, max_n=12):
    if isinstance(anchors, str):
        anchors = re.split(r"[,|;，、\s]+", anchors.strip(" ,|;，、"))
    a = [str(x).strip(" ,|[]–-") for x in (anchors or []) if str(x).strip(" ,|[]–-")]
    return ", ".join(a[:max_n]) + (f" …(+{len(a) - max_n})" if len(a) > max_n else "")


compact_anchors = compact


def decode(b):
    for e in (
        ["utf-8-sig"]
        + (["utf-16"] if b.startswith((b"\xff\xfe", b"\xfe\xff")) else [])
        + ["gb18030", "cp1252"]
    ):
        try:
            return b.decode(e), e
        except UnicodeError:
            pass
    return b.decode("cp1252", "replace"), "cp1252-lossy"


def pdfstr(b):
    if not isinstance(b, bytes):
        return str(b or "")
    if b.startswith((b"\xfe\xff", b"\xff\xfe")):
        return b.decode("utf-16", "replace")
    try:
        return b.decode()
    except UnicodeError:
        return b.decode("cp1252", "replace")


LEX = re.compile(rb"%[^\r\n]*|<<|>>|<[a-fA-F0-9\s]*>|\[|\]|\(|/?[^\s<>\[\]()%/]+")
REF = re.compile(rb"(\d+)\s+\d+\s+R\b")


def pdf_tokens(data):
    i = 0
    while True:
        m = LEX.search(data, i)
        if not m:
            return
        t, i = m[0], m.end()
        if t.startswith(b"%"):
            continue
        if t == b"(":
            depth, buf = 1, bytearray()
            while i < len(data) and depth:
                c = data[i : i + 1]
                i += 1
                if c == b"\\":
                    octal = re.match(rb"[0-7]{1,3}", data[i : i + 3])
                    if octal:
                        buf.append(int(octal[0], 8) % 256)
                        i += len(octal[0])
                        continue
                    c = data[i : i + 1]
                    i += 1
                    if c in (b"\r", b"\n"):
                        i += int(c == b"\r" and data[i : i + 1] == b"\n")
                        continue
                    c = {
                        b"n": b"\n",
                        b"r": b"\r",
                        b"t": b"\t",
                        b"b": b"\b",
                        b"f": b"\f",
                    }.get(c, c)
                else:
                    depth += (c == b"(") - (c == b")")
                if depth:
                    buf.extend(c)
            yield bytes(buf)
        elif t.startswith(b"<") and t != b"<<":
            h = b"".join(t[1:-1].split())
            yield bytes.fromhex((h + b"0" * (len(h) % 2)).decode())
        elif re.fullmatch(rb"[+-]?(?:\d+\.?\d*|\.\d+)", t):
            ref = REF.match(data, m.start())
            if ref:
                yield (int(t),)
                i = ref.end()
            else:
                yield float(t) if b"." in t else int(t)
        else:
            yield t.decode("latin1")


def values(stream):
    for t in stream:
        if t in ("]", ">>"):
            return
        if t in ("[", "<<"):
            a = list(values(stream))
            yield a if t == "[" else dict(zip(a[::2], a[1::2]))
        else:
            yield t


def pdf_lines(stream, maps):
    x = y = ox = oy = leading = 0
    sx = sy = 1
    size, font, stack, spans = 12, "", [], []
    ctm = (1, 0, 0, 1, 0, 0)
    saved = []

    def point(x, y):
        a, b, c, d, e, f = ctm
        return a * x + c * y + e, b * x + d * y + f

    for op in values(pdf_tokens(stream)):
        if not isinstance(op, str) or op.startswith("/"):
            stack.append(op)
            continue
        args, stack = stack, []
        if op == "q":
            saved.append(ctm)
        elif op == "Q" and saved:
            ctm = saved.pop()
        elif op == "cm" and len(args) >= 6:
            a, b, c, d, e, f = args[-6:]
            A, B, C, D, _, _ = ctm
            ctm = (
                a * A + b * C,
                a * B + b * D,
                c * A + d * C,
                c * B + d * D,
                *point(e, f),
            )
        elif op == "BT":
            x = y = ox = oy = 0
            sx = sy = 1
        elif op == "Tf":
            font, size = args[-2:]
        elif op == "Tm":
            sx, sy = args[-6], args[-3]
            x, y = ox, oy = args[-2:]
        elif op in ("Td", "TD"):
            if op == "TD":
                leading = -args[-1]
            x = ox = ox + sx * args[-2]
            y = oy = oy + sy * args[-1]
        elif op == "TL":
            leading = args[-1]
        elif op in ("T*", "'", '"', "Tj", "TJ"):
            if op in ("T*", "'", '"'):
                x = ox
                y = oy = oy - sy * leading
            if op == "T*":
                continue
            cmap = maps.get(font, {})

            def decode(raw):
                if not cmap:
                    return pdfstr(raw)
                n = len(next(iter(cmap)))
                return "".join(
                    cmap.get(raw[i : i + n], "�") for i in range(0, len(raw), n)
                )

            s = "".join(
                decode(v) if isinstance(v, bytes) else (" " if v < -120 else "")
                for v in (args[-1] if op == "TJ" else [args[-1]])
            )
            width = sx * size * sum(1 if ord(c) > 255 else 0.5 for c in s)
            X, Y = point(x, y)
            if s.strip():
                spans.append(
                    (X, Y, s, abs(point(x + width, y)[0] - X), abs(sy * size * ctm[3]))
                )
            x += width
    return spans


def ordered(spans, width):
    rows = sorted(spans, key=lambda s: (-round(s[1], 1), s[0]))
    left = [s for s in rows if s[0] < width * 0.45 and s[0] + s[3] <= width * 0.54]
    right = [s for s in rows if s[0] >= width * 0.48]
    if min(len(left), len(right)) >= 2 and max(
        min(s[1] for s in col) for col in (left, right)
    ) <= min(max(s[1] for s in col) for col in (left, right)):
        top = max(s[1] for s in right)
        return (
            [s for s in rows if s[1] > top]
            + [s for s in left if s[1] <= top]
            + [s for s in right]
            + [s for s in rows if s not in left + right and s[1] <= top]
        ), True
    return rows, False


def cmap_for(data):
    out = {}
    for kind, block in re.findall(rb"beginbf(char|range)(.*?)endbf\1", data, re.S):
        entries = values(pdf_tokens(block))
        for first in entries:
            last = first if kind == b"char" else next(entries)
            dest = next(entries)
            start = int.from_bytes(first, "big")
            count = min(65536, int.from_bytes(last, "big") - start + 1)
            for j in range(count):
                key = (start + j).to_bytes(len(first), "big")
                if isinstance(dest, list):
                    value = dest[j]
                else:
                    value = (int.from_bytes(dest, "big") + j).to_bytes(len(dest), "big")
                out[key] = value.decode("utf-16-be", "replace")
    return out


def parse_pdf(data, path, stdlib):
    if b"%PDF-" not in data[:1024] or b"%%EOF" not in data[-2048:]:
        raise ValueError("truncated_pdf")
    objects, streams, issues = {}, {}, []

    def resolve(obj):
        return objects.get(obj[0]) if isinstance(obj, tuple) else obj

    def dictionary(ref):
        obj = resolve(ref)
        return obj if isinstance(obj, dict) else {}

    def numbers(ref):
        seq = resolve(ref)
        if not isinstance(seq, list):
            return []
        try:
            vals = [float(resolve(v)) for v in seq]
            return (
                [int(v) if v.is_integer() else v for v in vals]
                if all(map(math.isfinite, vals))
                else []
            )
        except (TypeError, ValueError, OverflowError):
            return []

    # Pass one resolves length references even when objects follow streams.
    for number, length in re.findall(rb"(\d+)\s+\d+\s+obj\s+(\d+)\s+endobj", data):
        objects[int(number)] = int(length)
    key = empty_pdf_key(data)
    for m in re.finditer(rb"(?s)(\d+)\s+\d+\s+obj\b(.*?)endobj", data):
        num = int(m[1])
        parts = re.split(rb"\bstream\r?\n|\bstream\r", m[2], 1)
        obj = next(values(pdf_tokens(parts[0])), None)
        objects[num] = obj
        if len(parts) > 1:
            raw = parts[1].rsplit(b"endstream", 1)[0]
            length = resolve(dictionary(obj).get("/Length"))
            if isinstance(length, int):
                raw = parts[1][:length]
            if key:
                gen = int(m[0].split()[1])
                objkey = md5(
                    key + num.to_bytes(3, "little") + gen.to_bytes(2, "little")
                )
                raw = rc4(objkey[: min(len(key) + 5, 16)], raw)
            filters = obj.get("/Filter") or [] if isinstance(obj, dict) else []
            if isinstance(filters, str):
                filters = [filters]
            if isinstance(obj, dict) and obj.get("/Subtype") == "/Image":
                continue
            try:
                for filt in filters:
                    if filt in ("/ASCII85Decode", "/A85"):
                        raw = raw.strip()
                        if raw.endswith(b"~>") and not raw.startswith(b"<~"):
                            raw = b"<~" + raw
                        raw = base64.a85decode(raw, adobe=True)
                    elif filt in ("/ASCIIHexDecode", "/AHx"):
                        h = b"".join(raw.strip().rstrip(b">").split())
                        raw = bytes.fromhex((h + b"0" * (len(h) % 2)).decode())
                    elif filt in ("/FlateDecode", "/Fl"):
                        raw = zlib.decompress(raw)
                    else:
                        raise ValueError("unsupported PDF filter")
            except (ValueError, zlib.error):
                issues.append("stream_decode_error")
                continue
            streams[num] = raw
            if isinstance(obj, dict) and obj.get("/Type") == "/ObjStm":
                try:
                    first = int(obj["/First"])
                    idx = list(map(int, raw[:first].split()))
                    if not 0 < first < len(raw) or not idx or len(idx) % 2:
                        raise ValueError("invalid index")
                    for k, off in zip(idx[::2], idx[1::2]):
                        if not 0 <= off < len(raw) - first:
                            raise ValueError("invalid offset")
                        objects[k] = next(values(pdf_tokens(raw[first + off :])))
                except (
                    KeyError,
                    ValueError,
                    TypeError,
                    OverflowError,
                    StopIteration,
                    RecursionError,
                ):
                    issues.append("invalid_object_stream")
    meta, marks, pages, columns = {}, [], [], []
    tree, seen = [], set()

    def descend(node, inherited):
        d = resolve(node)
        if not isinstance(d, dict) or id(d) in seen:
            return
        seen.add(id(d))
        params = {
            **inherited,
            **{k: d[k] for k in ["/MediaBox", "/Resources", "/Rotate"] if k in d},
        }
        if d.get("/Type") == "/Page":
            tree.append({**params, **d})
        for child in resolve(d.get("/Kids")) or []:
            descend(child, params)

    for d in objects.values():
        if isinstance(d, dict) and d.get("/Type") == "/Catalog":
            descend(d.get("/Pages"), {})
    if not tree:
        tree = [
            d
            for d in objects.values()
            if isinstance(d, dict) and d.get("/Type") == "/Page"
        ]
        issues.append("page_order_unverified")
    if not tree:
        raise ValueError("no_page_tree")
    has_content = False
    for p, d in enumerate(tree, 1):
        media = numbers(d.get("/MediaBox"))
        if len(media) != 4:
            media = [0, 0, 612, 792]
        contents = d.get("/Contents")
        refs = resolve(contents) if isinstance(resolve(contents), list) else [contents]
        spans, maps = [], {}
        resources = dictionary(d.get("/Resources"))
        for name, ref in dictionary(resources.get("/Font")).items():
            font = dictionary(ref)
            to = font.get("/ToUnicode")
            if isinstance(to, tuple):
                try:
                    maps[name] = cmap_for(streams[to[0]])
                except Exception:
                    issues.append("unsupported_cmap")
            elif font.get("/Subtype") == "/Type0":
                issues.append("missing_cmap")
        for ref in refs:
            if isinstance(ref, tuple):
                try:
                    has_content |= bool(streams[ref[0]].strip())
                    spans.extend(pdf_lines(streams[ref[0]], maps))
                except Exception:
                    issues.append("unsupported_page_stream")
        rows, two = ordered(spans, media[2] - media[0])
        if two:
            columns.append(p)
        pages.append("\n".join(s[2] for s in rows))
        for ref in resolve(d.get("/Annots")) or []:
            rect = numbers(dictionary(ref).get("/Rect"))
            if len(rect) == 4:
                x, y, u, v = rect
                marks.append({"rect": [min(x, u), min(y, v), max(x, u), max(y, v)]})
    backend = "stdlib"
    return dict(
        text="\f".join(pages),
        annotations=marks,
        metadata=meta,
        issues=sorted(set(issues)),
        two_column_pages=columns,
        backend=backend,
        empty_pages=[i for i, s in enumerate(pages, 1) if not s.strip()],
    )


PDF_BACKENDS = {
    "fitz": """import fitz
doc=fitz.open(p)
if doc.needs_pass and not doc.authenticate(''): raise ValueError('locked')
pages=[x.get_text('text') for x in doc]""",
    "pdftotext": None,
    "pypdf": """from pypdf import PdfReader
doc=PdfReader(p)
if doc.is_encrypted and not doc.decrypt(''): raise ValueError('locked')
pages=[x.extract_text() or '' for x in doc.pages]""",
    "pdfminer": "from pdfminer.high_level import extract_text\npages=extract_text(p).split('\\f')",
    "pdfplumber": "import pdfplumber\npages=[x.extract_text() or '' for x in pdfplumber.open(p,password='').pages]",
}


BAD_GLYPH = re.compile(r"�|\(cid:\d+\)")
UNSAFE_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f]")
MIN_READABLE = 20


def clean(s):
    return any(c.isalnum() for c in s) and not (
        BAD_GLYPH.search(s) or UNSAFE_CONTROL.search(s)
    )


def extract_pdf(path, stdlib_only=False):
    path = Path(path).resolve()
    raw = path.read_bytes()
    locked = bool(re.search(rb"/Encrypt\s+(?:\d+\s+\d+\s+R\b|<<)", raw))
    images = len(re.findall(rb"/Subtype\s*/Image\b", raw))
    issues = []
    attempts = []
    text = ""
    engine = "none"
    base = {}
    best_fallback = None

    def consider(out, name):
        nonlocal text, engine, best_fallback
        if clean(out):
            text, engine = out, name
            return True
        readable, lost = BAD_GLYPH.subn("", out)
        count = sum(c.isalnum() for c in readable)
        if count >= MIN_READABLE and lost * 10 < count + lost:
            score = (count, -lost)
            if best_fallback is None or score > best_fallback[0]:
                best_fallback = score, name, UNSAFE_CONTROL.sub("", out)
        return False

    if b"%%EOF" not in raw[-2048:] or b"%PDF-" not in raw[:1024]:
        issues.append("truncated_pdf")
    else:
        if not stdlib_only:
            for name, script in PDF_BACKENDS.items():
                cmd = ["pdftotext", "-enc", "UTF-8", str(path), "-"]
                if script:
                    cmd = [
                        sys.executable,
                        "-B",
                        "-c",
                        "import sys\np=sys.argv[1]\n"
                        + script
                        + "\nsys.stdout.buffer.write('\\f'.join(pages).encode())",
                        str(path),
                    ]
                attempts.append(name)
                try:
                    out = subprocess.run(
                        cmd, capture_output=True, check=True, timeout=30
                    ).stdout.decode("utf8", errors="replace")
                    if consider(out, name):
                        break
                except (subprocess.SubprocessError, OSError):
                    pass
        try:
            base = parse_pdf(raw, path, True)
            if not text:
                issues.extend(base["issues"])
            if not text:
                attempts.append("stdlib")
                consider(base["text"], "stdlib")
        except Exception as exc:
            if not text:
                issues.append("stdlib:" + str(exc)[:120])
    status = "ok"
    if not text and best_fallback:
        _, engine, text = best_fallback
        issues.append("partial_glyph_loss")
    elif not text and (locked or "truncated_pdf" in issues or not images):
        status = "corrupt_or_encrypted"
    elif images and sum(c.isalnum() for c in text) < min(
        MIN_READABLE, max(8, images * 3)
    ):
        status = "unextractable_scan_layer"
    # Stream exporters terminate pages. Page-list backends only join them.
    if engine in ("pdftotext", "pdfminer"):
        text = text.rstrip("\r\n \t")
        n = text.count("\f") + 1
        real_blank = (
            n in (base.get("empty_pages") or []) and n == base["text"].count("\f") + 1
        )
        if not real_blank:
            text = text.removesuffix("\f")
    pages = (
        [(i, p.splitlines()) for i, p in enumerate(text.split("\f"), 1)]
        if status == "ok"
        else []
    )
    meta = base.get("metadata") or {}
    if status == "ok" and any(not any(s.strip() for s in ls) for _, ls in pages):
        issues.append("empty_pdf_page")
    return dict(
        pages=pages,
        metadata=meta,
        status=status,
        extractor=engine,
        issues=issues,
        encrypted=locked,
        attempts=attempts,
        two_column_pages=base.get("two_column_pages") or [],
        annotations=base.get("annotations") or [],
    )


def contract(case):
    fallback = load(ROOT / "schemas/result_fallback.schema.json")
    return discover_output_contract(case, fallback_schema=fallback)


RULES = load(ROOT / "config/db_dialects_and_merge_rules.yaml")
TAX = load(ROOT / "config/screening_and_audit_taxonomy.yaml")
BODY_HEADING = re.compile(
    r"^(?:\d+(?:\.\d+)*\.?\s+)?(?:Methods?|Results?|Discussion|Conclusions?|Introduction|Appendix|Appendices|Supplement(?:ary)?|Acknowledgements?|Data availability|附录|补充材料|结果|方法|讨论|致谢)(?:\b|[一二三四A-Z]|$)",
    re.I,
)
ABSTRACT_LABEL = re.compile(r"^(?:Abstract\b|摘要)", re.I)


def leaves_references(title, line):
    return bool(
        BODY_HEADING.match(title)
        and len(line) <= 80
        and not re.search(
            r"[。.:：]$|https?://|doi\b|10\.\d{4,}/|(?:19|20)\d\d|press|publisher|et al|pp?\.|\d+[-–:]\d+|出版社|期刊",
            line,
            re.I,
        )
    )


def chunks(text, aid, ext=""):
    if ext.lower() in (".json", ".yaml", ".yml"):
        yield dict(anchor=aid + ":p1:l1", text=text, in_references=False, asset_id=aid)
        return
    refs = abstract = False
    fence = ""
    buf = []
    start = 1
    for i, line in enumerate(text.splitlines() + [None], 1):
        t = (line or "").strip(" #*\t")
        ref = not fence and re.fullmatch(
            r"(?:\d+(?:\.\d+)*\.?\s+)?(?:References?|Reference List|Cited References?|Literature Cited|Bibliography|Works Cited|参考文献(?:列表)?|引用文献)(?:\s*\([^)]{1,24}\))?\s*[:：]?",
            t,
            re.I,
        )
        head = (
            "|" not in t
            and not fence
            and leaves_references(t, line or "")
            and not (abstract and re.match(r"\w+[:：]", t))
        )
        if (
            line is None
            or ref
            or head
            or (len(buf) >= 50 and not fence and "|" not in t)
        ):
            if any(buf):
                yield dict(
                    anchor=f"{aid}:p1:l{start}",
                    text="\n".join(buf),
                    in_references=refs,
                    asset_id=aid,
                )
            buf = []
            start = i
        if ref:
            refs = True
            abstract = False
        if head:
            refs = abstract = False
        if ABSTRACT_LABEL.match(t):
            abstract = True
        if t.startswith(("~~~", chr(96) * 3)) and (not fence or fence == t[:3]):
            fence = "" if fence else t[:3]
        if line is not None:
            buf.append(line)


def strings(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k not in (
                *TAX["skip"],
                "raw_task",
                "id",
                "sources",
                "quote",
                "uncertainty",
                "raw",
                "anchor",
                "anchors",
                "evidence_anchor",
            ) and not k.endswith("_quote"):
                yield from strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from strings(v)
    elif isinstance(obj, str):
        yield obj


def overclaim_scan(obj):
    hits = []
    for s in strings(obj):
        for clause in re.split(
            r"[。；;!\n！？]|(?<!\d)(?<!\bFig)(?<!\bvs)(?<!\bal)\.(?!\d)(?=\s|$)|但|然而|不过|\b(?:but|however|yet)\b",
            s,
            flags=re.I,
        ):
            for m in re.finditer(TAX["overclaim"], clause, re.I):
                prefix = clause[: m.start()]
                if not re.search(TAX["negation"], prefix, re.I) and not re.search(
                    r"提醒.{0,3}(?:不|未|≠|非)", m.group()
                ):
                    hits.append(m.group())
        hits.extend(overclaim_guard(s))
    return hits


def inventory(w):
    inv = load(w / "search_inventory.json")
    i, o = map(absolute, (inv["input"], inv["output"]))
    separate(w, i, o)
    _batch_roots.update([w, i, o])
    require(inv["work"] == str(w), "work mismatch")
    require(
        sha(w / "search_inventory.json")
        == load(w / "snapshot_manifest.json")["inventory_sha256"],
        "inventory drift",
    )
    chunks_path = w / inv.get("chunks_file", CHUNKS_FILE)
    if not chunks_path.exists() and (w / LEGACY_CHUNKS_FILE).exists():
        chunks_path = w / LEGACY_CHUNKS_FILE
    require(sha(chunks_path) == inv["chunks_sha256"], "chunks drift")
    return inv


def evidence(w):
    return {
        r["anchor"]: r
        for r in load_chunks(w)
        if not r["in_references"]
    }


def check_io(a, inv):
    require(
        absolute(a.output) == Path(inv["output"])
        and absolute(a.case) == Path(inv["case_path"])
        and sha(a.case) == inv["case_sha256"],
        "case/output drift",
    )


def check_schema(v, name, acc=None):
    schema = load(ROOT / "schemas" / (name + ".schema.json"))
    if acc is not None:
        validate_against_contract(v, schema, accumulator=acc)
        return
    errors = validate_against_contract(v, schema)
    require(not errors, str(errors[:8]))


def many(x):
    return x if isinstance(x, list) else [x] if x is not None and x != "" else []


def scalar(x):
    if isinstance(x, list):
        return scalar(x[0]) if x else ""
    return str(x).strip() if isinstance(x, (str, float, int)) else ""


def execute(main):
    try:
        main()
    except AccumulatedValidationError as e:
        acc = e.accumulator
        payload = acc.to_dict()
        payload["blocking_issues"] = acc.blocking_issues(25)
        if "--work" in sys.argv:
            try:
                w = absolute(sys.argv[sys.argv.index("--work") + 1])
                if (w / "search_inventory.json").exists() and load(w / "search_inventory.json")["work"] == str(w):
                    write(w / (Path(sys.argv[0]).stem + "_issues.json"), payload)
            except Exception:
                pass
        print(acc.to_bounded_text(3000), file=sys.stderr)
        sys.exit(2)
    except Exception as e:
        msg = str(e)[:390]
        if "--work" in sys.argv:
            try:
                w = absolute(sys.argv[sys.argv.index("--work") + 1])
                if (w / "search_inventory.json").exists() and load(w / "search_inventory.json")["work"] == str(w):
                    write(
                        w / (Path(sys.argv[0]).stem + "_issues.json"),
                        dict(blocking_issues=[msg]),
                    )
            except Exception:
                pass
        print("BLOCKED", msg, file=sys.stderr)
        sys.exit(2)


TraceLogger = trace


def bib_entries(text, issues):
    macros = {}
    pat = re.compile(r"(?im)(?:^[ \t]*|(?<=[})])[ \t]*)@([\w-]+)\s*([({])")
    markers = list(pat.finditer(text))
    for n, m in enumerate(markers):
        kind = m[1].lower()
        if kind in ("preamble", "comment"):
            continue
        t = text[
            m.end() : markers[n + 1].start() if n + 1 < len(markers) else len(text)
        ].strip()
        close = "}" if m[2] == "{" else ")"
        try:
            rec = {"type": kind}
            if kind != "string":
                rec["bibkey"], t = t.split(",", 1)
            while True:
                t = t.lstrip(" \t\r\n,")
                if t.startswith(close):
                    break
                key = re.match(r"([A-Za-z0-9_.:/-]+)\s*=\s*", t)
                field = key[1].lower()
                t = t[key.end() :]
                parts = []
                while True:
                    t = t.lstrip()
                    if t[0] in '{"':
                        end = "}" if t[0] == "{" else '"'
                        depth = 0
                        j = 1
                        while j < len(t):
                            c = t[j]
                            if c == "\\":
                                j += 2
                                continue
                            if depth == 0 and c == end:
                                break
                            depth += (c == "{") - (c == "}")
                            j += 1
                        require(j < len(t), "unterminated")
                        parts.append(t[1:j])
                        t = t[j + 1 :]
                    else:
                        bare = re.match(r"[^,\s#})]+", t)[0]
                        parts.append(macros.get(bare.lower(), bare))
                        t = t[len(bare) :]
                    t = t.lstrip()
                    if not t.startswith("#"):
                        break
                    t = t[1:]
                rec[field] = "".join(parts)
            if kind == "string":
                macros.update({k: v for k, v in rec.items() if k != "type"})
                continue
            if "file" in rec:
                rec["file_paths"] = [
                    s.strip().strip(":").removesuffix(":PDF")
                    for s in rec["file"].split(";")
                ]
            yield rec
        except (ValueError, TypeError, IndexError, AttributeError):
            issues.append("bib_entry_malformed")
            yield {"_corrupt": t}


def ris_entries(text):
    rec = {}
    last = ""
    for line in text.splitlines() + ["ER  -"]:
        m = re.match(r"^([A-Z0-9]{2})\s*-\s*(.*)", line)
        if not m:
            if last:
                rec[last][-1] += "\n" + line
            continue
        if m[1] in ("TY", "ER") and rec:
            yield rec
            rec = {}
            last = ""
        if m[1] != "ER":
            last = m[1]
            rec.setdefault(last, []).append(m[2])


def nbib_entries(text):
    blocks = re.split(r"(?m)^\s*\n(?=\s*(?:PMID|OWN|TI)\s*-)", text.strip())
    for blk in blocks:
        if not blk.strip():
            continue
        raw = {}
        last = ""
        for line in blk.splitlines():
            m = re.match(r"^([A-Z]{2,4})\s*-\s*(.*)", line)
            if m:
                last = m[1].strip()
                raw.setdefault(last, []).append(m[2].strip())
            elif last and (line.startswith("      ") or line.startswith("\t")):
                raw[last][-1] = (raw[last][-1] + " " + line.strip()).strip()
        if not raw:
            continue
        rec = dict(raw)
        rec["source_db"] = "pubmed"
        if "PMID" in raw:
            rec["pmid"] = raw["PMID"][0]
        if "TI" in raw:
            rec["title"] = " ".join(raw["TI"])
        if "AB" in raw:
            rec["abstract"] = " ".join(raw["AB"])
        if raw.get("FAU") or raw.get("AU"):
            rec["authors"] = raw.get("FAU") or raw.get("AU")
        if raw.get("JT") or raw.get("TA"):
            rec["journal"] = (raw.get("JT") or raw.get("TA"))[0]
        if raw.get("DP"):
            rec["published_date"] = raw["DP"][0]
        for ik in ("EDAT", "CRDT", "DCOM", "LR"):
            if raw.get(ik):
                rec["indexed_date"] = raw[ik][0].split()[0]
                break
        if raw.get("PMC"):
            rec["pmcid"] = raw["PMC"][0]
        for aid in raw.get("AID", []):
            if "[doi]" in aid.lower():
                rec["doi"] = aid.split("[")[0].strip()
                break
        if raw.get("VI"):
            rec["volume"] = raw["VI"][0]
        if raw.get("IP"):
            rec["issue"] = raw["IP"][0]
        if raw.get("PG"):
            rec["pages"] = raw["PG"][0]
        if raw.get("PT"):
            rec["pubTypeList"] = raw["PT"]
        if raw.get("OT") or raw.get("MH"):
            rec["keywords"] = (raw.get("OT") or []) + (raw.get("MH") or [])
        yield rec


def _xml_text(elem):
    return " ".join("".join(elem.itertext()).split()) if elem is not None else ""


def _xml_first(parent, *paths):
    if parent is None:
        return None
    for path in paths:
        el = parent.find(path)
        if el is not None:
            return el
    return None


def _xml_date(elem):
    if elem is None:
        return ""
    y = _xml_text(elem.find("Year")) or _xml_text(elem.find("year"))
    m = _xml_text(elem.find("Month")) or _xml_text(elem.find("month"))
    d = _xml_text(elem.find("Day")) or _xml_text(elem.find("day"))
    if y:
        months = dict(jan="01", feb="02", mar="03", apr="04", may="05", jun="06",
                      jul="07", aug="08", sep="09", oct="10", nov="11", dec="12")
        mm = months.get(m.lower()[:3], m.zfill(2) if m.isdigit() else "")
        dd = d.zfill(2) if d.isdigit() else ""
        return "-".join(p for p in (y, mm, dd) if p)
    return _xml_text(elem.find("MedlineDate")) or _xml_text(elem)


def xml_entries(text):
    root = ET.fromstring(text.lstrip())
    for e in root.iter():
        if "}" in e.tag:
            e.tag = e.tag.split("}", 1)[1]
    pm_articles = root.findall(".//PubmedArticle") + root.findall(".//PubmedBookArticle")
    if pm_articles:
        for art in pm_articles:
            cit = _xml_first(art, "MedlineCitation", "BookDocument") if _xml_first(art, "MedlineCitation", "BookDocument") is not None else art
            a_el = _xml_first(cit, "Article") if _xml_first(cit, "Article") is not None else cit
            rec = {"source_db": "pubmed"}
            pmid = _xml_text(cit.find("PMID"))
            if pmid:
                rec["pmid"] = pmid
            title = _xml_text(_xml_first(a_el, "ArticleTitle", "BookTitle"))
            if title:
                rec["title"] = title
            abs_parts = []
            for ab in a_el.findall(".//AbstractText"):
                lbl = (ab.get("Label") or "").strip()
                txt = _xml_text(ab)
                if txt:
                    abs_parts.append((lbl + ": " + txt) if lbl else txt)
            if abs_parts:
                rec["abstract"] = " ".join(abs_parts)
            authors = []
            for au in a_el.findall(".//AuthorList/Author"):
                ln = _xml_text(au.find("LastName"))
                fn = _xml_text(_xml_first(au, "ForeName", "Initials"))
                col = _xml_text(au.find("CollectiveName"))
                if ln and fn:
                    authors.append(f"{ln}, {fn}")
                elif ln or col:
                    authors.append(ln or col)
            if authors:
                rec["authors"] = authors
            j_el = a_el.find("Journal")
            if j_el is not None:
                rec["journal"] = _xml_text(_xml_first(j_el, "Title", "ISOAbbreviation"))
                ji = j_el.find("JournalIssue")
                if ji is not None:
                    rec["volume"] = _xml_text(ji.find("Volume"))
                    rec["issue"] = _xml_text(ji.find("Issue"))
                    pd = _xml_date(ji.find("PubDate"))
                    if pd:
                        rec["published_date"] = pd
            if not rec.get("published_date"):
                pd = _xml_date(a_el.find(".//ArticleDate"))
                if pd:
                    rec["published_date"] = pd
            rec["pages"] = _xml_text(a_el.find(".//Pagination/MedlinePgn"))
            for id_el in art.findall(".//PubmedData/ArticleIdList/ArticleId") + a_el.findall(".//ELocationID[@EIdType]"):
                itype = (id_el.get("IdType") or id_el.get("EIdType") or "").lower()
                ival = _xml_text(id_el)
                if itype == "doi" and ival and not rec.get("doi"):
                    rec["doi"] = ival
                elif itype == "pmc" and ival and not rec.get("pmcid"):
                    rec["pmcid"] = ival
            for status_pref in ("entrez", "pubmed", "medline"):
                h_el = art.find(f".//PubmedData/History/PubMedPubDate[@PubStatus=\"{status_pref}\"]")
                if h_el is not None:
                    rec["indexed_date"] = _xml_date(h_el)
                    break
            if not rec.get("indexed_date"):
                idx_d = _xml_date(_xml_first(cit, "DateCompleted", "DateRevised"))
                if idx_d:
                    rec["indexed_date"] = idx_d
            pts = [_xml_text(pt) for pt in a_el.findall(".//PublicationTypeList/PublicationType") if _xml_text(pt)]
            if pts:
                rec["pubTypeList"] = pts
            kws = [_xml_text(kw) for kw in cit.findall(".//KeywordList/Keyword") if _xml_text(kw)]
            if kws:
                rec["keywords"] = kws
            yield rec
        return
    # Generic / JATS / Crossref / arXiv Atom XML fallback
    nodes = []
    for tag in ("article", "entry", "record", "work", "item"):
        found = root.findall(".//" + tag)
        if found:
            nodes = found
            break
    if not nodes and root.tag.lower() in ("article", "entry", "record", "work", "item"):
        nodes = [root]
    for node in nodes:
        rec = {}
        t = _xml_text(_xml_first(node, ".//article-title", ".//title"))
        if t:
            rec["title"] = t
        ab = _xml_text(_xml_first(node, ".//abstract", ".//summary"))
        if ab:
            rec["abstract"] = ab
        doi_v = _xml_text(_xml_first(node, ".//article-id[@pub-id-type=\"doi\"]", ".//doi"))
        if doi_v:
            rec["doi"] = doi_v
        ax_v = _xml_text(_xml_first(node, ".//article-id[@pub-id-type=\"arxiv\"]", ".//arxiv_id"))
        if ax_v:
            rec["arxiv_id"] = ax_v
        id_txt = _xml_text(node.find("id"))
        if "arxiv.org/" in id_txt.lower():
            rec["arxiv_id"] = id_txt
            rec["source_db"] = "arxiv"
        aus = []
        for c in node.findall(".//contrib[@contrib-type=\"author\"]/name") + node.findall(".//author"):
            sn = _xml_text(c.find("surname"))
            gn = _xml_text(c.find("given-names"))
            nm = f"{sn}, {gn}" if (sn and gn) else (_xml_text(c.find("name")) or _xml_text(c))
            if nm:
                aus.append(nm)
        if aus:
            rec["authors"] = aus
        pd = _xml_text(_xml_first(node, ".//published", ".//pub-date/year"))
        if pd:
            rec["published_date"] = pd
        ud = _xml_text(node.find(".//updated"))
        if ud:
            rec["indexed_date"] = ud
        if rec:
            yield rec


def html_entries(text):
    from html.parser import HTMLParser

    class _HTMLHarvest(HTMLParser):
        def __init__(self):
            super().__init__()
            self.metas = {}
            self.scripts = []
            self.tables = []
            self._in_script = False
            self._script_buf = []
            self._in_table = False
            self._cur_table = []
            self._cur_row = []
            self._in_cell = False
            self._cell_buf = []

        def handle_starttag(self, tag, attrs):
            tg = tag.lower()
            ad = {k.lower(): (v or "") for k, v in attrs}
            if tg == "meta":
                k = (ad.get("name") or ad.get("property") or "").strip().lower()
                v = ad.get("content", "").strip()
                if k and v:
                    self.metas.setdefault(k, []).append(v)
            elif tg == "script" and "ld+json" in ad.get("type", "").lower():
                self._in_script = True
                self._script_buf = []
            elif tg == "table":
                self._in_table = True
                self._cur_table = []
            elif tg == "tr" and self._in_table:
                self._cur_row = []
            elif tg in ("td", "th") and self._in_table:
                self._in_cell = True
                self._cell_buf = []

        def handle_endtag(self, tag):
            tg = tag.lower()
            if tg == "script" and self._in_script:
                self._in_script = False
                self.scripts.append("".join(self._script_buf))
            elif tg in ("td", "th") and self._in_cell:
                self._in_cell = False
                self._cur_row.append(" ".join("".join(self._cell_buf).split()))
            elif tg == "tr" and self._in_table and self._cur_row:
                self._cur_table.append(self._cur_row)
            elif tg == "table" and self._in_table:
                self._in_table = False
                if self._cur_table:
                    self.tables.append(self._cur_table)

        def handle_data(self, data):
            if self._in_script:
                self._script_buf.append(data)
            if self._in_cell:
                self._cell_buf.append(data)

    p = _HTMLHarvest()
    p.feed(text)
    out = []
    for raw_js in p.scripts:
        try:
            obj = json.loads(raw_js)
            items = obj if isinstance(obj, list) else [obj]
            for it in items:
                if isinstance(it, dict) and (it.get("headline") or it.get("name") or it.get("title")):
                    rec = {
                        "title": it.get("headline") or it.get("name") or it.get("title"),
                        "authors": it.get("author"),
                        "published_date": it.get("datePublished"),
                        "indexed_date": it.get("dateModified"),
                        "abstract": it.get("description") or it.get("abstract"),
                    }
                    ident = str(it.get("identifier") or it.get("sameAs") or it.get("url") or "")
                    if "10." in ident:
                        rec["doi"] = ident
                    if it.get("publisher"):
                        rec["source_db"] = "publisher"
                    out.append(rec)
        except ValueError:
            pass
    m = p.metas
    if any(k.startswith(("citation_", "dc.")) for k in m):
        rec = {}
        for dst, keys in (
            ("title", ("citation_title", "dc.title")),
            ("doi", ("citation_doi", "dc.identifier")),
            ("pmid", ("citation_pmid",)),
            ("arxiv_id", ("citation_arxiv_id",)),
            ("journal", ("citation_journal_title", "dc.relation.ispartof")),
            ("published_date", ("citation_publication_date", "citation_date", "dc.date")),
            ("indexed_date", ("citation_online_date", "dc.date.available")),
            ("abstract", ("citation_abstract", "dc.description", "description")),
            ("volume", ("citation_volume",)),
            ("issue", ("citation_issue",)),
        ):
            for k in keys:
                if m.get(k):
                    rec[dst] = m[k][0]
                    break
        if m.get("citation_author") or m.get("dc.creator"):
            rec["authors"] = m.get("citation_author") or m.get("dc.creator")
        if m.get("citation_publisher") or m.get("dc.publisher") or m.get("citation_journal_title") or m.get("citation_doi"):
            if not rec.get("arxiv_id") and not rec.get("pmid"):
                rec["source_db"] = "publisher"
        if rec:
            out.append(rec)
    return out, p.tables


def xlsx(path):
    with zipfile.ZipFile(path) as z:

        def xml(name):
            if name not in z.namelist():
                return ET.Element("empty")
            tree = ET.fromstring(z.read(name))
            for e in tree.iter():
                e.tag = e.tag.split("}")[-1]
            return tree

        shared = ["".join(s.itertext()) for s in xml("xl/sharedStrings.xml").iter("si")]
        styles = xml("xl/styles.xml")
        dates = set(range(14, 23)) | {45, 46, 47}
        for fmt in styles.iter("numFmt"):
            if re.search(
                "[ymdhs]",
                re.sub(r'\[[^\]]*\]|"[^"]*"|\\.', "", fmt.get("formatCode", "")),
                re.I,
            ):
                dates.add(int(fmt.get("numFmtId")))
        ids = [int(f.get("numFmtId", "0")) for f in styles.findall("cellXfs/xf")]
        epoch = (
            datetime.datetime(1904, 1, 1)
            if any(
                e.get("date1904") in ("true", "1")
                for e in xml("xl/workbook.xml").iter("workbookPr")
            )
            else datetime.datetime(1899, 12, 30)
        )
        for sheet in sorted(z.namelist()):
            if not re.fullmatch(r"xl/worksheets/sheet\d+.xml", sheet):
                continue
            rows = []
            for r in xml(sheet).iter("row"):
                row = []
                for c in r.findall("c"):
                    col = 0
                    for a in re.findall("[A-Z]", c.get("r", "")):
                        col = 26 * col + ord(a) - 64
                    require(col <= 16384, "column")
                    row.extend([""] * (col - 1 - len(row)))
                    v = c.findtext("v") or ""
                    k = c.get("t", "n")
                    s = int(c.get("s", "0"))
                    if k == "inlineStr":
                        v = "".join(c.itertext())
                    elif k == "s":
                        v = shared[int(v)] if v else ""
                    elif k == "n" and v and 0 <= s < len(ids) and ids[s] in dates:
                        v = (
                            (epoch + datetime.timedelta(days=float(v)))
                            .date()
                            .isoformat()
                        )
                    row.append(v)
                if row:
                    rows.append(row)
            yield rows


PRIVATE_RAW_KEYS = (
    "file",
    "file_paths",
    "path",
    "local_path",
    "attachment",
    "attachments",
    "abs_path",
    "local_uri",
)


def strip_private_raw_fields(x):
    if isinstance(x, list):
        return [strip_private_raw_fields(v) for v in x]
    if isinstance(x, dict):
        return {
            k: strip_private_raw_fields(v)
            for k, v in x.items()
            if k.lower().replace("-", "_") not in PRIVATE_RAW_KEYS
        }
    return x


sanitize_work_raw = strip_private_raw_fields


def sanitize_compute_inputs(inv):
    return strip_private_raw_fields(
        {
            k: inv[k]
            for k in (
                "records",
                "issues",
                "reference_graph_edges",
                "import_states",
                "databases",
            )
        }
    )


def tokens(s):
    return sum(2 if ord(x) > 127 else 0 for x in s) + math.ceil(
        sum(ord(x) < 128 for x in s) / 3
    )


def rc4(key, data):
    table = list(range(256))
    j = 0
    for i in range(256):
        j = (j + table[i] + key[i % len(key)]) % 256
        table[i], table[j] = table[j], table[i]
    out = bytearray()
    i = j = 0
    for c in data:
        i = (i + 1) % 256
        j = (j + table[i]) % 256
        table[i], table[j] = table[j], table[i]
        out.append(c ^ table[(table[i] + table[j]) % 256])
    return bytes(out)


PDF_PAD = bytes.fromhex(
    "28bf4e5e4e758a4164004e56fffa01082e2e00b6d0683e802f0ca9fe6453697a"
)


def md5(b):
    return hashlib.md5(b).digest()


def empty_pdf_key(data):
    """Standard RC4 revisions 2 and 3. Only the empty user password is tested."""
    m = re.search(rb"/Encrypt\s+(?:(\d+)\s+\d+\s+R\b|(?=<<))", data)
    if not m:
        return None
    start = (
        re.search(rb"(?<!\d)" + m[1] + rb"\s+\d+\s+obj\b", data).end()
        if m[1]
        else m.end()
    )
    enc = next(values(pdf_tokens(data[start:])))
    rev = enc["/R"]
    require(
        rev in (2, 3) and enc["/Filter"] == "/Standard", "PDF encryption unsupported"
    )
    n = 5 if rev == 2 else int(enc.get("/Length", 40)) // 8
    fid = next(values(pdf_tokens(data[re.search(rb"/ID\s*(?=\[)", data).end() :])))[0]
    h = md5(
        PDF_PAD + enc["/O"] + int(enc["/P"]).to_bytes(4, "little", signed=True) + fid
    )
    if rev == 3:
        for _ in range(50):
            h = md5(h[:n])
    key = h[:n]
    check = rc4(key, PDF_PAD if rev == 2 else md5(PDF_PAD + fid))
    if rev == 3:
        for i in range(1, 20):
            check = rc4(bytes(x ^ i for x in key), check)
    require(check == enc["/U"][: len(check)], "PDF requires password")
    return key
