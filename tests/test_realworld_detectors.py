"""Exercise the M1 detector adapter on disposable local source, without upstream data."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from benchmarks.realworld.detectors import _mutant_status, _mutation, green_match, invoke_test, measure


class DetectorReplayTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.env = {"PATH": os.defpath, "M1_FIXTURE_VALUE": "4"}
        self.source = self.root / "counter.py"
        self.source.write_text("def bump(x):\n    return x + 1\n")
        (self.root / "unrelated.py").write_text("breakpoint()\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=test", "-c", "user.email=test@example.com",
                 "commit", "-qm", "fixture")
        self.source.write_text("def bump(x):\n    return x + 2\n\ndef debug_hook():\n    breakpoint()\n")
        self.diff = self.git("diff", "HEAD")
        self.base_cmd = [sys.executable, "-c", "import os; from counter import bump; "
                         "assert bump(2) == int(os.environ['M1_FIXTURE_VALUE'])"]

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True)

    def test_exact_diff_and_relative_findings_mutants_are_reversible(self):
        result = measure(self.root, self.diff, self.base_cmd, self.env)
        hits = [(f["detector"], f["path"], f["line"]) for f in result["findings"]
                if f["code"] == "DIFF-DEBUG-LEFTOVER"]
        self.assertCountEqual(hits, [("review", "counter.py", 5), ("hook", "counter.py", 5)])
        self.assertTrue(result["hook_blocked"])
        self.assertNotIn(str(self.root), json.dumps(result))
        mutation = result["mutation"]
        self.assertEqual(mutation["status"], "tested")
        self.assertEqual(len(mutation["mutants"]), 2)
        self.assertEqual({(m["path"], m["line"], m["status"]) for m in mutation["mutants"]},
                         {("counter.py", 2, "killed")})
        self.assertEqual(self.git("diff", "HEAD"), self.diff)

    def test_infrastructure_error_must_not_kill_a_mutant(self):
        missing = [sys.executable, "-c", "import sys; from counter import bump; "
                   "sys.exit(2 if bump(2) != 4 else 0)"]
        result = measure(self.root, self.diff, missing, self.env)["mutation"]
        self.assertEqual({m["status"] for m in result["mutants"]}, {"runtime_error"})
        self.assertEqual(self.git("diff", "HEAD"), self.diff)

    def test_timeout_and_runner_failure_are_not_assertion_kills(self):
        self.assertEqual(_mutant_status(None, "AssertionError", None), "timeout")
        self.assertEqual(_mutant_status(1, "SyntaxError: bad syntax\nFAILED test_1", None), "runtime_error")
        self.assertEqual(_mutant_status(1, "AssertionError: unexpected value", None), "killed")
        self.assertEqual(_mutant_status(1, "E   ModuleNotFoundError: missing\nFAILED test_x.py::test_reply", None), "killed")

    def test_baseline_failure_does_not_look_like_zero_mutation_findings(self):
        result = measure(self.root, self.diff, [sys.executable, "-c", "raise SystemExit(2)"],
                         self.env)["mutation"]
        self.assertEqual(result["status"], "baseline_failed")
        self.assertEqual(result["mutants"], [])

    def test_tap_receipt_cannot_use_a_skipped_row_or_an_empty_plan(self):
        for directive in ("SKIP", "TODO"):
            output = f"ok 1 - target # {directive} pending\nok 2 - sibling\n1..2\n"
            self.assertIsNone(green_match(output, r"^ok 1 - target"))
            self.assertEqual(green_match(output, r"^ok 2 - sibling").group(), "ok 2 - sibling")
        self.assertIsNone(green_match("TAP version 13\n1..0 # SKIP prerequisites\n", "TAP"))
        self.assertIsNone(green_match("ok 1 - target # SKIP pending\n1..1\n", r"1\.\.1"))
        self.assertIsNone(green_match("Ran 0 tests in 0.1s\n\nOK\n", r"^OK"))
        self.assertIsNone(green_match("Ran 2 tests in 0.1s\n\nOK (skipped=1, expected failures=1)\n",
                                      r"^OK"))

    def test_zero_exit_without_baseline_signature_suppresses_mutation(self):
        cmd = [sys.executable, "-c", "print('ok 1 - target # SKIP later\\nok 2 - sibling')"]
        mutation = measure(self.root, self.diff, cmd, self.env, base_pass=r"^ok 1 - target")["mutation"]
        self.assertEqual(mutation["status"], "baseline_unverified")
        self.assertEqual(mutation["mutants"], [])

    def test_real_unittest_skipped_after_mutation_cannot_count_as_survived(self):
        test = self.root / "check_receipt.py"
        test.write_text(
            "import unittest\nfrom counter import bump\n\n"
            "class Receipt(unittest.TestCase):\n"
            "    def test_bump(self):\n"
            "        if bump(2) != 4:\n            self.skipTest('not exercised')\n"
            "        self.assertEqual(bump(2), 4)\n\nunittest.main()\n"
        )
        mutation = measure(self.root, self.diff, [sys.executable, test.name], self.env,
                           base_pass=r"^OK")["mutation"]
        self.assertEqual(mutation["status"], "tested")
        self.assertEqual([m["status"] for m in mutation["mutants"]], ["inconclusive", "inconclusive"])

    def test_diff_without_mutable_sites_skips_mutation_test_execution(self):
        (self.root / "README.md").write_text("Release notes\n")
        self.git("add", "README.md")
        result = measure(self.root, self.git("diff", "--cached"), ["missing-program"], self.env)
        self.assertEqual(result["mutation"]["status"], "no_sites")
        self.assertEqual(result["mutation"]["mutants"], [])
        self.assertEqual(result["findings"], [])

    def test_wall_deadline_preserves_output_and_terminates_the_command(self):
        command = [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(5)"]
        code, output = invoke_test(self.root, command, self.env, timeout=0.5)
        self.assertIsNone(code)
        self.assertIn("started", output)

    def test_symlink_target_is_never_mutated(self):
        with tempfile.TemporaryDirectory() as external:
            outside = Path(external) / "actual.py"
            before = self.source.read_bytes()
            outside.write_bytes(before)
            self.source.unlink()
            self.source.symlink_to(outside)
            with self.assertRaises(ValueError):
                measure(self.root, self.diff, self.base_cmd, self.env)
            self.assertEqual(outside.read_bytes(), before)

    def test_mutation_is_private_to_the_selected_checkout_entry(self):
        alias = self.root / "original-copy"
        os.link(self.source, alias)
        cmd = [sys.executable, "-c", "from pathlib import Path; "
               "assert 'return x + 2' in Path('original-copy').read_text()"]
        result = _mutation(self.root, self.diff, cmd, self.env, None)
        self.assertEqual([m["status"] for m in result["mutants"]], ["survived", "survived"])


if __name__ == "__main__":
    unittest.main()
