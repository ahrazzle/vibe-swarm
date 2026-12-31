"""Require byte-identical outputs across isolated, optimized and strict-warning runs."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
MODES = (("-I", "-B"), ("-I", "-O", "-B"), ("-I", "-B", "-W", "error"))
SUITES = ("verify_vibe_swarm.py", "mutate_vibe_swarm.py")


def main():
    baseline = {}
    results = []
    for flags in MODES:
        for name in SUITES:
            run = subprocess.run(
                [sys.executable, *flags, HERE / name], cwd=ROOT, capture_output=True, timeout=240
            )
            if run.returncode or run.stderr or not run.stdout:
                sys.stderr.buffer.write(run.stdout + run.stderr)
                raise RuntimeError(f"failed {name} {flags}, rc={run.returncode}")
            if baseline.setdefault(name, run.stdout) != run.stdout:
                raise RuntimeError(f"stdout mismatch for {name} {flags}")
            results.append(
                dict(
                    suite=name,
                    flags=flags,
                    rc=run.returncode,
                    stderr_bytes=len(run.stderr),
                    stdout_bytes=len(run.stdout),
                    stdout_sha256=hashlib.sha256(run.stdout).hexdigest(),
                )
            )
    report = dict(
        python=sys.version.split()[0],
        identical_stdout=True,
        runs=results,
        stdout={k: v.decode() for k, v in baseline.items()},
    )
    temp = ROOT / "R4_PARITY.json.tmp"
    temp.write_text(json.dumps(report, indent=2) + "\n")
    temp.replace(ROOT / "R4_PARITY.json")
    print("PASS 3 modes x 2 suites, identical stdout per suite, empty stderr")


if __name__ == "__main__":
    main()
