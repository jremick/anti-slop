"""Check published independent endpoints against the RC regrade and original grader measurements."""

import hashlib
import json
import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.regrade_evolution import ENGINE_FILES


def exact_binomial_interval(successes, n):
    """Invert the binomial tails for a two-sided 95% Clopper-Pearson interval."""
    def cdf_bound(last, probability):
        low, high = 0.0, 1.0
        for _ in range(60):
            p = (low + high) / 2
            cdf = sum(math.comb(n, i) * p**i * (1 - p)**(n - i) for i in range(last + 1))
            if cdf > probability:
                low = p
            else:
                high = p
        return (low + high) / 2

    lower = cdf_bound(successes - 1, 0.975) if successes else 0.0
    upper = cdf_bound(successes, 0.025) if successes < n else 1.0
    return lower * 100, upper * 100


class ReadmeEvidenceTests(unittest.TestCase):
    def test_headline_endpoints_use_raw_mutation_counts_and_exact_intervals(self):
        readme = (ROOT / "README.md").read_text()
        report = json.loads((ROOT / "results/ev-regrade-v1.0.0-rc.1.json").read_text())
        regraded = {row["run_id"]: row for row in report["runs"]}
        self.assertEqual(len(regraded), 72)
        self.assertEqual(len(report["runs"]), len(regraded))
        # The recorded engine is historical after RC.1. While shipping this release,
        # changing its mutation engine or graders requires a fresh replay.
        if (ROOT / "VERSION").read_text().strip() == "1.0.0-rc.1":
            self.assertEqual(set(report["engine_sha256"]), set(ENGINE_FILES))
            for path, digest in report["engine_sha256"].items():
                self.assertEqual(hashlib.sha256((ROOT / path).read_bytes()).hexdigest(), digest)
        expected_ids = set()
        suites = {
            "Python EV1": "pilot-evolution-v0.7.0",
            "TypeScript EV2": "pilot-ts-evolution-v0.8.0",
        }
        arms = ("baseline", "core-rules-v0.2.0", "gated-structural")
        for label, suite in suites.items():
            with self.subTest(suite=suite):
                counts = {engine: {arm: [] for arm in arms} for engine in ("RC.1", "Archived")}
                for line in (ROOT / "results" / suite / "runs.jsonl").read_text().splitlines():
                    run = json.loads(line)
                    run_id = run["run_id"]
                    expected_ids.add(run_id)
                    replay = regraded[run_id]
                    patch = f"results/{suite}/artifacts/{run_id}/stage-4-workspace.diff"
                    self.assertEqual(replay["patch_sha256"], run["artifact_hashes"][patch])
                    functional, = [c for c in run["checks"] if c["id"] == "functional_all_turns"]
                    stage4 = ROOT / functional["evidence"][0]
                    grades = [
                        json.loads(stage4.with_name(f"stage-{i}-grader.json").read_text())
                        for i in range(1, 5)
                    ]
                    archived = grades[-1]["metrics"]
                    functional_passed = all(g["metrics"]["functional_passed"] for g in grades)
                    self.assertEqual(functional["status"] == "pass", archived["functional_passed"])
                    self.assertTrue(functional_passed)
                    self.assertTrue(replay["functional_passed"])
                    self.assertEqual(archived["mutation_total"], replay["total"])
                    outcomes = ("killed", "survived", "timed_out", "runtime_errors", "invalid")
                    self.assertTrue(all(replay[k] >= 0 for k in outcomes))
                    self.assertEqual(replay["total"], sum(replay[k] for k in outcomes))
                    arm = run["condition"]
                    scored = replay["killed"] + replay["survived"]
                    counts["RC.1"][arm].append(
                        functional_passed and replay["functional_passed"]
                        and scored >= 5 and 100 * replay["killed"] >= 65 * scored
                    )
                    counts["Archived"][arm].append(
                        functional_passed
                        and 100 * archived["mutation_killed"] >= 65 * archived["mutation_total"] > 0
                    )
                for engine, arm_counts in counts.items():
                    row, = [r for r in readme.splitlines() if r.startswith(f"| {label} | {engine} |")]
                    cells = [c.strip() for c in row.strip("|").split("|")]
                    for values, cell in zip(arm_counts.values(), cells[2:], strict=True):
                        passed, total = sum(values), len(values)
                        self.assertEqual(total, 12)
                        low, high = exact_binomial_interval(passed, total)
                        self.assertEqual(cell, f"{passed}/{total} ({low:.2f}%–{high:.2f}%)")
        self.assertEqual(set(regraded), expected_ids)
