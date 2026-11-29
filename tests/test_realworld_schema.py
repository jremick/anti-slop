"""Integrity checks for upstream replay metadata, without network or model calls."""

from __future__ import annotations

import unittest

from benchmarks.realworld.schema import validate_case


def example():
    repo = "https://github.com/sample/library"
    return {
        "id": "py-a-01",
        "kind": "buggy",
        "repo_url": repo,
        "license": "MIT",
        "language": "Python",
        "failure_class": "broken error propagation",
        "parent_sha": "1" * 40,
        "buggy_sha": "2" * 40,
        "fix_sha": "3" * 40,
        "pr_or_issue_url": repo + "/pull/3",
        "fix_url": repo + "/pull/5",
        "ci": {"sha": "4" * 40, "url": repo + "/actions/runs/123/job/456", "name": "tests"},
        "environment": "python",
        "base_test_cmd": ["python", "-m", "unittest", "discover"],
        "regression_test_cmd": ["python", "-m", "unittest", "tests.test_errors.Errors.test_raise"],
        "test_paths": ["tests/test_errors.py"],
        "base_pass": r"Ran [1-9][0-9]* tests?",
        "regression_pass": "Ran 1 test",
        "regression_fail": "AssertionError: expected an exception",
        "causal_sites": [{"path": "src/logic.py", "start": 10, "end": 12,
                          "codes": ["DIFF-SILENT-CATCH"]}],
        "notes": "The introducing merge suppressed the exception.",
    }


def as_control(case):
    return dict(case, id="py-a-c01", kind="control", failure_class="control",
                fix_url=None, fix_sha=None, regression_test_cmd=None, test_paths=[],
                regression_pass=None, regression_fail=None, causal_sites=[])


class RealworldSchemaTests(unittest.TestCase):
    def test_both_labels_and_unmodelled_bug_accept(self):
        row = example()
        self.assertIsNone(validate_case(row))
        self.assertIsNone(validate_case(as_control(row)))
        row["causal_sites"][0]["codes"] = []
        self.assertIsNone(validate_case(row))
        row.update(language="JavaScript", base_test_cmd=["node", "--test", "test/case.js"],
                   regression_test_cmd=["node", "--test", "--test-name-pattern=corner", "test/case.js"],
                   test_paths=["test/case.js"])
        self.assertIsNone(validate_case(row))

    def test_rejects_missing_and_unknown_fields_at_every_level(self):
        for field in example():
            row = example()
            del row[field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_case(row)
        for keys in [(), ("ci",), ("causal_sites", 0)]:
            row = example()
            dest = row
            for key in keys:
                dest = dest[key]
            dest["upstream_source"] = "arbitrary metadata"
            with self.subTest(keys=keys), self.assertRaises(ValueError):
                validate_case(row)

    def test_rejects_cross_repo_unpinned_or_empty_provenance(self):
        for key, bad in [
            ("repo_url", "file:///tmp/local"),
            ("pr_or_issue_url", "https://github.com/other/library/pull/3"),
            ("pr_or_issue_url", "https://github.com/sample/library/issues/5"),
            ("fix_url", example()["pr_or_issue_url"]),
            ("parent_sha", "abc123"),
            ("parent_sha", example()["buggy_sha"]),
            ("fix_sha", example()["buggy_sha"]),
            ("ci", dict(example()["ci"], sha="main")),
            ("ci", dict(example()["ci"], url="https://github.com/other/repo/actions/runs/123/job/456")),
            ("license", "unknown"),
            ("language", "Rust"),
            ("environment", "../escape"),
            ("notes", " "),
            ("notes", "test-only-value " + "ghp_" + "1" * 25),
            ("notes", "contact: sample" + "@" + "person.invalid"),
        ]:
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                validate_case(dict(example(), **{key: bad}))

    def test_rejects_non_test_overlays_and_nonportable_commands(self):
        for path in ["src/logic.py", "tests/../src/logic.py", "/test/example.py",
                     ".git/test.py", "tests//test_a.py", r"C:\temp\test.py"]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate_case(dict(example(), test_paths=[path]))
        for cmd in ["python -m unittest", ["sh", "-c", "true"], ["python", "-c", "print(1)"],
                    ["python", "-m", "pip", "list"], ["bash"], ["python", "-m", "pytest", "../other"],
                    ["python", "-m", "pytest", "/tmp/test.py"], ["node", "--test", "test/a.js"]]:
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                validate_case(dict(example(), base_test_cmd=cmd))

    def test_red_and_green_must_have_meaningful_regex_and_different_provenance(self):
        for key, bad in [("regression_pass", "["), ("regression_fail", ".*"),
                         ("regression_fail", example()["regression_pass"]), ("base_pass", "")]:
            with self.subTest(field=key), self.assertRaises(ValueError):
                validate_case(dict(example(), **{key: bad}))

    def test_buggy_and_control_invariants_are_enforced(self):
        pos, neg = example(), as_control(example())
        for field in ("fix_url", "fix_sha", "failure_class", "test_paths", "regression_test_cmd",
                      "regression_pass", "regression_fail", "causal_sites"):
            for base, other in [(pos, neg), (neg, pos)]:
                with self.subTest(field=field, kind=base["kind"]), self.assertRaises(ValueError):
                    validate_case(dict(base, **{field: other[field]}))

    def test_causal_locations_require_ordered_line_numbers_and_unambiguous_codes(self):
        for change in [{"start": False}, {"start": 0}, {"start": 13}, {"end": "12"},
                       {"path": "../other"}, {"codes": ["DIFF-SILENT-CATCH", "DIFF-SILENT-CATCH"]}]:
            row = example()
            row["causal_sites"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_case(row)

    def test_optional_slices_are_ordered_nonoverlapping_pointers_to_upstream_tests(self):
        row = example()
        one = {"source": "tests/test_errors.py", "destination": "tests/test_m1.py",
               "ranges": [[3, 3], [15, 20]]}
        self.assertIsNone(validate_case(dict(row, test_slices=[one])))
        for value in [[], [one, one], [dict(one, source="tests/test_other.py")],
                      [dict(one, destination="src/logic.py")], [dict(one, destination=one["source"])],
                      [dict(one, ranges=[])], [dict(one, ranges=[[True, 5]])],
                      [dict(one, ranges=[[0, 1]])], [dict(one, ranges=[[3, 2]])],
                      [dict(one, ranges=[[2, 4, 5]])], [dict(one, ranges=[[3, 6], [6, 8]])]]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_case(dict(row, test_slices=value))
        with self.assertRaises(ValueError):
            validate_case(dict(as_control(row), test_slices=[one]))
        extra_source = "tests/test_more.py"
        for dest in [extra_source, "tests/TEST_MORE.PY"]:
            with self.subTest(dest=dest), self.assertRaises(ValueError):
                validate_case(dict(row, test_paths=row["test_paths"] + [extra_source],
                                   test_slices=[dict(one, destination=dest)]))
