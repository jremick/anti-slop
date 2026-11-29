"""Check published independent endpoints against the archived grader measurements."""

import json
import math
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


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
        suites = {
            "Python EV1": "pilot-evolution-v0.7.0",
            "TypeScript EV2": "pilot-ts-evolution-v0.8.0",
        }
        for label, suite in suites.items():
            with self.subTest(suite=suite):
                table_rows = [row for row in readme.splitlines() if row.startswith(f"| {label} |")]
                self.assertEqual(len(table_rows), 1)
                cells = [cell.strip() for cell in table_rows[0].strip("|").split("|")]
                counts = {arm: [] for arm in ("baseline", "core-rules-v0.2.0", "gated-structural")}
                for line in (ROOT / "results" / suite / "runs.jsonl").read_text().splitlines():
                    run = json.loads(line)
                    functional, = [c for c in run["checks"] if c["id"] == "functional_all_turns"]
                    grader = json.loads((ROOT / functional["evidence"][0]).read_text())
                    metrics = grader["metrics"]
                    killed_enough = 100 * metrics["mutation_killed"] >= 65 * metrics["mutation_total"] > 0
                    counts[run["condition"]].append(functional["status"] == "pass" and killed_enough)
                for values, cell in zip(counts.values(), cells[1:], strict=True):
                    passed, total = sum(values), len(values)
                    low, high = exact_binomial_interval(passed, total)
                    self.assertEqual(cell, f"{passed}/{total} ({low:.2f}%–{high:.2f}%)")
