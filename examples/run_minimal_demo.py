from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from common import *


class Demo:
    def __init__(self, root, stdlib=False):
        self.root = Path(root)
        self.i = self.root / "input"
        self.w = self.root / "work"
        self.o = self.root / "output"
        self.stdlib = stdlib
        shutil.copytree(ROOT / "examples/minimal_case", self.i)
        self.data = load(ROOT / "examples/minimal_case_replay.json")
        self.plan = self.data["search_plan"]
        self.payload = self.data["screening_payload"]

    def run(self, tool, *args, code=0):
        cmd = [
            sys.executable,
            "-B",
            str(ROOT / "scripts" / (tool + ".py")),
            "--work",
            str(self.w),
        ]
        if self.stdlib:
            cmd += ["--stdlib-only"]
        r = subprocess.run(
            cmd + list(map(str, args)), capture_output=True, text=True, timeout=90
        )
        require(
            r.returncode == code and not (code == 0 and r.stderr),
            tool + " " + r.stdout[:180] + r.stderr[:190],
        )
        return r.stdout

    def start(self):
        self.run(
            "search_inventory",
            "--input",
            self.i,
            "--case",
            self.i / "case.json",
            "--output",
            self.o,
        )
        self.run("inspect_sources", "--list")

    def lock(self, code=0):
        write(self.w / "search_plan.json", self.plan)
        self.run(
            "query_and_dialect_auditor",
            "--plan",
            self.w / "search_plan.json",
            code=code,
        )

    def merge(self):
        self.run("federated_dedup_and_merge")
        self.run("federated_dedup_and_merge", "--rollback-verify")

    def screen(self, code=0):
        write(self.w / "screening_payload.json", self.payload)
        self.run(
            "screening_and_evidence_reconciler",
            "--payload",
            self.w / "screening_payload.json",
            code=code,
        )

    def compile(self, *args, code=0):
        write(self.w / "draft.md", self.data["draft"])
        self.run(
            "contract_compiler",
            "--case",
            self.i / "case.json",
            "--output",
            self.o,
            "--append-missing-claims",
            *args,
            code=code
        )

    def audit(self, code=0):
        return self.run(
            "consistency_auditor",
            "--case",
            self.i / "case.json",
            "--output",
            self.o,
            code=code,
        )

    def full(self):
        self.start()
        self.lock()
        self.merge()
        self.screen()
        self.compile()
        self.audit()
        res = load(self.o / "result.json")
        counts = res["conservation_summary"]
        expected = load(ROOT / "examples/sample_outputs/expected_result_example.json")
        require(
            res["status"] == "complete"
            and all(
                counts[k] == v for k, v in expected.items() if not k.startswith("_")
            ),
            "counts",
        )
        require(
            all(load(self.w / "gate_report.json")["gates"].values()), "gate failure"
        )
        fp = (
            subprocess.check_output(
                [sys.executable, "-B", "-I", self.o / "repro_federated_search.py"]
            )
            .decode()
            .strip()
        )
        require(
            fp == load(self.w / "rollback_verification.json")["result_digest"],
            "rollback",
        )
        return dict(
            status=res["status"],
            gates=8,
            replay=fp,
            fingerprint=digest(
                {
                    p.name: sha(p)
                    for p in self.o.iterdir()
                    if p.name != "tool_trace.json"
                }
            ),
        )


def main():
    p = BatchParser()
    p.add_argument("--stdlib-only", action="store_true")
    a = p.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        print(dump(Demo(Path(tmp).resolve(), a.stdlib_only).full()))


if __name__ == "__main__":
    execute(main)
