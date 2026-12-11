"""Stdlib-only tests for diff-scoped AST mutation testing CLI (`gates/mutate.py`)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gates import mutate  # noqa: E402


MUTATE_SCRIPT = REPO_ROOT / "gates/mutate.py"


def _snapshot_tree(root: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root)).replace("\\", "/")
        if rel.startswith(".git/") or rel == ".git":
            continue
        if p.is_file():
            snap[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        elif p.is_dir():
            snap[rel + "/"] = "<dir>"
    return snap


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "CI"], cwd=root, check=True)


def _node_supports_native_ts() -> bool:
    """Check the Node parser used for TypeScript mutation testing."""
    try:
        proc = subprocess.run(["node", "-e", "require('node:module').stripTypeScriptTypes('const x:number=1')"],
                              capture_output=True, check=False)
    except OSError:
        return False
    return proc.returncode == 0


class MutateUnitTests(unittest.TestCase):
    def test_runner_diagnostics_classify_completed_mutants(self) -> None:
        cases = [
            (0, "1 passed", "survived"),
            (1, "TypeError: not callable\nFAILED (errors=1)", "killed"),
            (1, "ERROR: test_reply (test_api.API.test_reply)\nImportError: bad branch\nFAILED (errors=1)", "killed"),
            (1, "E   ModuleNotFoundError: missing\nFAILED test_api.py::test_query\n1 failed", "killed"),
            (1, "not ok 1 - computed\n  failureType: 'testCodeFailure'\n  code: 'ERR_MODULE_NOT_FOUND'", "killed"),
            (1, "ℹ fail 1\ntest at foo.mjs:1:43\n✖ body (2ms)\n  code: 'ERR_MODULE_NOT_FOUND'", "killed"),
            (2, "FAILED test_api.py::test_call - TypeError\n1 failed in 0.01s", "killed"),
            (1, "=== 1 failed, 4 passed in 0.03s ===", "killed"),
            (1, "1 failed", "killed"),
            (2, "AssertionError: bad result\nmake: *** [test] Error 1", "killed"),
            (1, "expect(received).toBe(expected) // Object.is equality", "killed"),
            (1, "Tests:       1 failed, 3 passed, 4 total", "killed"),
            (1, "      Tests  1 failed | 3 passed (4)", "killed"),
            (3, "  3 failing\n  1) calculates a price:", "killed"),
            (1, "not ok 1 - calculates a price", "killed"),
            (1, "ℹ fail 1", "killed"),
            (1, "\x1b[31m# fail 1\x1b[0m", "killed"),
            (1, "0 failed, 1 skipped", "runtime_error"),
            (-9, "not ok 1 - calculates a price", "runtime_error"),
            (137, "Tests: 1 failed", "runtime_error"),
            (1, "# FATAL ERROR: Reached heap limit Allocation failed\n# fail 1", "runtime_error"),
            (1, "  signal: 'SIGABRT'\n# fail 1", "runtime_error"),
            (1, "A jest worker process was terminated by another process: signal=SIGKILL\nTests: 1 failed", "runtime_error"),
            (1, "failureType: 'hookFailed'\n# fail 1", "runtime_error"),
            (1, "  at TestHook.run (node:internal/test_runner/test:1402:20)\nℹ fail 1", "runtime_error"),
            (1, "ℹ fail 1\ntest at foo.mjs:1:1\n✖ foo.mjs (20ms)\n  'test failed'", "runtime_error"),
            (1, "  exitCode: 1\n  signal: ~\n  error: 'test failed'\n# fail 1", "runtime_error"),
            (1, "⎯⎯ Failed Suites 1 ⎯⎯\nAssertionError: failed to load", "runtime_error"),
            (1, "  code: 'ERR_MODULE_NOT_FOUND'\nnot ok 1 - test/api.js", "runtime_error"),
            (1, "SyntaxError: invalid syntax\nFAILED (errors=1)", "runtime_error"),
            (1, "ImportError: Failed to import test module: test_x\nFAILED (errors=1)", "runtime_error"),
            (2, "___ ERROR collecting test_x.py ___\nAssertionError: bad environment\n1 error", "runtime_error"),
            (2, "ERROR test_x.py\n!!! Interrupted: 1 error during collection !!!\n1 error in 0.04s", "runtime_error"),
            (1, "E                                                                        [100%]\n1 error in 0.00s", "runtime_error"),
            (1, "___ ERROR at setup of test_call ___\nAssertionError: bad fixture\n1 error", "runtime_error"),
            (1, "  File \"test_x.py\", line 5, in setUp\nTypeError: bad fixture\nFAILED (errors=1)", "runtime_error"),
            (1, "Test suite failed to run\nTests: 1 failed", "runtime_error"),
            (1, '  1 failing\n  1) "before all" hook for "calculates":', "runtime_error"),
            (1, "  failureType: 'testTimeoutFailure'\n# fail 1", "timeout"),
            (1, "  'test timed out after 30ms'", "timeout"),
            (1, "Unknown runner exit", "runtime_error"),
        ]
        for code, output, expected in cases:
            with self.subTest(code=code, output=output):
                self.assertEqual(mutate.classify_test_exit(code, output), expected)

    def test_parse_file_target_spec(self) -> None:
        self.assertEqual(mutate.parse_file_target_spec("src/calc.py"), ("src/calc.py", None))
        self.assertEqual(mutate.parse_file_target_spec("src/calc.py:12"), ("src/calc.py", {12}))
        self.assertEqual(
            mutate.parse_file_target_spec("src/calc.py:3-5,10"),
            ("src/calc.py", {3, 4, 5, 10}),
        )
        with self.assertRaises(ValueError):
            mutate.parse_file_target_spec("src/calc.py:10-5")
        with self.assertRaises(ValueError):
            mutate.parse_file_target_spec("src/calc.py:0")

    def test_generate_scoped_mutants_operators_and_arid_suppression(self) -> None:
        src = (
            '"""Module docstring with 1 + 2 == 3."""\n'
            "import logging\n"
            "from typing import TYPE_CHECKING\n\n"
            "if TYPE_CHECKING:\n"
            "    HINT = 1 + 2\n\n"
            "def price(qty: int, unit_cents: int, vip: bool) -> int:\n"
            '    """Compute price."""\n'
            "    logging.info('pricing %d', qty + 1)\n"
            "    if qty <= 0:\n"
            "        raise ValueError('bad qty')\n"
            "    subtotal = qty * unit_cents\n"
            "    if vip and subtotal >= 1000:\n"
            "        subtotal = subtotal - 100\n"
            "    active = True\n"
            "    if not active:\n"
            "        return None\n"
            "    label = 'USD ' + 'cents'\n"
            "    return subtotal\n\n"
            'if __name__ == "__main__":\n'
            "    print(price(1, 100, False))\n"
        )
        mutants = mutate.generate_scoped_mutants("src/pricing.py", src, max_per_file=40)
        operators = {m["operator"] for m in mutants}
        self.assertEqual(
            operators,
            {"condition", "compare", "validation", "return_value", "arithmetic", "boolean", "boundary"},
        )
        mutated_lines = {m["line"] for m in mutants}
        # Arid lines (docstring=1, TYPE_CHECKING=5-6, logging.info=10, string concat=19, __main__=22-23) excluded.
        for arid_ln in (1, 5, 6, 10, 19, 22, 23):
            self.assertNotIn(arid_ln, mutated_lines, msg=f"Arid line {arid_ln} should not be mutated")
        for m in mutants:
            self.assertTrue(m["original_line"])
            self.assertTrue(m["mutated_line"])

        # Line-scoped generation strictly restricts to requested lines.
        scoped = mutate.generate_scoped_mutants("src/pricing.py", src, target_lines={11, 12})
        self.assertTrue(scoped)
        self.assertTrue({m["line"] for m in scoped}.issubset({11, 12}))


class MutateIntegrationCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_each_mutation_starts_without_other_test_runs_outputs(self):
        (self.root / "counter.py").write_text("def total(n):\n    return n + 2\n")
        test = self.root / "test_log.py"
        test.write_text(
            "from pathlib import Path\nimport unittest\n"
            "class Log(unittest.TestCase):\n"
            "    def test_event(self):\n"
            "        with Path('events.log').open('a') as f:\n"
            "            f.write('one\\n')\n"
            "        self.assertEqual(Path('events.log').read_text(), 'one\\n')\n"
            "unittest.main()\n"
        )
        report = mutate.run_diff_mutation(self.root, {"counter.py": {2}}, test_cmd=[sys.executable, str(test)])
        self.assertTrue(report["baseline"]["passed"])
        self.assertGreater(report["summary"]["mutants_tested"], 1)
        self.assertEqual(report["summary"]["survived"], report["summary"]["mutants_tested"])
        self.assertEqual(report["summary"]["kill_rate"], 0)
        self.assertFalse((self.root / "events.log").exists())

    def test_real_prefix_directories_are_not_git_transport_prefixes(self):
        _init_git_repo(self.root)
        for rel in ("counter.py", "a/counter.py", "b/other.py"):
            path = self.root / rel
            path.parent.mkdir(exist_ok=True)
            path.write_text("def total(n):\n    return n * 3\n")
        subprocess.run(["git", "add", "."], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=self.root, check=True)
        changed = ["a/counter.py", "b/other.py"]
        for rel in changed:
            (self.root / rel).write_text("def total(n):\n    return n + 2\n")
        for args in ([], ["--files", *changed]):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, "-B", str(MUTATE_SCRIPT), "--json", "--max-mutants", "2",
                     "--test-cmd", f"{sys.executable} -c 'from counter import total; assert total(3) == 9'", *args],
                    cwd=self.root, capture_output=True, text=True, input="",
                )
                report = json.loads(result.stdout)
                self.assertEqual(report["scope"]["files_targeted"], changed)
                self.assertEqual(report["summary"]["survived"], 2)

    def _write_sample_repo(self, *, strong_tests: bool = True, failing_baseline: bool = False) -> None:
        (self.root / "pkg").mkdir(exist_ok=True)
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "pkg/__init__.py").write_text("", encoding="utf-8")
        (self.root / "tests/__init__.py").write_text("", encoding="utf-8")

        base_calc = (
            "def legacy_untested(x):\n"
            "    if x > 10:\n"
            "        return x * 2\n"
            "    return x + 1\n"
        )
        (self.root / "pkg/calc.py").write_text(base_calc, encoding="utf-8")
        (self.root / "tests/test_calc.py").write_text(
            "import unittest\nfrom pkg.calc import legacy_untested\n\n"
            "class CalcTests(unittest.TestCase):\n"
            "    def test_placeholder(self):\n"
            "        self.assertIsNotNone(legacy_untested)\n",
            encoding="utf-8",
        )
        _init_git_repo(self.root)
        subprocess.run(["git", "add", "."], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=self.root, check=True)

        # Now add a new function on lines 6..15 in the working-tree diff!
        updated_calc = (
            base_calc
            + "\n"
            + "def compute_total(qty, unit_cents, discount_ok):\n"
            + "    if qty <= 0:\n"
            + "        raise ValueError('qty must be positive')\n"
            + "    total = qty * unit_cents\n"
            + "    if discount_ok and total >= 1000:\n"
            + "        total = total - 100\n"
            + "    return total\n"
        )
        (self.root / "pkg/calc.py").write_text(updated_calc, encoding="utf-8")

        if failing_baseline:
            test_src = (
                "import unittest\nfrom pkg.calc import compute_total\n\n"
                "class CalcTests(unittest.TestCase):\n"
                "    def test_broken(self):\n"
                "        self.assertEqual(compute_total(2, 500, False), 999999)\n"
            )
        elif strong_tests:
            test_src = (
                "import unittest\nfrom pkg.calc import compute_total\n\n"
                "class CalcTests(unittest.TestCase):\n"
                "    def test_rejects_zero_and_negative_qty(self):\n"
                "        with self.assertRaises(ValueError):\n"
                "            compute_total(0, 100, False)\n"
                "        with self.assertRaises(ValueError):\n"
                "            compute_total(-2, 100, False)\n\n"
                "    def test_exact_discount_boundary_and_math(self):\n"
                "        self.assertEqual(compute_total(2, 500, True), 900)\n"
                "        self.assertEqual(compute_total(2, 500, False), 1000)\n"
                "        self.assertEqual(compute_total(1, 999, True), 999)\n"
                "        self.assertEqual(compute_total(3, 400, False), 1200)\n"
            )
        else:
            # Weak / theater test: calls function once with minimal check, misses boundaries & errors.
            test_src = (
                "import unittest\nfrom pkg.calc import compute_total\n\n"
                "class CalcTests(unittest.TestCase):\n"
                "    def test_theater(self):\n"
                "        compute_total(1, 100, False)\n"
                "        self.assertTrue(True)\n"
            )
        (self.root / "tests/test_calc.py").write_text(test_src, encoding="utf-8")

    def test_strong_tests_diff_scoped_kill_mutants_and_never_mutate_working_tree(self) -> None:
        self._write_sample_repo(strong_tests=True)
        before_snap = _snapshot_tree(self.root)

        proc = subprocess.run(
            [
                sys.executable, "-B", str(MUTATE_SCRIPT),
                "--repo-root", str(self.root),
                "--json",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        after_snap = _snapshot_tree(self.root)
        # Working tree must be byte-for-byte untouched (and no __pycache__ created).
        self.assertEqual(before_snap, after_snap)

        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["exit_code"], 0)
        self.assertTrue(data["baseline"]["passed"])
        self.assertEqual(data["scope"]["files_targeted"], ["pkg/calc.py"])
        self.assertGreater(data["summary"]["mutants_tested"], 0)
        self.assertGreaterEqual(data["summary"]["kill_rate"], 0.65)
        self.assertEqual(data["summary"]["survived"], 0)

        # Diff-scoping: EVERY mutant must be on newly added lines (>= 6), NEVER on legacy_untested (lines 1..4).
        all_muts = data["killed_mutants"] + data["survived_mutants"]
        self.assertTrue(all(m["line"] >= 6 for m in all_muts), msg=all_muts)

    def test_mutation_refuses_stale_patch_and_branch_targets(self) -> None:
        self._write_sample_repo()
        patch = subprocess.check_output(["git", "diff", "HEAD"], cwd=self.root, text=True)
        subprocess.run(["git", "commit", "-qam", "implement compute_total"], cwd=self.root, check=True)
        (self.root / "pkg/calc.py").write_text("# shifted\n" * 6 + "def f(n): return n + 1\n")
        for args in (["--base", "HEAD^"], ["--diff", "-"]):
            proc = subprocess.run(
                [sys.executable, "-B", str(MUTATE_SCRIPT), "--repo-root", str(self.root), *args, "--json"],
                input=patch, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            data = json.loads(proc.stdout)
            self.assertIn("error", data)
            self.assertIn("does not match", data["error"])
            self.assertIn("pkg/calc.py", data["error"])
            self.assertNotIn("baseline", data)

    def test_forced_git_color_preserves_branch_mutation_scope(self) -> None:
        self._write_sample_repo()
        subprocess.run(["git", "config", "color.ui", "always"], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-qam", "implement compute_total"], cwd=self.root, check=True)
        proc = subprocess.run(
            [sys.executable, "-B", str(MUTATE_SCRIPT), "--repo-root", str(self.root),
             "--base", "HEAD^", "--max-mutants", "1", "--json"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["scope"]["files_targeted"], ["pkg/calc.py"])
        self.assertEqual(data["summary"]["killed"], 1)

    def test_weak_theater_tests_let_mutants_survive_and_report_exact_lines(self) -> None:
        self._write_sample_repo(strong_tests=False)
        before_snap = _snapshot_tree(self.root)

        proc_json = subprocess.run(
            [
                sys.executable, "-B", str(MUTATE_SCRIPT),
                "--repo-root", str(self.root),
                "--json",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(before_snap, _snapshot_tree(self.root))
        self.assertEqual(proc_json.returncode, 1, msg=proc_json.stdout + proc_json.stderr)
        data = json.loads(proc_json.stdout)
        self.assertFalse(data["ok"])
        self.assertEqual(data["exit_code"], 1)
        self.assertGreater(data["summary"]["survived"], 0)
        self.assertLess(data["summary"]["kill_rate"], 0.65)
        for surv in data["survived_mutants"]:
            self.assertEqual(surv["file"], "pkg/calc.py")
            self.assertGreaterEqual(surv["line"], 6)
            self.assertTrue(surv["original_line"])
            self.assertTrue(surv["mutated_line"])
            self.assertNotEqual(surv["original_line"], surv["mutated_line"])

        # Plain-English report lists exact file:line, Original, and Mutated lines (and zero em-dashes).
        proc_txt = subprocess.run(
            [
                sys.executable, "-B", str(MUTATE_SCRIPT),
                "--repo-root", str(self.root),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_txt.returncode, 1)
        self.assertIn("Baseline tests: PASSED", proc_txt.stdout)
        self.assertIn("Survived Mutants (Test Suite Blind Spots)", proc_txt.stdout)
        self.assertIn("pkg/calc.py:", proc_txt.stdout)
        self.assertIn("Original:", proc_txt.stdout)
        self.assertIn("Mutated:", proc_txt.stdout)
        self.assertNotIn("\u2014", proc_txt.stdout)

        # Report-only mode (--min-kill-rate 0) exits 0 while still showing survived mutants.
        proc_ro = subprocess.run(
            [
                sys.executable, "-B", str(MUTATE_SCRIPT),
                "--repo-root", str(self.root),
                "--min-kill-rate", "0",
                "--markdown",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_ro.returncode, 0, msg=proc_ro.stdout + proc_ro.stderr)
        self.assertIn("## Anti-Slop Diff-Scoped Mutation Report", proc_ro.stdout)
        self.assertIn("### Survived Mutants", proc_ro.stdout)

    def test_failing_baseline_exits_2_cleanly(self) -> None:
        self._write_sample_repo(failing_baseline=True)
        proc = subprocess.run(
            [
                sys.executable, "-B", str(MUTATE_SCRIPT),
                "--repo-root", str(self.root),
                "--json",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 2, msg=proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertFalse(data["ok"])
        self.assertEqual(data["exit_code"], 2)
        self.assertFalse(data["baseline"]["passed"])
        self.assertIn("Baseline tests failed", data["baseline"]["error"])

    def test_zero_mutable_changed_lines_exits_3_and_files_line_range_works(self) -> None:
        self._write_sample_repo(strong_tests=True)
        # A docs-only diff must distinguish no samples from a passing gate.
        docs_diff = (
            "diff --git a/README.md b/README.md\n"
            "--- /dev/null\n"
            "+++ b/README.md\n"
            "@@ -0,0 +1,1 @@\n"
            "+# Notes\n"
        )
        proc_zero = subprocess.run(
            [
                sys.executable, "-B", str(MUTATE_SCRIPT),
                "--repo-root", str(self.root),
                "--diff", "-", "--test-cmd", "unavailable-harness",
                "--json",
            ],
            input=docs_diff,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_zero.returncode, 3, msg=proc_zero.stdout + proc_zero.stderr)
        zdata = json.loads(proc_zero.stdout)
        self.assertFalse(zdata["ok"])
        self.assertIsNone(zdata["baseline"]["passed"])
        self.assertEqual(zdata["summary"]["mutants_tested"], 0)
        self.assertIsNone(zdata["summary"]["kill_rate"])

        # Explicit --files with :START-END line range mutates ONLY lines 6-15 and caps at --max-mutants.
        proc_files = subprocess.run(
            [
                sys.executable, "-B", str(MUTATE_SCRIPT),
                "--repo-root", str(self.root),
                "--files", "pkg/calc.py:6-15",
                "--max-mutants", "4",
                "--test-cmd", f"{sys.executable} -B -m unittest discover -s tests",
                "--json",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_files.returncode, 0, msg=proc_files.stdout + proc_files.stderr)
        fdata = json.loads(proc_files.stdout)
        self.assertEqual(fdata["mode"], "files")
        self.assertLessEqual(fdata["summary"]["mutants_tested"], 4)
        self.assertTrue(all(6 <= m["line"] <= 15 for m in fdata["killed_mutants"]))

    def test_timeout_and_runtime_error_do_not_count_as_kills(self) -> None:
        (self.root / "sample.py").write_text("value = 1\n")
        for action, status in (
            ("import time; time.sleep(5)", "timed_out"),
            ("raise RuntimeError('fixture failure')", "runtime_errors"),
            ("raise SystemExit(2)", "runtime_errors"),
        ):
            with self.subTest(action=action):
                result = mutate.run_diff_mutation(
                    self.root, {"sample.py": None},
                    test_cmd=[sys.executable, "-c", "from sample import value\nif value != 1: " + action],
                    timeout_s=0.5, min_kill_rate=0,
                )
                self.assertFalse(result["ok"])
                self.assertEqual(result["exit_code"], 2)
                self.assertEqual(result["summary"][status], 1)
                self.assertEqual(result["summary"]["killed"], 0)
                self.assertEqual(result["summary"]["scored"], 0)
                self.assertIsNone(result["summary"]["kill_rate"])
                self.assertNotIn("were killed", mutate.format_mutation_report(result))

    def test_runtime_exception_in_test_counts_under_a_wrapped_unittest(self) -> None:
        (self.root / "calc.py").write_text("def price(x):\n    return x + 1\n")
        (self.root / "test_price.py").write_text(
            "import unittest\nfrom calc import price\n\n"
            "class Price(unittest.TestCase):\n"
            "    def test_price_is_numeric(self):\n"
            "        self.assertEqual(price(1) + 1, 3)\n"
        )
        # Like make, this wrapper translates any failed target into exit 2.
        wrapper = ("import unittest, sys\n"
                   "suite = unittest.defaultTestLoader.discover('.')\n"
                   "sys.exit(0 if unittest.TextTestRunner().run(suite).wasSuccessful() else 2)")
        result = mutate.run_diff_mutation(
            self.root, {"calc.py": None}, test_cmd=[sys.executable, "-c", wrapper],
        )
        self.assertEqual(result["exit_code"], 0, result)
        self.assertTrue(any("return None" in m["mutated_line"] for m in result["killed_mutants"]))
        self.assertEqual(result["summary"]["runtime_errors"], 0)

    def test_constructor_exception_in_fixture_counts_but_fixture_failure_does_not(self) -> None:
        (self.root / "service.py").write_text(
            "class Service:\n"
            "    def __init__(self, qty):\n"
            "        if qty != 1:\n"
            "            raise TypeError('bad quantity')\n"
        )
        fixture = self.root / "test_service.py"
        template = (
            "import unittest\nfrom service import Service\n\n"
            "class ServiceTest(unittest.TestCase):\n"
            "    def setUp(self):\n"
            "{setup}\n"
            "    def test_service(self):\n"
            "        self.assertIsInstance(self.service, Service)\n"
        )
        unavailable = ("        try:\n            self.service = Service(1)\n"
                       "        except TypeError:\n            self.service = None\n"
                       "        if self.service is None:\n            raise RuntimeError('fixture unavailable')")
        for setup, expected in [
            ("        self.service = Service(1)", "killed"),
            (unavailable, "runtime_errors"),
        ]:
            fixture.write_text(template.format(setup=setup))
            with self.subTest(expected=expected):
                result = mutate.run_diff_mutation(self.root, {"service.py": {3}}, max_mutants=1)
                self.assertTrue(result["baseline"]["passed"], result)
                self.assertEqual(result["summary"][expected], 1, result)

        # The same mutant also breaks a test body. Its failure must count even
        # when the other named test still reports its unavailable fixture.
        fixture.write_text(template.format(setup=unavailable) +
                           "\nclass Independent(unittest.TestCase):\n"
                           "    def test_constructor(self):\n"
                           "        try:\n            Service(1)\n"
                           "        except TypeError:\n            self.fail('rejected a valid quantity')\n")
        result = mutate.run_diff_mutation(self.root, {"service.py": {3}}, max_mutants=1)
        self.assertEqual(result["summary"]["killed"], 1, result)

    def test_timeout_stops_test_worker_and_posix_descendants(self) -> None:
        child = ("import time; from pathlib import Path; Path('ready').touch(); "
                 "time.sleep(0.9); Path('late').touch()")
        launcher = child
        if os.name == "posix":
            launcher = ("import subprocess, sys, time; "
                        f"subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(5)")
        status, _ = mutate.run_mutant_command([sys.executable, "-c", launcher],
                                              self.root, dict(os.environ), timeout_s=0.5)
        self.assertEqual(status, "timeout")
        self.assertTrue((self.root / "ready").exists())
        time.sleep(0.7)
        self.assertFalse((self.root / "late").exists())

    def test_internal_absolute_symlink_cannot_write_back_to_original(self) -> None:
        (self.root / "lib").mkdir()
        source = self.root / "lib" / "sample.py"
        original = "value = 1\n"
        source.write_text(original)
        (self.root / "pkg").symlink_to(source.parent.resolve(), target_is_directory=True)
        # Observe both aliases in the copy and sample the real file before restoration.
        probe = (
            f"from pathlib import Path; import sys; p = Path({str(source)!r})\n"
            f"if p.read_text() != {original!r}: raise RuntimeError('touched original')\n"
            "from lib.sample import value\nassert value == 1"
        )
        report = mutate.run_diff_mutation(self.root, {"pkg/sample.py": None},
                                          test_cmd=[sys.executable, "-c", probe])
        self.assertEqual(report["summary"]["killed"], 1)
        self.assertEqual(source.read_text(), original)

    def test_unrelated_external_directory_link_is_excluded_from_copy(self) -> None:
        with tempfile.TemporaryDirectory() as other:
            (self.root / "external").symlink_to(other, target_is_directory=True)
            (self.root / "sample.py").write_text("value = 1\n")
            report = mutate.run_diff_mutation(
                self.root, {"sample.py": None},
                test_cmd=[sys.executable, "-c", "from pathlib import Path; assert not Path('external').exists()"],
            )
            self.assertTrue(report["baseline"]["passed"])

    def test_copy_restore_rechecks_parent_and_does_not_write_through_hardlinks(self) -> None:
        pkg = self.root / "pkg"
        pkg.mkdir()
        (pkg / "sample.py").write_text("value = 1\n")
        with tempfile.TemporaryDirectory() as other:
            marker = Path(other) / "sample.py"
            marker.write_text("unchanged")
            preamble = "from pathlib import Path; import os; from pkg.sample import value\nif value != 1: "
            swap = f"Path('pkg').rename('old'); Path('pkg').symlink_to({other!r}, target_is_directory=True)"
            with self.assertRaises(ValueError):
                mutate.run_diff_mutation(self.root, {"pkg/sample.py": None},
                                         test_cmd=[sys.executable, "-c", preamble + swap])
            self.assertEqual(marker.read_text(), "unchanged")
            link = f"Path('pkg/sample.py').unlink(); os.link({str(marker)!r}, 'pkg/sample.py')"
            result = mutate.run_diff_mutation(self.root, {"pkg/sample.py": None},
                                              test_cmd=[sys.executable, "-c", preamble + link])
            self.assertEqual(result["summary"]["survived"], 1)
            self.assertEqual(marker.read_text(), "unchanged")

    def test_path_target_must_be_contained_before_read_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as other:
            external = Path(other) / "outside.py"
            external.write_text("value = 1\n")
            (self.root / "alias.py").symlink_to(external)
            for target in (str(external.resolve()), "../outside.py", "alias.py"):
                with self.subTest(target=target), self.assertRaises(ValueError):
                    mutate.run_diff_mutation(self.root, {target: None}, test_cmd=[sys.executable, "-V"])
            self.assertEqual(external.read_text(), "value = 1\n")

    def test_restore_rechecks_mutant_target_after_test_command(self) -> None:
        with tempfile.TemporaryDirectory() as other:
            source = self.root / "sample.py"
            source.write_text("value = 1\n")
            external = Path(other) / "marker"
            external.write_text("untouched")
            probe = (
                "from pathlib import Path; from sample import value; p=Path('sample.py')\n"
                f"if value != 1: p.unlink(); p.symlink_to({str(external)!r})"
            )
            with self.assertRaises(ValueError):
                mutate.run_diff_mutation(self.root, {"sample.py": None}, test_cmd=[sys.executable, "-c", probe])
            self.assertEqual(external.read_text(), "untouched")

    def test_invalid_js_and_typescript_mutants_are_excluded_before_test_execution(self) -> None:
        targets = ["source.js"]
        expected_outcome = "invalid" if shutil.which("node") else "runtime_errors"
        if _node_supports_native_ts():
            targets.append("source.ts")
        for name in targets:
            with self.subTest(name=name):
                (self.root / name).write_text("function* run(other) {\n  yield * other();\n}\n")
                result = mutate.run_diff_mutation(self.root, {name: {2}}, test_cmd=[sys.executable, "-V"])
                self.assertEqual(result["summary"][expected_outcome], 1)
                self.assertEqual(result["summary"]["scored"], 0)
                self.assertFalse(result["ok"])
                self.assertEqual(result["summary"]["survived"], 0)


class MutateJsTsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_language_detection_and_js_ts_operators_and_arid_suppression(self) -> None:
        for ext in (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"):
            self.assertEqual(mutate.detect_language(f"src/app{ext}"), "js_ts")
            self.assertTrue(mutate.is_mutable_path(f"src/app{ext}"))
            self.assertFalse(mutate.is_mutable_path(f"tests/app.test{ext}"))
        self.assertEqual(mutate.detect_language("src/app.py"), "python")
        self.assertIsNone(mutate.detect_language("README.md"))

        ts_src = (
            'import type { Foo } from "./types.ts";\n'
            'export { Foo } from "./types.ts";\n'
            "export interface Quote {\n"
            "  readonly subtotal: number;\n"
            "  readonly total: number;\n"
            "}\n"
            "export type Tier = 'standard' | 'vip';\n"
            "// comment with x === 1 && y >= 2 + 3\n"
            "/* block comment\n"
            "   if (a <= b) return true;\n"
            "*/\n"
            "export function priceOrder(qty: number, unitCents: number, vip: boolean): number {\n"
            "  console.log('pricing', qty + 1);\n"
            "  const cache = new Map<string, number>();\n"
            "  if (qty <= 0) {\n"
            "    throw new Error('qty must be positive');\n"
            "  }\n"
            "  const gross = qty * unitCents;\n"
            "  let finalCents = gross;\n"
            "  if (vip && gross >= 1000) {\n"
            "    finalCents = gross - 100;\n"
            "  }\n"
            "  const tag = 'USD:' + 'cents';\n"
            "  const exact = finalCents === 900;\n"
            "  const half = Math.floor((finalCents + 1) / 2);\n"
            "  if (exact || half > 0) {\n"
            "    return finalCents;\n"
            "  }\n"
            "  return 0;\n"
            "}\n"
            "export function isEligible(active: boolean): boolean {\n"
            "  if (active === true) {\n"
            "    return true;\n"
            "  }\n"
            "  return false;\n"
            "}\n"
        )
        mutants = mutate.generate_scoped_mutants("src/pricing.ts", ts_src, max_per_file=60)
        operators = {m["operator"] for m in mutants}
        self.assertEqual(
            operators,
            {"condition", "compare", "validation", "return_value", "arithmetic", "boolean", "boundary"},
        )
        mutated_lines = {m["line"] for m in mutants}
        # Arid lines: import(1), export(2), interface(3-6), type(7), comments(8-11),
        # function header(12), console.log(13), Map<string, number>(14), string concat(23).
        for arid_ln in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 23):
            self.assertNotIn(arid_ln, mutated_lines, msg=f"Arid TS line {arid_ln} should not be mutated")
        # Verify string concatenation `+` on line 23 was never flipped, while numeric `+`/`-`/`*`/`/` were.
        arith_descs = [m["description"] for m in mutants if m["operator"] == "arithmetic"]
        self.assertTrue(any("* -> /" in d for d in arith_descs), msg=arith_descs)
        self.assertTrue(any("- -> +" in d for d in arith_descs), msg=arith_descs)
        self.assertTrue(any("+ -> -" in d for d in arith_descs), msg=arith_descs)
        self.assertTrue(any("/ -> *" in d for d in arith_descs), msg=arith_descs)
        # Verify return true/false swaps are present.
        ret_descs = [m["description"] for m in mutants if m["operator"] == "return_value"]
        self.assertTrue(any("return true -> return false" in d for d in ret_descs), msg=ret_descs)
        self.assertTrue(any("return false -> return true" in d for d in ret_descs), msg=ret_descs)
        self.assertTrue(any("return 0 -> return 1" in d for d in ret_descs), msg=ret_descs)

        # Diff-scoped targets_from_diff picks up added TS lines and skips TS test files.
        diff_text = (
            "diff --git a/src/pricing.ts b/src/pricing.ts\n"
            "--- a/src/pricing.ts\n"
            "+++ b/src/pricing.ts\n"
            "@@ -15,2 +15,3 @@\n"
            "   if (qty <= 0) {\n"
            "+    throw new Error('qty must be positive');\n"
            "   }\n"
            "diff --git a/tests/pricing.test.ts b/tests/pricing.test.ts\n"
            "--- a/tests/pricing.test.ts\n"
            "+++ b/tests/pricing.test.ts\n"
            "@@ -1,1 +1,2 @@\n"
            "+test('x', () => {});\n"
        )
        targets = mutate.targets_from_diff(diff_text)
        self.assertEqual(targets, {"src/pricing.ts": {16}})

    def _write_ts_project(self, target_dir: Path, *, strong_tests: bool) -> None:
        (target_dir / "src").mkdir(parents=True, exist_ok=True)
        (target_dir / "tests").mkdir(parents=True, exist_ok=True)
        base_ts = (
            "export function legacyUntested(x: number): number {\n"
            "  if (x > 10) {\n"
            "    return x * 2;\n"
            "  }\n"
            "  return x + 1;\n"
            "}\n"
        )
        (target_dir / "src/calc.ts").write_text(base_ts, encoding="utf-8")
        (target_dir / "tests/calc.test.ts").write_text(
            'import test from "node:test";\n'
            'import assert from "node:assert/strict";\n'
            'import { legacyUntested } from "../src/calc.ts";\n'
            'test("placeholder", () => { assert.ok(typeof legacyUntested === "function"); });\n',
            encoding="utf-8",
        )
        _init_git_repo(target_dir)
        subprocess.run(["git", "add", "."], cwd=target_dir, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial ts"], cwd=target_dir, check=True)

        updated_ts = (
            base_ts
            + "\n"
            + "export function computeTotal(qty: number, unitCents: number, vip: boolean): number {\n"
            + "  if (qty <= 0) {\n"
            + "    throw new Error('qty must be positive');\n"
            + "  }\n"
            + "  let total = qty * unitCents;\n"
            + "  if (vip && total >= 1000) {\n"
            + "    total = total - 100;\n"
            + "  }\n"
            + "  return total;\n"
            + "}\n"
        )
        (target_dir / "src/calc.ts").write_text(updated_ts, encoding="utf-8")

        if strong_tests:
            test_ts = (
                'import test from "node:test";\n'
                'import assert from "node:assert/strict";\n'
                'import { computeTotal } from "../src/calc.ts";\n\n'
                'test("rejects zero and negative qty", () => {\n'
                "  assert.throws(() => computeTotal(0, 100, false), /positive/);\n"
                "  assert.throws(() => computeTotal(-2, 100, false), /positive/);\n"
                "});\n\n"
                'test("computes vip discount boundary accurately", () => {\n'
                "  assert.equal(computeTotal(2, 500, true), 900);\n"
                "  assert.equal(computeTotal(2, 500, false), 1000);\n"
                "  assert.equal(computeTotal(1, 999, true), 999);\n"
                "  assert.equal(computeTotal(3, 400, false), 1200);\n"
                "});\n"
            )
        else:
            test_ts = (
                'import test from "node:test";\n'
                'import assert from "node:assert/strict";\n'
                'import { computeTotal } from "../src/calc.ts";\n\n'
                'test("weak smoke test", () => {\n'
                "  computeTotal(1, 100, false);\n"
                "  assert.equal(true, true);\n"
                "});\n"
            )
        (target_dir / "tests/calc.test.ts").write_text(test_ts, encoding="utf-8")

    def test_real_node_ts_diff_scoped_strong_and_weak_suites(self) -> None:
        if not _node_supports_native_ts():
            return

        # 1. Strong TypeScript tests kill all diff-scoped mutants via real `node --test`
        #    without modifying the working tree.
        strong_dir = self.root / "strong_ts"
        self._write_ts_project(strong_dir, strong_tests=True)
        before_snap = _snapshot_tree(strong_dir)
        proc = subprocess.run(
            [
                sys.executable, "-B", str(MUTATE_SCRIPT),
                "--repo-root", str(strong_dir),
                "--test-cmd", "node --test tests/calc.test.ts",
                "--json",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(before_snap, _snapshot_tree(strong_dir))
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertTrue(data["baseline"]["passed"])
        self.assertEqual(data["scope"]["files_targeted"], ["src/calc.ts"])
        self.assertGreater(data["summary"]["mutants_tested"], 0)
        self.assertGreaterEqual(data["summary"]["kill_rate"], 0.65)
        self.assertEqual(data["summary"]["survived"], 0)
        all_muts = data["killed_mutants"] + data["survived_mutants"]
        self.assertTrue(all(m["line"] >= 8 for m in all_muts), msg=all_muts)

        # Verify --diff - with `node --test` and exported run_mutation_for_files helper.
        git_diff = subprocess.run(
            ["git", "diff", "HEAD"], cwd=strong_dir, capture_output=True, text=True, check=True
        ).stdout
        proc_diff = subprocess.run(
            [
                sys.executable, "-B", str(MUTATE_SCRIPT),
                "--repo-root", str(strong_dir),
                "--diff", "-",
                "--test-cmd", "node --test tests/calc.test.ts",
                "--max-mutants", "6",
                "--json",
            ],
            input=git_diff,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_diff.returncode, 0, msg=proc_diff.stdout + proc_diff.stderr)
        self.assertTrue(json.loads(proc_diff.stdout)["ok"])

        helper_res = mutate.run_mutation_for_files(
            strong_dir,
            ["src/calc.ts"],
            test_cmd=["node", "--test", "tests/calc.test.ts"],
            max_mutants=12,
        )
        self.assertTrue(helper_res["baseline"]["passed"], msg=helper_res)
        self.assertGreater(helper_res["summary"]["mutants_tested"], 0)

        # 2. Weak TypeScript tests let mutants survive and fail with exit code 1.
        weak_dir = self.root / "weak_ts"
        self._write_ts_project(weak_dir, strong_tests=False)
        proc_weak = subprocess.run(
            [
                sys.executable, "-B", str(MUTATE_SCRIPT),
                "--repo-root", str(weak_dir),
                "--test-cmd", "node --test tests/calc.test.ts",
                "--json",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_weak.returncode, 1, msg=proc_weak.stdout + proc_weak.stderr)
        wdata = json.loads(proc_weak.stdout)
        self.assertFalse(wdata["ok"])
        self.assertGreater(wdata["summary"]["survived"], 0)
        self.assertLess(wdata["summary"]["kill_rate"], 0.65)


if __name__ == "__main__":
    unittest.main()
