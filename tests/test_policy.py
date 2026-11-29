"""Policy integrity at the diff CLI, independent of the supplied diff text."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from gates import diff_check

SCRIPT = Path(diff_check.__file__)
LOCK = ".anti-slop/protected-paths.json"
RULES = ".anti-slop/learned/rules.json"


class PolicyTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Policy Test")
        self.git("config", "user.email", "test@example.com")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def gate(self, *args):
        return subprocess.run([sys.executable, "-B", str(SCRIPT), "--repo-root", ".", *args],
                              cwd=self.root, input="", capture_output=True, text=True)

    def test_all_metadata_is_protected_without_project_configuration(self):
        rel = ".anti-slop/learned/policy.txt"
        path = self.root / rel
        path.parent.mkdir(parents=True)
        path.write_text("first\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        path.write_text("second\n")
        patch = self.git("diff")
        result = diff_check.check_diff(patch, repo_root=self.root, exclude=[".anti-slop/**"])
        self.assertIn("DIFF-PROTECTED-PATH", [f["code"] for f in result["errors"]])
        files = self.gate("--files", rel, "--exclude", ".anti-slop/**")
        self.assertEqual(files.returncode, 1)
        self.assertIn("DIFF-PROTECTED-PATH", files.stderr)
        self.assertEqual(self.gate("--allow-protected-edit", "--files", rel).returncode, 0)

    def review(self, *args):
        return subprocess.run([sys.executable, "-B", str(SCRIPT.with_name("review.py")), "--json", *args],
                              cwd=self.root, input="", capture_output=True, text=True)

    def test_review_includes_untracked_metadata_and_non_code_locked_files(self):
        lock = self.root / LOCK
        lock.parent.mkdir()
        lock.write_text(json.dumps({"protected_paths": ["contract.bin"]}))
        self.git("add", ".")
        self.git("commit", "-qm", "policy")
        (self.root / ".anti-slop/empty.json").touch()
        (self.root / "contract.bin").write_bytes(b"\x00binary")
        result = self.review()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        errors = json.loads(result.stdout)["errors"]
        self.assertEqual({e["file"] for e in errors if e["code"] == "DIFF-PROTECTED-PATH"},
                         {".anti-slop/empty.json", "contract.bin"})
        self.assertEqual(self.review("--no-untracked").returncode, 0)

    def test_review_uses_base_policy_for_git_and_explicit_files(self):
        lock = self.root / LOCK
        lock.parent.mkdir()
        lock.write_text(json.dumps({"protected_paths": ["contract.txt"]}))
        (self.root / "contract.txt").write_text("first\n")
        self.git("add", ".")
        self.git("commit", "-qm", "initial policy")
        base = self.git("rev-parse", "HEAD")
        lock.write_text(json.dumps({"protected_paths": ["other.txt"]}))
        (self.root / "contract.txt").write_text("second\n")
        self.git("add", ".")
        self.git("commit", "-qm", "updated contract and policy")
        for args in [(), ("--files", "contract.txt")]:
            report = self.review("--base", base, *args)
            self.assertEqual(report.returncode, 1, report.stdout + report.stderr)
            self.assertIn("contract.txt", [e["file"] for e in json.loads(report.stdout)["errors"]])
        lock.unlink()
        self.git("add", "-u")
        self.git("commit", "-qm", "remove policy")
        self.assertEqual(self.review("--base", base, "--files", "contract.txt").returncode, 2)

    def test_files_mode_preserves_protection_for_aliases_and_relative_rules(self):
        metadata = self.root / ".anti-slop"
        metadata.mkdir()
        target = metadata / "policy.txt"
        target.write_text("unchanged\n")
        (self.root / "ordinary").mkdir()
        (self.root / "alias").symlink_to(target)
        for alias in ["ordinary/../.anti-slop/policy.txt", "alias"]:
            with self.subTest(alias=alias):
                proc = self.gate("--files", alias)
                self.assertEqual(proc.returncode, 1)
                self.assertIn("DIFF-PROTECTED-PATH", proc.stderr)

        custom = self.root / "custom.json"
        custom.write_text(json.dumps({"schema_version": 1, "next_id": 2,
                                     "rules": [{"id": "L-001", "status": "captured"}]}))
        proc = subprocess.run([sys.executable, "-B", str(SCRIPT), "--repo-root", str(self.root),
                               "--learned-rules", custom.name, "--diff", "-"], input="",
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_metadata_hunks_modes_and_renames_use_real_git_paths(self):
        rel = ".anti-slop/résumé with space.dat"
        path = self.root / rel
        path.parent.mkdir()
        path.write_text("old\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        path.write_text("++ b/unprotected.txt\n")
        patches = [self.git("diff")]
        self.git("restore", rel)
        path.chmod(0o755)
        patches.append(self.git("diff"))
        self.git("mv", rel, "ordinary file.dat")
        patches.append(self.git("diff", "HEAD"))
        for patch in patches:
            with self.subTest(patch=patch):
                result = diff_check.check_diff(patch, repo_root=self.root)
                self.assertIn("DIFF-PROTECTED-PATH", [f["code"] for f in result["errors"]])

    def test_missing_empty_and_malformed_existing_configs_abort_even_on_empty_diff(self):
        for rel, original, empty in [
            (LOCK, {"protected_paths": ["SPEC.md"]}, {"protected_paths": []}),
            (RULES, {"schema_version": 1, "next_id": 2, "rules": [{"id": "L-001", "status": "captured"}]},
             {"schema_version": 1, "next_id": 1, "rules": []}),
        ]:
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(original))
            self.git("add", rel)
            self.git("commit", "-qm", "configure policy")
            self.assertEqual(self.gate("--diff", "-").returncode, 0)
            for invalid in [None, "", "{", json.dumps(empty)]:
                with self.subTest(rel=rel, invalid=invalid):
                    if invalid is None:
                        path.unlink()
                        self.git("add", "-u")
                    else:
                        path.write_text(invalid)
                    proc = self.gate("--diff", "-")
                    self.assertEqual(proc.returncode, 2, msg=proc.stderr + proc.stdout)
            path.write_text(json.dumps(original))
            self.git("add", rel)
