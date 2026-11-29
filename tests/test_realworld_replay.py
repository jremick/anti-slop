"""Small Git histories exercise the replay machinery without upstream access."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from benchmarks.realworld import runner
from benchmarks.realworld.detectors import all_skipped


def git(root, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.check_output(["git", *args], cwd=root, text=True, env=env).strip()


class ReplayTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)
        source = self.cache / "source"
        source.mkdir()
        git(source, "init", "-q")
        git(source, "config", "user.name", "Fixture")
        git(source, "config", "user.email", "fixture@example.com")
        tests = source / "tests"
        tests.mkdir()
        workflows = source / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("run: python -m unittest discover -s tests\n")
        base = "import unittest\nfrom calc import double\nclass Test(unittest.TestCase):\n    def test_zero(self): self.assertEqual(double(0), 0)\n"

        def commit(label, code, suite):
            (source / "calc.py").write_text(code)
            (tests / "test_calc.py").write_text(suite)
            git(source, "add", ".")
            git(source, "commit", "-qm", label)
            return git(source, "rev-parse", "HEAD")

        parent = commit("existing", "def double(x): return 2 * x\n", base)
        buggy = commit("change", "def double(x): return 3 * x\n", base)
        fix = commit("correct and test", "def double(x): return 2 * x\n",
                     base + "    def test_one(self): self.assertEqual(double(1), 2)\n")
        cmd = ["python", "-m", "unittest", "discover", "-s", "tests"]
        self.case = dict(
            id="py-a-01", kind="buggy", repo_url="https://github.com/pallets/click",
            license="BSD-3-Clause", language="Python", failure_class="boundary",
            parent_sha=parent, buggy_sha=buggy, fix_sha=fix, base_test_cmd=cmd,
            regression_test_cmd=cmd, test_paths=["tests/test_calc.py"], environment="stdlib",
            base_pass=r"Ran 1 test", regression_pass=r"Ran 2 tests", regression_fail=r"AssertionError: 3 != 2",
            ci={"sha": buggy, "url": "https://github.com/pallets/click/actions/runs/1/job/2", "name": "Tests"},
            pr_or_issue_url="https://github.com/pallets/click/pull/1",
            fix_url="https://github.com/pallets/click/pull/2", notes="Runner fixture.",
            causal_sites=[{"path":"calc.py", "start":1, "end":1, "codes":[]}],
        )
        mirror = runner.mirror_path(self.cache, self.case)
        mirror.parent.mkdir(parents=True)
        git(self.cache, "clone", "-q", "--bare", str(source), str(mirror))
        runner.save_json(runner.ci_path(self.cache, self.case), {
            "conclusion": "success", "head_sha": buggy, "html_url": self.case["ci"]["url"],
            "name": "Tests", "workflow_url":"https://github.com/pallets/click/actions/runs/1",
            "workflow_head_sha": buggy, "workflow_conclusion": "success"})
        for number, sha in [(1,buggy),(2,fix)]:
            url = f"https://github.com/pallets/click/pull/{number}"
            runner.save_json(self.cache/"pulls"/"pallets"/"click"/f"{number}.json", {
                "html_url":url,"merged_at":"2026-01-01T00:00:00Z","merge_commit_sha":sha})

    def test_real_three_checkout_replay(self):
        row = runner.run_case(self.case, self.cache, score=True)
        self.assertEqual(row["status"], "verified", row)
        self.assertEqual([s["exit_code"] for s in row["steps"]], [0, 1, 0])
        self.assertEqual(row["classification"], "FN")
        self.assertEqual(len(row["diff_sha256"]), 64)
        self.assertEqual(row["ci_tree"], row["candidate_tree"])
        self.assertEqual(set(row["test_blobs"]), {"tests/test_calc.py"})

    def test_red_must_match_behavior_and_green_must_run_tests(self):
        for field, marker in [("regression_fail", "a different assertion"), ("base_pass", "Ran 99 tests")]:
            with self.subTest(field=field):
                row = runner.run_case({**self.case, field: marker}, self.cache, score=True)
                self.assertEqual(row["status"], "unverified")
                self.assertIsNone(row["classification"])
                self.assertNotIn("detectors", row)

    def test_cannot_score_unrelated_diff_or_ci_tree(self):
        for change in [{"parent_sha": self.case["fix_sha"]},
                       {"ci": {**self.case["ci"], "sha": self.case["parent_sha"]}}]:
            with self.subTest(change=change):
                row = runner.run_case({**self.case, **change}, self.cache, score=True)
                self.assertEqual(row["status"], "unverified")
                self.assertFalse(row["steps"])

    def test_control_needs_both_green_and_incidental_hits_are_not_causal(self):
        control = dict(self.case, kind="control", fix_sha=None, fix_url=None, test_paths=[],
                       regression_test_cmd=None, regression_pass=None, regression_fail=None, causal_sites=[])
        row = runner.run_case(control, self.cache, score=True)
        self.assertEqual(row["status"], "verified", row)
        self.assertEqual([s["phase"] for s in row["steps"]], ["control_parent", "control_head"])
        unrelated = [{"code":"STRUCT-DUPLICATE-BLOCK", "path":"calc.py", "line":1}]
        self.assertEqual(runner.classify(self.case, unrelated), ("FN", []))
        self.assertEqual(runner.classify(control, unrelated)[0], "FP")
        self.assertEqual(runner.classify(control, [])[0], "TN")
        self.case["causal_sites"][0]["codes"] = ["STRUCT-DUPLICATE-BLOCK"]
        self.assertEqual(runner.classify(self.case, unrelated), ("TP", unrelated))

    def test_cache_inside_source_rejected(self):
        with self.assertRaises(ValueError):
            runner.external_cache(runner.ROOT / "accidental-cache")

    def test_scored_revision_checks_gates_and_replay_inputs_but_allows_report_outputs(self):
        root = self.cache / "source"
        (root / "gates").mkdir()
        engine = root / "gates" / "review.py"
        engine.write_text("def rules(): return []\n")
        harness = root / "benchmarks" / "realworld"
        harness.mkdir(parents=True)
        (harness / "runner.py").write_text("# fixture\n")
        git(root, "add", ".")
        git(root, "commit", "-qm", "engine")
        (harness / "example-report.json").write_text("{}")
        self.assertEqual(runner.scored_revision(root), git(root, "rev-parse", "HEAD"))
        engine.write_text("def rules(): return ['changed']\n")
        with self.assertRaisesRegex(runner.ReplayError, "uncommitted"):
            runner.scored_revision(root)
        git(root, "restore", str(engine))
        (harness / "new_adapter.py").write_text("# different import\n")
        with self.assertRaisesRegex(runner.ReplayError, "uncommitted"):
            runner.scored_revision(root)

    def test_skipped_selection_does_not_pass(self):
        self.assertTrue(all_skipped("Ran 1 test in 0.1s\n\nOK (skipped=1)\n"))
        self.assertTrue(all_skipped("1..0\n# pass 0\n# fail 0\n"))
        self.assertFalse(all_skipped("Ran 23 tests in 0.1s\n\nOK (skipped=2)\n"))
        with patch.object(runner, "invoke_test", return_value=(0, "ok 1 - target # SKIP fixture\n"
                              "ok 2 - sibling\n# pass 1\n# skipped 1\n")):
            step = runner.test_step("control", self.cache, ["node","--test"], {},
                                    r"ok \d+ - target", 0)
            self.assertFalse(step["ok"])

    def test_green_matrix_leg_in_failed_workflow_rejected(self):
        path = runner.ci_path(self.cache, self.case)
        proof = json.loads(path.read_text())
        runner.save_json(path, {**proof, "workflow_conclusion": "failure"})
        row = runner.run_case(self.case, self.cache, score=False)
        self.assertEqual(row["status"], "unverified")
        self.assertEqual(row["steps"], [])

    def test_workflow_claim_bound_to_job_and_source_line(self):
        c = self.case
        evidence = {"ci_sha":c["ci"]["sha"], "job_url":c["ci"]["url"], "job_name":"Tests",
                    "workflow":".github/workflows/ci.yml", "job_key":"tests",
                    "command_chain":[{"path":".github/workflows/ci.yml", "line":1,
                                      "literal":"python -m unittest discover -s tests"}]}
        mirror = runner.mirror_path(self.cache, c)
        self.assertEqual(runner.verify_workflow(c, mirror, evidence)["checked_command_lines"], 1)
        evidence["command_chain"][0]["literal"] = "a different command"
        with self.assertRaises(runner.ReplayError):
            runner.verify_workflow(c, mirror, evidence)

    def test_sliced_test_is_identical_on_both_revisions(self):
        self.case["test_slices"] = [{"source":"tests/test_calc.py","destination":"tests/test_copy.py",
                                    "ranges":[[1,3],[5,5]]}]
        self.case["regression_test_cmd"] = [*self.case["base_test_cmd"], "-p", "test_copy.py"]
        self.case["regression_pass"] = r"Ran 1 test"
        row = runner.run_case(self.case, self.cache, score=False)
        self.assertEqual(row["status"], "verified", row)

    def test_unverified_rows_excluded_from_metrics(self):
        rows = [{"status": "unverified", "classification": None},
                {"status": "verified", "classification": "FN"}]
        summary = runner.summarize(rows)
        self.assertEqual(summary["FN"], 1)
        self.assertEqual(summary["unverified"], 1)
        self.assertNotIn("control_false_positive_rate", summary)

    def test_feasibility_summary_counts_each_mutation_outcome(self):
        statuses = ["timeout", "killed", "runtime_error", "timeout", "inconclusive", "invalid"]
        detectors = {"findings": [], "mutation": {"mutants": [{"status": s} for s in statuses]}}
        rows = [{"status": "verified", "classification": "FN", "detectors": detectors}]
        self.assertEqual(runner.summarize(rows)["mutation_outcomes"], {
            "killed": 1, "survived": 0, "runtime_error": 1, "timeout": 2, "inconclusive": 1, "invalid": 1,
        })
