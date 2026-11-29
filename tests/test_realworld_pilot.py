"""Check the recorded pilot against its manifests without downloading upstream code."""
import hashlib
import json
import unittest

from benchmarks.realworld import runner


class PublishedPilotTest(unittest.TestCase):
    def test_records_match_frozen_cases_and_scoring(self):
        cases = {c["id"]: c for c in runner.cases_from(runner.HERE / "cases")}
        self.assertTrue(runner.quota_met(list(cases.values())))
        report = json.loads((runner.HERE / "m1-pilot-report.json").read_text())
        workflows = json.loads((runner.HERE / "ci-workflows.json").read_text())
        rows = report["cases"]
        self.assertEqual([r["id"] for r in rows], sorted(cases))
        current = runner.summarize(rows)
        outcomes = current.pop("mutation_outcomes")
        self.assertEqual(outcomes, {"killed": 15, "survived": 5, "timeout": 2,
                                    "invalid": 0, "inconclusive": 0, "runtime_error": 0})
        self.assertEqual(report["summary"], {
            **current, "recall": current["TP"] / (current["TP"] + current["FN"]),
            "control_false_positive_rate": current["FP"] / (current["FP"] + current["TN"]),
        })
        self.assertTrue(report["quota_met"])
        self.assertEqual(report["mode"], "run")
        self.assertEqual(report["cost_receipt"]["llm_calls"], 0)
        self.assertEqual(report["cost_receipt"]["paid_llm_usd"], 0)
        for row in rows:
            case = cases[row["id"]]
            with self.subTest(case=case["id"]):
                serialized = json.dumps(case, sort_keys=True, separators=(",", ":")).encode()
                self.assertEqual(row["manifest_sha256"], hashlib.sha256(serialized).hexdigest())
                self.assertEqual(row["status"], "verified")
                self.assertEqual(row["candidate_tree"], row["ci_tree"])
                self.assertEqual(row["ci_test_definition"]["checked_command_lines"],
                                 len(workflows[row["id"]]["command_chain"]))
                self.assertEqual(runner.check_ci(case, row["historical_ci"])["conclusion"], "success")
                phases = runner.phases(case)
                self.assertEqual(len(row["steps"]), len(phases))
                for step, (phase, _, argv, _, expected) in zip(row["steps"], phases):
                    self.assertTrue(step["ok"])
                    self.assertTrue(step["matched_output"])
                    self.assertEqual((step["phase"], step["argv"], step["exit_code"]),
                                     (phase, argv, expected))
                classification, causal = runner.classify(case, row["detectors"]["findings"])
                self.assertEqual((row["classification"], row["causal_findings"]), (classification, causal))
                if case["kind"] == "buggy":
                    self.assertEqual(set(row["test_blobs"]), set(case["test_paths"]))
                    self.assertTrue(row["test_sha256"])
