"""Run a bounded read-only viewer on regular batch files."""

from common import *


def main():
    p = parser()
    p.add_argument("--timeout", type=int, default=30)
    p.add_argument("--retries", type=int, default=1)
    p.add_argument("cmd", nargs=argparse.REMAINDER)
    a = p.parse_args()
    w = a.work
    inv = inventory(w)
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    require(
        cmd
        and cmd[0] in ("cat", "head", "tail", "wc", "sha256sum", "ls", "pwd", "stat"),
        "read-only viewers only",
    )
    args = []
    files = []
    for s in cmd[1:]:
        if re.fullmatch(r"-[alcnwh]+|-\d+|\d+", s):
            args.append(s)
            continue
        path = absolute(s)
        require(
            any(
                path.is_relative_to(Path(x))
                for x in (inv["input"], inv["work"], inv["output"])
            ),
            "outside batch",
        )
        require(
            path.is_file() or (cmd[0] in ("ls", "stat") and path.is_dir()),
            "invalid file",
        )
        args.append(str(path))
        files.append(path)
    require(files or cmd[0] in ("ls", "pwd"), "no files")
    for attempt in range(min(4, max(1, a.retries + 1))):
        try:
            r = subprocess.run(
                [shutil.which(cmd[0], path=os.defpath), *args],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=min(60, max(1, a.timeout)),
                cwd=w,
            )
            code, out, err = r.returncode, r.stdout, r.stderr
        except subprocess.TimeoutExpired:
            code, out, err = 124, b"", b"timeout"
        if not code:
            break
    stem = "run_" + digest([cmd, now()])[:12]
    write(w / (stem + ".stdout.txt"), out)
    write(w / (stem + ".stderr.txt"), err)
    trace(
        w,
        "tool_runner",
        cmd,
        [digest(out), digest(err)],
        stdout_sha256=digest(out),
        stderr_sha256=digest(err),
        log=stem,
        attempts=attempt + 1,
        return_code=code,
    )
    print(stem, code, out.decode("utf8", "replace")[:2800])
    sys.exit(code)


if __name__ == "__main__":
    execute(main)
