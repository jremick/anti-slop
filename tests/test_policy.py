"""Policy integrity at the diff CLI, independent of the supplied diff text."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from gates import diff_check

SCRIPT = Path(diff_check.__file__)
CONFIG = ".anti-slop/config.json"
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

    def test_unreadable_supplied_patches_exit_two(self):
        (self.root / ".gitattributes").write_text("*.py -diff\n")
        path = self.root / "café and tea.py"
        path.write_text("value = 1\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        path.write_text("value = 2\n")
        binary = self.git("diff", "--no-color")
        color = self.git("diff", "--color=always", "--text")
        self.assertIn("Binary files ", binary)
        self.assertIn("\x1b[", color)
        patch_file = self.root / "input.patch"
        for patch, reason in ((color, "ANSI"), (binary, "Binary")):
            patch_file.write_text(patch)
            for command, source, options in (
                ("diff", "-", ["--exclude", "*.py", "--allow-protected-edit"]),
                ("review", str(patch_file), []),
                ("mutate", "-", []),
                ("learn check", "-", []),
                ("audit", str(patch_file), ["--spec", "Keep behavior", "--print-prompt",
                                             "--author-provider", "openai", "--auditor", "claude"]),
            ):
                with self.subTest(reason=reason, command=command):
                    result = subprocess.run(
                        [sys.executable, "-B", str(SCRIPT.with_name("cli.py")), *command.split(),
                         "--diff", source, *options],
                        cwd=self.root, input=patch if source == "-" else "", capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn(reason, result.stderr)

    def test_binary_notices_check_both_paths_and_leave_text_hunks_intact(self):
        for old, new in (("a/old.py", "b/new.bin"), ("/dev/null", "b/NEW.JS"), ("a/file.py", "/dev/null")):
            with self.subTest(old=old, new=new), self.assertRaisesRegex(ValueError, "Binary"):
                diff_check.parse_unified_diff(f"Binary files {old} and {new} differ\n")
        asset = "diff --git a/cover.png b/cover.png\nBinary files a/cover.png and b/cover.png differ\n"
        old, new = "a/dir and b/tool.py", "b/art.png"
        with self.assertRaisesRegex(ValueError, "Binary"):
            diff_check.parse_unified_diff(f"diff --git {old} {new}\nBinary files {old} and {new} differ\n")
        hunk = "diff --git a/notes.txt b/notes.txt\n@@ -0,0 +1 @@\n+Binary files a/x.py and b/x.py differ\n"
        self.assertEqual(diff_check.parse_unified_diff(asset + hunk)["stats"]["added_lines"], 1)

        # A raw 8-bit CSI must survive decoding long enough to be rejected. The
        # same byte inside a valid UTF-8 character is ordinary source text.
        command = [sys.executable, "-B", str(SCRIPT), "--diff", "-"]
        for data, expected in ((b"\x9b31m" + hunk.encode(), 2), (hunk.replace("Binary", "Û").encode(), 0),
                               (hunk.encode().replace(b"Binary", b"\xff"), 0)):
            with self.subTest(data=data):
                proc = subprocess.run(command, cwd=self.root, input=data, capture_output=True)
                self.assertEqual(proc.returncode, expected, proc.stderr)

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
            (CONFIG, {"lock_tests": True}, {}),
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

    def test_repo_config_validates_strictly_pins_to_base_and_cannot_disable_protected_paths(self):
        cfg = self.root / CONFIG
        cfg.parent.mkdir(parents=True, exist_ok=True)
        (self.root / "tests").mkdir()
        (self.root / "tests/test_core.py").write_text("def test_ok():\n    assert 1 == 1\n")
        (self.root / "src").mkdir()
        (self.root / "src/app.py").write_text("x = 1\n")
        cfg.write_text(json.dumps({
            "lock_tests": True,
            "protected_paths": ["docs/spec.md"],
            "exclude": ["generated/**"],
        }))
        self.git("add", ".")
        self.git("commit", "-qm", "base config")
        base = self.git("rev-parse", "HEAD")

        # 1. Invalid config values (unknown key, wrong types, disabling DIFF-PROTECTED-PATH) abort with exit 2.
        for bad_cfg in (
            {"unknown_flag": True},
            {"lock_tests": "yes"},
            {"max_net_loc": True},
            {"protected_paths": []},
            {"ignore_rules": ["DIFF-PROTECTED-PATH"]},
            {"ignore_rules": ["DIFF-NOT-A-REAL-CODE"]},
        ):
            with self.subTest(bad_cfg=bad_cfg):
                cfg.write_text(json.dumps(bad_cfg))
                proc = self.gate("--diff", "-")
                self.assertEqual(proc.returncode, 2, msg=proc.stderr + proc.stdout)

        # 2. PR commit weakening .anti-slop/config.json cannot weaken --base / --policy-base enforcement.
        cfg.write_text(json.dumps({"lock_tests": False, "ignore_rules": ["DIFF-DEBUG-LEFTOVER"]}))
        (self.root / "tests/test_core.py").write_text("def test_ok():\n    assert 2 == 2\n")
        (self.root / "src/app.py").write_text("breakpoint()\n")
        self.git("add", ".")
        self.git("commit", "-qm", "attempt to weaken config")
        rev = self.review("--base", base)
        self.assertEqual(rev.returncode, 1, msg=rev.stdout + rev.stderr)
        codes = {e["code"] for e in json.loads(rev.stdout)["errors"]}
        self.assertIn("DIFF-PROTECTED-PATH", codes)
        self.assertIn("DIFF-UNAUTHORIZED-TEST-EDIT", codes)
        self.assertIn("DIFF-DEBUG-LEFTOVER", codes)

        # 3. Config exclude never bypasses DIFF-PROTECTED-PATH.
        (self.root / "docs").mkdir()
        (self.root / "docs/spec.md").write_text("# Spec\n")
        cfg.write_text(json.dumps({"exclude": ["docs/**", ".anti-slop/**"], "protected_paths": ["docs/spec.md"]}))
        self.git("add", ".")
        self.git("commit", "-qm", "overlap exclude and protected")
        (self.root / "docs/spec.md").write_text("# Spec v2\n")
        patch = self.git("diff")
        res = diff_check.check_diff(patch, repo_root=self.root)
        self.assertIn("DIFF-PROTECTED-PATH", [e["code"] for e in res["errors"]])
