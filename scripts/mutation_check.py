"""Mutation check: does a test fail when a line of a rule is wrong?

`scripts/mutations.json` is a list of small changes to the source, each one a
plausible mistake: a boundary moved, a cap dropped, a guard removed. For each
change this script edits the file, runs the test suite, and puts the file
back. A change that no test notices is printed as SURVIVED, and the script
ends with exit code 1.

Usage: uv run python scripts/mutation_check.py [word in the name ...]
It takes about 10 seconds for each change.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "src" / "contract_pulse"


def main() -> int:
    changes = json.loads((ROOT / "scripts" / "mutations.json").read_text(encoding="utf-8"))
    words = [word.lower() for word in sys.argv[1:]]
    if words:
        changes = [c for c in changes if all(word in c["name"].lower() for word in words)]
    open_ones = 0
    for change in changes:
        path = SOURCE / change["file"]
        original = path.read_text(encoding="utf-8")
        if original.count(change["old"]) != 1:
            print(f"NOT FOUND: {change['name']}")
            open_ones += 1
            continue
        path.write_text(original.replace(change["old"], change["new"]), encoding="utf-8")
        try:
            run = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider"],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
        finally:
            path.write_text(original, encoding="utf-8")
        if run.returncode == 0:
            print(f"SURVIVED: {change['name']}")
            open_ones += 1
        else:
            failed = [line[7:] for line in run.stdout.splitlines() if line.startswith("FAILED")]
            print(f"killed: {change['name']} <- {failed[0][:70] if failed else 'error'}")
    print(f"{len(changes)} changes, {open_ones} not killed")
    return 1 if open_ones else 0


if __name__ == "__main__":
    raise SystemExit(main())
