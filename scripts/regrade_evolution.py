#!/usr/bin/env python3
"""Replay both EV Stage 4 graders on the frozen workspaces. Writes JSON to stdout."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import platform
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import benchmark

SUITES = ("pilot-evolution-v0.7.0", "pilot-ts-evolution-v0.8.0")
ENGINE_FILES = (
    "benchmarks/evolution.py",
    "benchmarks/graders/grade_ev1.py",
    "benchmarks/graders/grade_ev2.py",
    "gates/mutate.py",
)


def checked_bytes(path: Path, digest: str) -> bytes:
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != digest:
        raise ValueError(f"Checksum mismatch: {path}")
    return content


def grade_run(run: dict) -> dict:
    run_id = run["run_id"]
    case = json.loads((ROOT / "benchmarks/cases" / f'{run["case_id"]}.json').read_text())
    if benchmark.canonical_json_sha256(case) != run["case_revision"]:
        raise ValueError(f"{run_id}: case revision changed")
    grader = benchmark.local_file(ROOT, case["automated_grader"], "EV grader")
    patch = Path(run["output_artifact"]).with_name("stage-4-workspace.diff")
    patch_sha256 = run["artifact_hashes"][patch.as_posix()]
    with tempfile.TemporaryDirectory(prefix="ev-regrade-") as td:
        workspace = Path(td)
        for source in case["evidence_sources"]:
            original = benchmark.local_file(ROOT, source["locator"], "EV fixture")
            destination = workspace / original.relative_to(ROOT)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(checked_bytes(original, source["sha256"]))
        subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-"],
            cwd=workspace, input=checked_bytes(ROOT / patch, patch_sha256), check=True,
        )
        proc = subprocess.run(
            [sys.executable, "-B", str(grader), str(workspace), "--stage", "4"],
            cwd=workspace, text=True, capture_output=True, timeout=240,
        )
        # The grader also returns 1 on ordinary rubric failures.
        if proc.returncode not in (0, 1) or not proc.stdout:
            raise RuntimeError(f"{run_id} grader exited {proc.returncode}: {proc.stderr}")
        metrics = json.loads(proc.stdout)["metrics"]
    if not metrics["mutation_total"]:
        raise ValueError(f"{run_id}: no mutation results")
    return {
        "run_id": run_id,
        "patch_sha256": patch_sha256,
        "functional_passed": metrics["functional_passed"],
        "total": metrics["mutation_total"],
        "killed": metrics["mutation_killed"],
        "survived": metrics["mutation_scored"] - metrics["mutation_killed"],
        "timed_out": metrics["mutation_timed_out"],
        "runtime_errors": metrics["mutation_runtime_errors"],
        "invalid": metrics.get("mutation_invalid", 0),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=3, help="Parallel workspaces (default: 3)")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    records = [
        json.loads(line)
        for suite in SUITES
        for line in (ROOT / "results" / suite / "runs.jsonl").read_text().splitlines()
    ]
    engine = {path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in ENGINE_FILES}
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = list(pool.map(grade_run, sorted(records, key=lambda run: run["run_id"])))
    for path, digest in engine.items():
        checked_bytes(ROOT / path, digest)
    report = {
        "engine_sha256": engine,
        "python": platform.python_version(),
        "node": subprocess.check_output(["node", "--version"], text=True).strip(),
        "runs": results,
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
