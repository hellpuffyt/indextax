"""Break indextax on purpose, one fault at a time, and check that the tests notice.

python tools/faults.py [NUMBER]

Fault 10 leaves a temporary server running, which stops by itself within a minute or so because its files are
gone. Fault 12 leaves an empty directory in /tmp.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FAULTS = [
    # what goes wrong, file, original, replacement, test that must fail
    ("an index is never removed", "cli.py", "        if dropped:\n", "        if False:\n", "single_blocker"),
    (
        "variants run on one copy after another, not on identical ones",
        "cli.py",
        'sql("create database variant template base")',
        'sql("alter database base rename to variant")',
        "single_blocker",
    ),
    (
        "no checkpoint before a run",
        "cli.py",
        '"checkpoint; select pg_current_wal_insert_lsn()"',
        '"select pg_current_wal_insert_lsn()"',
        "single_blocker",
    ),
    ("shared blockers are not looked for", "cli.py", "if blockers:", "if False:", "two_indexes"),
    ("partitions are ignored", "cli.py", "and c.relispartition\n)", "and false\n)", "known_answer"),
    ("unique indexes are removed", "cli.py", "when i.indisunique then 'unique'", "", "known_answer"),
    (
        "seeds differ between variants",
        "cli.py",
        "for seed in range(1, self.runs + 1)",
        "for seed in range(len(self.done) * 50 + 1, len(self.done) * 50 + 1 + self.runs)",
        "same_question",
    ),
    (
        "a do-nothing workload gets a report",
        "cli.py",
        "if not any(table",
        "if False and any(table",
        "mistakes",
    ),
    ("connection settings leak in", "postgres.py", 'if not name.startswith("PG")', "", "same_question"),
    (
        "the server keeps running",
        "postgres.py",
        ".exists():\n            s",
        ".exists() * 0:\n            s",
        "stopping",
    ),
    (
        "the data stays on disk",
        "postgres.py",
        "shutil.rmtree(self.data, ignore_errors=True)",
        "pass",
        "missing or text",
    ),
    (
        "the socket directory stays",
        "postgres.py",
        "shutil.rmtree(self.socket, ignore_errors=True)",
        "pass",
        "text",
    ),
    ("visible blockers join the group", "cli.py", "blocked - gain[index]", "blocked", "visible"),
    ("SQL errors are ignored", "postgres.py", "if done.returncode:", "if False:", "mistakes"),
]


def caught(file: str, old: str, new: str, test: str) -> str:
    with tempfile.TemporaryDirectory() as directory:
        for name in ("src", "tests", "examples", "pyproject.toml"):
            source = ROOT / name
            (shutil.copytree if source.is_dir() else shutil.copy)(source, Path(directory, name))
        target = Path(directory, "src", "indextax", file)
        text = target.read_text()
        assert text.count(old) == 1, f"{old!r} is in {file} {text.count(old)} times"
        target.write_text(text.replace(old, new))
        done = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-x", "-k", test, "-p", "no:cacheprovider"],
            cwd=directory,
            env=os.environ | {"PYTHONPATH": str(Path(directory, "src"))},
            capture_output=True,
            text=True,
        )
    return (
        next((line for line in done.stdout.split("\n") if line.startswith("E  ")), "")
        if done.returncode == 1
        else ""
    )


if __name__ == "__main__":
    chosen = [int(sys.argv[1])] if len(sys.argv) > 1 else range(1, len(FAULTS) + 1)
    missed = 0
    for number in chosen:
        name, *fault = FAULTS[number - 1]
        reason = caught(*fault)
        missed += not reason
        print(
            f"{number:2} {'caught' if reason else 'MISSED'}  {name}\n     {reason[1:].strip()[:150]}",
            flush=True,
        )
    sys.exit(bool(missed))
