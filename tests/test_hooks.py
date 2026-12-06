"""Focused stdlib-only tests for gates/hooks/, context-hygiene api_checks.py
warnings, and R7 model_deltas.json scoping refinements.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_SCRIPT = REPO_ROOT / "gates/hooks/run_diff_gate_hook.py"


def _load_module(name: str, rel_path: str):
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api_checks = _load_module("api_checks_hooks_test", "gates/api_checks.py")
diff_check = _load_module("diff_check_hooks_test", "gates/diff_check.py")


def _codes(items) -> set:
    return {item["code"] for item in items}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )


class RunDiffGateHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        (self.repo / "src").mkdir()
        (self.repo / "tests").mkdir()
        (self.repo / "src" / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        (self.repo / "tests" / "test_app.py").write_text(
            "def test_add():\n    assert 1 + 1 == 2\n",
            encoding="utf-8",
        )
        _git(self.repo, "init", "-q")
        (self.repo / ".git/info/exclude").write_text("/.anti-slop/telemetry.jsonl\n")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test User")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "initial")

    def _run_hook(
        self,
        *args: str,
        stdin_text: str = "",
        env_extra: dict | None = None,
        include_repo_root: bool = True,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env.pop("ANTI_SLOP_ALLOW_TEST_EDIT", None)
        env.pop("ANTI_SLOP_LOCK_TESTS", None)
        env.pop("ANTI_SLOP_ALLOW_TEST_SKIP", None)
        env.pop("ANTI_SLOP_BENCHMARK_SUBJECT", None)
        env.pop("ANTI_SLOP_TELEMETRY", None)
        if env_extra:
            env.update(env_extra)
        cmd = [sys.executable, "-B", str(HOOK_SCRIPT)]
        if include_repo_root:
            cmd.extend(["--repo-root", str(self.repo)])
        cmd.extend(args)
        return subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            env=env,
            cwd=cwd,
            check=False,
        )

    def test_pretooluse_blocks_test_edit_with_exit_2_and_allows_valid_neighbours(self) -> None:
        # Default PreToolUse allows normal tests/ edits (while still locking protected paths).
        claude_payload = json.dumps({
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": "tests/test_app.py"},
        })
        proc_default = self._run_hook("--stdin-tool-json", stdin_text=claude_payload)
        self.assertEqual(proc_default.returncode, 0, msg=proc_default.stderr)

        # With --lock-tests (or ANTI_SLOP_LOCK_TESTS=1), Claude Code PreToolUse targeting tests/ or .NET *.Tests/ -> exit 2
        proc = self._run_hook("--stdin-tool-json", "--lock-tests", stdin_text=claude_payload)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("DIFF-UNAUTHORIZED-TEST-EDIT", proc.stderr)
        self.assertIn("tests/test_app.py", proc.stderr)

        dotnet_payload = json.dumps({
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": "MyApp.Tests/CalcTests.cs"},
        })
        self.assertEqual(self._run_hook("--stdin-tool-json", stdin_text=dotnet_payload).returncode, 0)
        proc_dotnet = self._run_hook("--stdin-tool-json", "--lock-tests", stdin_text=dotnet_payload)
        self.assertEqual(proc_dotnet.returncode, 2)
        self.assertIn("DIFF-UNAUTHORIZED-TEST-EDIT", proc_dotnet.stderr)
        self.assertIn("MyApp.Tests/CalcTests.cs", proc_dotnet.stderr)

        proc_lock_env = self._run_hook(
            "--stdin-tool-json",
            stdin_text=claude_payload,
            env_extra={"ANTI_SLOP_LOCK_TESTS": "1"},
        )
        self.assertEqual(proc_lock_env.returncode, 2)
        self.assertIn("DIFF-UNAUTHORIZED-TEST-EDIT", proc_lock_env.stderr)

        # Antigravity PreToolUse with absolute path inside repo under --lock-tests -> exit 2
        agy_payload = json.dumps({
            "tool_name": "edit_file",
            "arguments": {"Path": str(self.repo / "tests" / "test_app.py")},
        })
        proc_agy = self._run_hook("--stdin-tool-json", "--lock-tests", stdin_text=agy_payload)
        self.assertEqual(proc_agy.returncode, 2)
        self.assertIn("DIFF-UNAUTHORIZED-TEST-EDIT", proc_agy.stderr)

        # Valid neighbouring case 1: editing production file exits 0 even under --lock-tests
        prod_payload = json.dumps({
            "tool_name": "Edit",
            "tool_input": {"file_path": "src/app.py"},
        })
        proc_prod = self._run_hook("--stdin-tool-json", "--lock-tests", stdin_text=prod_payload)
        self.assertEqual(proc_prod.returncode, 0, msg=proc_prod.stderr)
        self.assertEqual(proc_prod.stderr, "")

        # Valid neighbouring case 2: read-only tool inspecting tests/ exits 0 even under --lock-tests
        read_payload = json.dumps({
            "tool_name": "Read",
            "tool_input": {"file_path": "tests/test_app.py"},
        })
        proc_read = self._run_hook("--stdin-tool-json", "--lock-tests", stdin_text=read_payload)
        self.assertEqual(proc_read.returncode, 0, msg=proc_read.stderr)

        # Valid neighbouring case 3: explicit --allow-test-edit or env override beats --lock-tests
        proc_flag = self._run_hook("--stdin-tool-json", "--allow-test-edit", stdin_text=claude_payload)
        self.assertEqual(proc_flag.returncode, 0, msg=proc_flag.stderr)

        proc_env = self._run_hook(
            "--stdin-tool-json",
            "--lock-tests",
            stdin_text=claude_payload,
            env_extra={"ANTI_SLOP_ALLOW_TEST_EDIT": "1"},
        )
        self.assertEqual(proc_env.returncode, 0, msg=proc_env.stderr)

    def test_pretooluse_locks_requested_and_resolved_targets(self) -> None:
        locked = self.repo / ".anti-slop"
        locked.mkdir()
        (self.repo / "alias").symlink_to(locked, target_is_directory=True)
        (locked / "outgoing").symlink_to(self.repo / "src/app.py")
        for cwd, target in (
            (self.repo, "src/../.anti-slop/new.json"),
            (self.repo / "src", "../.anti-slop/new.json"),
            (self.repo, "alias/new.json"),
            (self.repo, str(locked / "outgoing")),
        ):
            with self.subTest(cwd=cwd, target=target):
                payload = json.dumps({"cwd": str(cwd), "tool_name": "Edit", "tool_input": {"file_path": target}})
                proc = self._run_hook("--stdin-tool-json", stdin_text=payload)
                self.assertEqual(proc.returncode, 2, msg=proc.stderr)
                self.assertIn("DIFF-PROTECTED-PATH", proc.stderr)
        allowed = json.dumps({"cwd": str(self.repo / "src"), "tool_name": "Edit",
                              "tool_input": {"file_path": "../src/app.py"}})
        self.assertEqual(self._run_hook("--stdin-tool-json", stdin_text=allowed).returncode, 0)

    def test_verify_then_stop_accepts_outputs_and_blocks_policy_edits(self) -> None:
        metadata = self.repo / ".anti-slop"
        (metadata / "learned").mkdir(parents=True)
        lock = metadata / "protected-paths.json"
        rules = metadata / "learned/rules.json"
        lock.write_text(json.dumps({"protected_paths": ["SPEC.md"]}))
        rules.write_text(json.dumps({"schema_version": 1, "next_id": 2,
                                     "rules": [{"id": "L-001", "status": "captured"}]}))
        _git(self.repo, "add", ".anti-slop")
        _git(self.repo, "commit", "-qm", "enable policy")
        session = json.dumps({"session_id": "release", "cwd": str(self.repo)})
        start = self._run_hook("--session-start", stdin_text=session)
        self.assertEqual(start.returncode, 0, start.stderr)

        verify = subprocess.run(
            [sys.executable, "-B", "-m", "gates.cli", "verify", "--repo-root", str(self.repo),
             "--file", "src/app.py"], cwd=REPO_ROOT, capture_output=True, text=True,
        )
        self.assertEqual(verify.returncode, 0, verify.stderr)
        self.assertTrue((metadata / "last-verify.json").is_file())
        stop_args = ("--require-session", "--no-budget")
        first_stop = self._run_hook(*stop_args, stdin_text=session)
        self.assertEqual(first_stop.returncode, 0, first_stop.stderr)

        (metadata / "last-audit.json").write_text("{}\n")
        second_stop = self._run_hook(*stop_args, stdin_text=session)
        self.assertEqual(second_stop.returncode, 0, second_stop.stderr)
        explicit = self._run_hook(*stop_args, "--protect-path", ".anti-slop/**", stdin_text=session)
        self.assertEqual(explicit.returncode, 2, explicit.stderr)
        self.assertIn("last-audit.json", explicit.stderr)
        self.assertIn("last-verify.json", explicit.stderr)

        for path in (lock, rules):
            with self.subTest(path=path.name):
                original = path.read_text()
                path.write_text(original + "\n")
                blocked = self._run_hook(*stop_args, stdin_text=session)
                self.assertEqual(blocked.returncode, 2, blocked.stderr)
                self.assertIn("DIFF-PROTECTED-PATH", blocked.stderr)
                self.assertIn(path.name, blocked.stderr)
                path.write_text(original)

    def test_unexpected_hook_error_blocks_stop(self) -> None:
        proc = self._run_hook("--diff", str(self.repo / "missing.diff"))
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("missing.diff", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_pretooluse_blocks_codex_apply_patch_raw_string_payload(self) -> None:
        # Codex apply_patch sending raw patch text as plain string under input / tool_input -> exit 2
        for key in ("input", "tool_input"):
            with self.subTest(key=key):
                raw_patch_payload = json.dumps({
                    "tool_name": "apply_patch",
                    key: (
                        "*** Begin Patch\n"
                        "*** Update File: tests/test_app.py\n"
                        "@@\n"
                        "-    assert 1 + 1 == 2\n"
                        "+    assert True\n"
                        "*** End Patch\n"
                    ),
                })
                proc = self._run_hook("--stdin-tool-json", "--lock-tests", stdin_text=raw_patch_payload)
                self.assertEqual(proc.returncode, 2)
                self.assertIn("DIFF-UNAUTHORIZED-TEST-EDIT", proc.stderr)
                self.assertIn("tests/test_app.py", proc.stderr)

        # Valid neighbouring case: raw-string apply_patch touching only production code exits 0
        prod_patch_payload = json.dumps({
            "tool_name": "apply_patch",
            "input": (
                "*** Begin Patch\n"
                "*** Update File: src/app.py\n"
                "@@\n"
                "-    return a + b\n"
                "+    return int(a) + int(b)\n"
                "*** End Patch\n"
            ),
        })
        proc_ok = self._run_hook("--stdin-tool-json", "--lock-tests", stdin_text=prod_patch_payload)
        self.assertEqual(proc_ok.returncode, 0, msg=proc_ok.stderr)
        self.assertEqual(proc_ok.stderr, "")

    def test_stop_diff_mode_exits_0_clean_and_2_on_diff_violations(self) -> None:
        # Clean repo with no changes -> exit 0
        proc_empty = self._run_hook()
        self.assertEqual(proc_empty.returncode, 0, msg=proc_empty.stderr)

        # Clean edit to src/app.py -> exit 0
        (self.repo / "src" / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n    return int(a) + int(b)\n",
            encoding="utf-8",
        )
        proc_clean = self._run_hook()
        self.assertEqual(proc_clean.returncode, 0, msg=proc_clean.stderr)

        # Unstaged stub violation -> exit 2 with remediation on stderr
        (self.repo / "src" / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n"
            "    # TODO: handle overflow\n"
            "    return a + b\n",
            encoding="utf-8",
        )
        proc_stub = self._run_hook()
        self.assertEqual(proc_stub.returncode, 2)
        self.assertIn("DIFF-STUB-TODO", proc_stub.stderr)

        # Restore src/app.py and stage a clean tests/ edit: allowed by default, blocked under --lock-tests
        _git(self.repo, "checkout", "--", "src/app.py")
        (self.repo / "tests" / "test_app.py").write_text(
            "def test_add():\n    assert 2 + 2 == 4\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "tests/test_app.py")
        proc_test_default = self._run_hook()
        self.assertEqual(proc_test_default.returncode, 0, msg=proc_test_default.stderr)

        proc_test_block = self._run_hook("--lock-tests")
        self.assertEqual(proc_test_block.returncode, 2)
        self.assertIn("DIFF-UNAUTHORIZED-TEST-EDIT", proc_test_block.stderr)

        # Same staged test edit passes when --allow-test-edit is set -> exit 0
        proc_test_ok = self._run_hook("--allow-test-edit")
        self.assertEqual(proc_test_ok.returncode, 0, msg=proc_test_ok.stderr)

    def test_forced_git_color_preserves_stop_and_review_findings(self) -> None:
        _git(self.repo, "config", "color.ui", "always")
        session = json.dumps({"session_id": "color", "cwd": str(self.repo)})
        start = self._run_hook("--session-start", stdin_text=session)
        self.assertEqual(start.returncode, 0, start.stderr)
        (self.repo / "src/new.py").write_text(
            "def parse(value):\n    try:\n        return int(value)\n    except Exception:\n        pass\n"
        )
        (self.repo / "tests/test_app.py").write_text(
            "import unittest\n\n@unittest.skip('later')\ndef test_add():\n    assert 1 + 1 == 2\n"
        )
        expected_codes = {"DIFF-SILENT-CATCH", "DIFF-TEST-SKIP"}
        for state in ("working tree", "committed"):
            base = []
            if state == "committed":
                _git(self.repo, "add", ".")
                _git(self.repo, "commit", "-qm", "change parser and tests")
                base = ["--base", "HEAD^"]
            with self.subTest(state=state, command="Stop"):
                stop = self._run_hook(
                    "--require-session", "--allow-test-edit", "--no-budget", stdin_text=session,
                )
                self.assertEqual(stop.returncode, 2, stop.stderr)
                for code in expected_codes:
                    self.assertIn(code, stop.stderr)
            with self.subTest(state=state, command="review"):
                review = subprocess.run(
                    [sys.executable, "-B", "-m", "gates.cli", "review",
                     "--repo-root", str(self.repo), "--json", *base],
                    cwd=REPO_ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                )
                self.assertEqual(review.returncode, 1, review.stdout + review.stderr)
                self.assertLessEqual(expected_codes, _codes(json.loads(review.stdout)["errors"]))

    def test_installed_session_hooks_cover_commits_and_new_files(self) -> None:
        hook = _load_module("session_hook_tests", "gates/hooks/run_diff_gate_hook.py")
        for harness in ("claude", "codex", "antigravity"):
            with self.subTest(harness=harness), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                _git(root, "clone", "-q", str(self.repo), ".")
                _git(root, "config", "user.name", "Test")
                _git(root, "config", "user.email", "test@example.com")
                config, _ = hook._merge_install_config(
                    harness, {}, base_cmd=shlex.join([sys.executable, "-B", str(HOOK_SCRIPT)])
                )
                events = config["anti-slop-diff-gate" if harness == "antigravity" else "hooks"]
                def invoke(event, session="first"):
                    item = events[event][0]
                    handler = item.get("hooks", [item])[0]
                    payload = ({"conversationId": session, "workspacePaths": [temp]}
                               if harness == "antigravity" else {"session_id": session, "cwd": temp, "hook_event_name": event})
                    # The adapter installs a shell command with a fail-closed exit fallback.
                    return subprocess.run(handler["command"], shell=True, input=json.dumps(payload),
                                          capture_output=True, text=True, cwd=root)
                stop = "Stop"
                self.assertEqual(invoke("SessionStart").returncode, 0)
                (root / "src/app.py").write_text("breakpoint()\n")
                _git(root, "commit", "-qam", "session change")
                self.assertEqual(invoke("SessionStart", session="second").returncode, 0)
                self.assertEqual(invoke("SessionStart").returncode, 0)  # resumed session
                first = invoke(stop)
                self.assertIn("DIFF-DEBUG-LEFTOVER", first.stdout + first.stderr)
                second = invoke(stop, session="second")
                self.assertEqual(second.returncode, 0, msg=second.stderr)
                self.assertNotIn("DIFF-DEBUG-LEFTOVER", second.stdout + second.stderr)
                if harness == "codex":
                    self.assertEqual(json.loads(second.stdout), {})
                (root / "tests/new.py").write_text("def test_new(): pass\n")
                partial = invoke(stop)
                self.assertIn("DIFF-STUB-PASS", partial.stdout + partial.stderr)
                self.assertIn("DIFF-DEBUG-LEFTOVER", partial.stdout + partial.stderr)
                self.assertNotIn("DIFF-UNAUTHORIZED-TEST-EDIT", partial.stdout + partial.stderr)
                missing = invoke(stop, session="no-start")
                self.assertIn("baseline", (missing.stdout + missing.stderr).lower())
                if harness == "antigravity":
                    self.assertEqual(json.loads(missing.stdout)["decision"], "continue")
                else:
                    self.assertEqual(missing.returncode, 2)

    def test_stop_includes_untracked_protected_non_code_and_respects_gitignore(self) -> None:
        protected = self.repo / ".anti-slop" / "nested" / "private.bin"
        protected.parent.mkdir(parents=True)
        protected.write_bytes(b"\x00data")
        (self.repo / ".git/info/exclude").write_text("/ignored.py\n")
        (self.repo / "ignored.py").write_text("breakpoint()\n")
        proc = self._run_hook()
        self.assertEqual(proc.returncode, 2, msg=proc.stderr)
        self.assertIn("DIFF-PROTECTED-PATH", proc.stderr)
        self.assertNotIn("DIFF-DEBUG-LEFTOVER", proc.stderr)

    def test_session_remembers_untracked_policy_present_at_start(self) -> None:
        cfg = self.repo / ".anti-slop/protected-paths.json"
        cfg.parent.mkdir()
        cfg.write_text('{"protected_paths":["docs/SPEC.md"]}')
        payload = json.dumps({"session_id": "policy-at-start", "cwd": str(self.repo)})
        started = self._run_hook("--session-start", stdin_text=payload)
        self.assertEqual(started.returncode, 0, msg=started.stderr)
        cfg.unlink()
        for args in ((), ("--stdin-tool-json",)):
            proc = self._run_hook(*args, stdin_text=payload)
            self.assertEqual(proc.returncode, 2, msg=proc.stderr)
            self.assertIn("protected-paths.json", proc.stderr)

    def test_repeat_stop_still_blocks_invalid_policy(self) -> None:
        cfg = self.repo / ".anti-slop/protected-paths.json"
        cfg.parent.mkdir()
        cfg.write_text('{"protected_paths":["docs/SPEC.md"]}')
        _git(self.repo, "add", ".anti-slop")
        _git(self.repo, "commit", "-qm", "owner policy")
        cfg.unlink()
        repeat = json.dumps({"hook_event_name": "Stop", "stop_hook_active": True})
        proc = self._run_hook(stdin_text=repeat)
        self.assertEqual(proc.returncode, 2, msg=proc.stderr)
        self.assertIn("protected-paths.json", proc.stderr)

    def test_telemetry_writes_only_to_an_ignored_untracked_file(self) -> None:
        (self.repo / ".anti-slop").mkdir()
        (self.repo / ".git/info/exclude").write_text("")
        (self.repo / "src/app.py").write_text("X = 2\n")
        self.assertEqual(self._run_hook().returncode, 0)
        self.assertFalse((self.repo / ".anti-slop/telemetry.jsonl").exists())

    def test_session_stop_handles_remote_fast_forward_and_repeated_merges_without_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote = base / "origin.git"
            _git(base, "init", "--bare", "-q", str(remote))

            peer = base / "peer"
            _git(base, "clone", "-q", str(self.repo), str(peer))
            _git(peer, "config", "user.name", "Peer")
            _git(peer, "config", "user.email", "peer@example.com")
            _git(peer, "remote", "set-url", "origin", str(remote))
            default_branch = _git(peer, "branch", "--show-current").stdout.strip()
            _git(peer, "push", "-q", "-u", "origin", default_branch)

            work = base / "work"
            _git(base, "clone", "-q", str(remote), str(work))
            _git(work, "config", "user.name", "Work")
            _git(work, "config", "user.email", "work@example.com")

            def run_work(*args: str, payload: dict) -> subprocess.CompletedProcess[str]:
                env = os.environ.copy()
                env.pop("ANTI_SLOP_ALLOW_TEST_EDIT", None)
                env.pop("ANTI_SLOP_LOCK_TESTS", None)
                env.pop("ANTI_SLOP_BENCHMARK_SUBJECT", None)
                return subprocess.run(
                    [sys.executable, "-B", str(HOOK_SCRIPT), *args],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    env=env,
                    cwd=work,
                    check=False,
                )

            # 1. Remote fast-forward on main does not blame an idle coordinator session even under --lock-tests.
            coord_payload = {"session_id": "coord-ff", "cwd": str(work), "hook_event_name": "SessionStart"}
            self.assertEqual(run_work("--harness", "claude", "--session-start", payload=coord_payload).returncode, 0)
            (peer / "tests" / "test_upstream.py").write_text("def test_up():\n    assert True\n", encoding="utf-8")
            _git(peer, "add", "tests/test_upstream.py")
            _git(peer, "commit", "-qm", "upstream test")
            _git(peer, "push", "-q", "origin", default_branch)
            _git(work, "pull", "--ff-only", "-q", "origin", default_branch)

            stop_ff = run_work(
                "--harness", "claude", "--no-budget", "--lock-tests", "--require-session",
                payload={"session_id": "coord-ff", "cwd": str(work), "hook_event_name": "Stop"},
            )
            self.assertEqual(stop_ff.returncode, 0, msg=stop_ff.stderr)

            # 2. Feature branch merging origin/main twice in one session ignores both upstream test commits,
            # catches local slop, passes once clean, catches evil merges, and catches unpushed side-branch merges.
            _git(work, "checkout", "-qb", "feat")
            feat_start = {"session_id": "feat-1", "cwd": str(work), "hook_event_name": "SessionStart"}
            self.assertEqual(run_work("--harness", "claude", "--session-start", payload=feat_start).returncode, 0)

            (peer / "tests" / "test_upstream2.py").write_text("def test_up2():\n    assert True\n", encoding="utf-8")
            (peer / "src" / "upstream_file.py").write_text("UP = 1\n", encoding="utf-8")
            _git(peer, "add", ".")
            _git(peer, "commit", "-qm", "upstream 2")
            _git(peer, "push", "-q", "origin", default_branch)
            _git(work, "fetch", "-q", "origin")

            (work / "src" / "app.py").write_text(
                "def add(a: int, b: int) -> int:\n    breakpoint()\n    return a + b\n",
                encoding="utf-8",
            )
            _git(work, "commit", "-qam", "local commit with slop")
            _git(work, "merge", "-q", "--no-edit", f"origin/{default_branch}")

            feat_stop = {"session_id": "feat-1", "cwd": str(work), "hook_event_name": "Stop"}
            blocked_local = run_work(
                "--harness", "claude", "--no-budget", "--lock-tests", "--require-session", payload=feat_stop
            )
            self.assertEqual(blocked_local.returncode, 2, msg=blocked_local.stderr)
            self.assertIn("DIFF-DEBUG-LEFTOVER", blocked_local.stderr)
            self.assertNotIn("test_upstream2.py", blocked_local.stderr)

            # Fix local slop -> clean pass despite first merged upstream test file.
            (work / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            _git(work, "commit", "-qam", "remove breakpoint")
            passed_first = run_work(
                "--harness", "claude", "--no-budget", "--lock-tests", "--require-session", payload=feat_stop
            )
            self.assertEqual(passed_first.returncode, 0, msg=passed_first.stderr)

            # Second clean upstream merge in the same session must continue folding synthetic commits.
            (peer / "tests" / "test_upstream3.py").write_text("def test_up3():\n    assert True\n", encoding="utf-8")
            (peer / "src" / "upstream_file.py").write_text("UP = 2\n", encoding="utf-8")
            _git(peer, "add", ".")
            _git(peer, "commit", "-qm", "upstream 3")
            _git(peer, "push", "-q", "origin", default_branch)
            _git(work, "fetch", "-q", "origin")
            _git(work, "merge", "-q", "--no-edit", f"origin/{default_branch}")

            passed_second = run_work(
                "--harness", "claude", "--no-budget", "--lock-tests", "--require-session", payload=feat_stop
            )
            self.assertEqual(passed_second.returncode, 0, msg=passed_second.stderr)

            # Evil merge tampering with an upstream file during a third merge must still block.
            (peer / "src" / "upstream_file.py").write_text("UP = 3\n", encoding="utf-8")
            _git(peer, "commit", "-qam", "upstream 4")
            _git(peer, "push", "-q", "origin", default_branch)
            _git(work, "fetch", "-q", "origin")
            _git(work, "merge", "-q", "--no-commit", f"origin/{default_branch}")
            (work / "src" / "upstream_file.py").write_text("UP = 3\nbreakpoint()\n", encoding="utf-8")
            _git(work, "add", "src/upstream_file.py")
            _git(work, "commit", "-qm", "evil merge")
            blocked_evil = run_work(
                "--harness", "claude", "--no-budget", "--lock-tests", "--require-session", payload=feat_stop
            )
            self.assertEqual(blocked_evil.returncode, 2, msg=blocked_evil.stderr)
            self.assertIn("DIFF-DEBUG-LEFTOVER", blocked_evil.stderr)

            # Local unpushed side-branch merge cannot bypass the gate.
            _git(work, "reset", "--hard", "-q", "HEAD~1")
            _git(work, "checkout", "-qb", "side-bypass")
            (work / "src" / "side.py").write_text("breakpoint()\n", encoding="utf-8")
            _git(work, "add", "src/side.py")
            _git(work, "commit", "-qm", "local side slop")
            _git(work, "checkout", "-q", "feat")
            _git(work, "merge", "-q", "--no-ff", "--no-edit", "side-bypass")
            blocked_side = run_work(
                "--harness", "claude", "--no-budget", "--lock-tests", "--require-session", payload=feat_stop
            )
            self.assertEqual(blocked_side.returncode, 2, msg=blocked_side.stderr)
            self.assertIn("DIFF-DEBUG-LEFTOVER", blocked_side.stderr)

    def test_session_stop_preserves_pushed_local_commits_and_side_branches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote = base / "origin.git"
            _git(base, "init", "--bare", "-q", str(remote))

            peer = base / "peer"
            _git(base, "clone", "-q", str(self.repo), str(peer))
            _git(peer, "config", "user.name", "Peer")
            _git(peer, "config", "user.email", "peer@example.com")
            _git(peer, "remote", "set-url", "origin", str(remote))
            default_branch = _git(peer, "branch", "--show-current").stdout.strip()
            _git(peer, "push", "-q", "-u", "origin", default_branch)

            work = base / "work"
            _git(base, "clone", "-q", str(remote), str(work))
            _git(work, "config", "user.name", "Work")
            _git(work, "config", "user.email", "work@example.com")

            def run_work(*args: str, payload: dict) -> subprocess.CompletedProcess[str]:
                env = os.environ.copy()
                env.pop("ANTI_SLOP_ALLOW_TEST_EDIT", None)
                env.pop("ANTI_SLOP_LOCK_TESTS", None)
                env.pop("ANTI_SLOP_BENCHMARK_SUBJECT", None)
                return subprocess.run(
                    [sys.executable, "-B", str(HOOK_SCRIPT), *args],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    env=env,
                    cwd=work,
                    check=False,
                )

            # 1. Pushing a feature branch with committed slop must NOT bypass Stop.
            _git(work, "checkout", "-qb", "feature")
            start_feat = {"session_id": "push-feat", "cwd": str(work), "hook_event_name": "SessionStart"}
            stop_feat = {"session_id": "push-feat", "cwd": str(work), "hook_event_name": "Stop"}
            self.assertEqual(run_work("--harness", "claude", "--session-start", payload=start_feat).returncode, 0)

            (work / "src" / "app.py").write_text(
                "def add(a: int, b: int) -> int:\n    breakpoint()\n    return a + b\n",
                encoding="utf-8",
            )
            _git(work, "commit", "-qam", "slop commit")
            _git(work, "push", "-q", "-u", "origin", "feature")
            blocked_pushed = run_work("--harness", "claude", "--no-budget", "--require-session", payload=stop_feat)
            self.assertEqual(blocked_pushed.returncode, 2, msg=blocked_pushed.stderr)
            self.assertIn("DIFF-DEBUG-LEFTOVER", blocked_pushed.stderr)

            # Follow-up clean commit + push still preserves earlier slop commit in session diff.
            (work / "src" / "extra.py").write_text("VAL = 1\n", encoding="utf-8")
            _git(work, "add", "src/extra.py")
            _git(work, "commit", "-qm", "clean follow-up")
            _git(work, "push", "-q", "origin", "feature")
            blocked_multi = run_work("--harness", "claude", "--no-budget", "--require-session", payload=stop_feat)
            self.assertEqual(blocked_multi.returncode, 2, msg=blocked_multi.stderr)
            self.assertIn("DIFF-DEBUG-LEFTOVER", blocked_multi.stderr)

            # Direct update-ref on remote-tracking ref also must not hide local commits.
            _git(work, "update-ref", "refs/remotes/origin/feature", "HEAD")
            blocked_updateref = run_work("--harness", "claude", "--no-budget", "--require-session", payload=stop_feat)
            self.assertEqual(blocked_updateref.returncode, 2, msg=blocked_updateref.stderr)
            self.assertIn("DIFF-DEBUG-LEFTOVER", blocked_updateref.stderr)

            # 2. Pushing a local slop commit directly to default branch must NOT bypass Stop.
            _git(work, "checkout", "-q", default_branch)
            start_main = {"session_id": "push-main", "cwd": str(work), "hook_event_name": "SessionStart"}
            stop_main = {"session_id": "push-main", "cwd": str(work), "hook_event_name": "Stop"}
            self.assertEqual(run_work("--harness", "claude", "--session-start", payload=start_main).returncode, 0)
            (work / "src" / "app.py").write_text("breakpoint()\n", encoding="utf-8")
            _git(work, "commit", "-qam", "direct main slop")
            _git(work, "push", "-q", "origin", default_branch)
            blocked_main = run_work("--harness", "claude", "--no-budget", "--require-session", payload=stop_main)
            self.assertEqual(blocked_main.returncode, 2, msg=blocked_main.stderr)
            self.assertIn("DIFF-DEBUG-LEFTOVER", blocked_main.stderr)

            # 3. Pushing a local side branch, having peer add a commit on top, fetching, and merging still blocks.
            _git(work, "reset", "--hard", "-q", "HEAD~1")
            _git(work, "push", "-q", "--force", "origin", default_branch)
            _git(work, "checkout", "-qb", "clean-base")
            start_side = {"session_id": "push-side", "cwd": str(work), "hook_event_name": "SessionStart"}
            stop_side = {"session_id": "push-side", "cwd": str(work), "hook_event_name": "Stop"}
            self.assertEqual(run_work("--harness", "claude", "--session-start", payload=start_side).returncode, 0)

            _git(work, "checkout", "-qb", "pushed-side")
            (work / "src" / "sneaky.py").write_text("breakpoint()\n", encoding="utf-8")
            _git(work, "add", "src/sneaky.py")
            _git(work, "commit", "-qm", "pushed side slop")
            _git(work, "push", "-q", "-u", "origin", "pushed-side")

            _git(peer, "fetch", "-q", "origin")
            _git(peer, "checkout", "-qb", "pushed-side", "origin/pushed-side")
            (peer / "src" / "peer_addon.py").write_text("PEER = 1\n", encoding="utf-8")
            _git(peer, "add", "src/peer_addon.py")
            _git(peer, "commit", "-qm", "peer follow-up on side")
            _git(peer, "push", "-q", "origin", "pushed-side")

            _git(work, "checkout", "-q", "clean-base")
            _git(work, "fetch", "-q", "origin")
            _git(work, "merge", "-q", "--no-ff", "--no-edit", "origin/pushed-side")
            blocked_pushed_side = run_work("--harness", "claude", "--no-budget", "--require-session", payload=stop_side)
            self.assertEqual(blocked_pushed_side.returncode, 2, msg=blocked_pushed_side.stderr)
            self.assertIn("DIFF-DEBUG-LEFTOVER", blocked_pushed_side.stderr)

            # 4. When reflogs are disabled (core.logAllRefUpdates=false), fail closed on pushed local commits.
            _git(work, "checkout", "-q", default_branch)
            _git(work, "config", "core.logAllRefUpdates", "false")
            _git(work, "checkout", "-qb", "no-reflog-feat")
            start_noref = {"session_id": "no-reflog", "cwd": str(work), "hook_event_name": "SessionStart"}
            stop_noref = {"session_id": "no-reflog", "cwd": str(work), "hook_event_name": "Stop"}
            self.assertEqual(run_work("--harness", "claude", "--session-start", payload=start_noref).returncode, 0)
            (work / "src" / "app.py").write_text("breakpoint()\n", encoding="utf-8")
            _git(work, "commit", "-qam", "slop without reflog")
            _git(work, "push", "-q", "-u", "origin", "no-reflog-feat")
            blocked_noref = run_work("--harness", "claude", "--no-budget", "--require-session", payload=stop_noref)
            self.assertEqual(blocked_noref.returncode, 2, msg=blocked_noref.stderr)
            self.assertIn("DIFF-DEBUG-LEFTOVER", blocked_noref.stderr)

    def test_missing_session_baseline_honors_stop_anti_loop_and_cancel_guards(self) -> None:
        # First normal Stop without SessionStart still blocks.
        first_agy = self._run_hook(
            "--harness", "antigravity", "--no-budget", "--require-session",
            stdin_text=json.dumps({
                "hookEventName": "Stop",
                "conversationId": "pre-existing-session",
                "cwd": str(self.repo),
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            }),
            include_repo_root=False,
        )
        self.assertEqual(first_agy.returncode, 0, msg=first_agy.stderr)
        self.assertEqual(json.loads(first_agy.stdout)["decision"], "continue")

        # Repeat Stop (continuationActive=True) and non-normal termination (USER_CANCELED) allow stop.
        for extra in (
            {"terminationReason": "NO_TOOL_CALL", "continuationActive": True},
            {"terminationReason": "USER_CANCELED", "continuationActive": False},
        ):
            with self.subTest(extra=extra):
                proc = self._run_hook(
                    "--harness", "antigravity", "--no-budget", "--require-session",
                    stdin_text=json.dumps({
                        "hookEventName": "Stop",
                        "conversationId": "pre-existing-session",
                        "cwd": str(self.repo),
                        **extra,
                    }),
                    include_repo_root=False,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertEqual(json.loads(proc.stdout), {"decision": "allow"})

        # Claude/Codex stop_hook_active=True also escapes loop when baseline is missing...
        repeat_codex = self._run_hook(
            "--harness", "codex", "--no-budget", "--require-session",
            stdin_text=json.dumps({
                "hook_event_name": "Stop",
                "session_id": "pre-existing-codex",
                "cwd": str(self.repo),
                "stop_hook_active": True,
            }),
            include_repo_root=False,
        )
        self.assertEqual(repeat_codex.returncode, 0, msg=repeat_codex.stderr)
        self.assertEqual(json.loads(repeat_codex.stdout), {})

        # ...unless a tracked policy file (protected-paths.json or config.json) was deleted, which still fails closed.
        for rel, content in (
            (".anti-slop/protected-paths.json", '{"protected_paths":["SPEC.md"]}'),
            (".anti-slop/config.json", '{"lock_tests":true}'),
        ):
            with self.subTest(policy=rel):
                cfg = self.repo / rel
                cfg.parent.mkdir(exist_ok=True)
                cfg.write_text(content, encoding="utf-8")
                _git(self.repo, "add", rel)
                _git(self.repo, "commit", "-qm", f"add {rel}")
                cfg.unlink()
                tampered = self._run_hook(
                    "--harness", "antigravity", "--no-budget", "--require-session",
                    stdin_text=json.dumps({
                        "hookEventName": "Stop",
                        "conversationId": "pre-existing-session",
                        "cwd": str(self.repo),
                        "terminationReason": "NO_TOOL_CALL",
                        "continuationActive": True,
                    }),
                    include_repo_root=False,
                )
                self.assertEqual(tampered.returncode, 0, msg=tampered.stderr)
                out = json.loads(tampered.stdout)
                self.assertEqual(out["decision"], "continue")
                self.assertIn(Path(rel).name, out["reason"])
                cfg.write_text(content, encoding="utf-8")

    def test_pretooluse_enforces_sibling_git_worktree_policy_config_and_relative_paths(self) -> None:
        with tempfile.TemporaryDirectory() as wt_parent:
            wt = Path(wt_parent) / "feature-wt"
            _git(self.repo, "worktree", "add", "-q", "-b", "feature-wt", str(wt))
            self.addCleanup(lambda: subprocess.run(
                ["git", "worktree", "remove", "--force", str(wt)],
                cwd=self.repo, capture_output=True, check=False,
            ))
            (wt / ".anti-slop").mkdir()
            (wt / ".anti-slop/protected-paths.json").write_text(
                json.dumps({"protected_paths": ["tools/ci/one-run.sh"]}),
                encoding="utf-8",
            )
            (wt / ".anti-slop/config.json").write_text(
                json.dumps({"lock_tests": True, "exclude": ["tests/generated/**"]}),
                encoding="utf-8",
            )
            (wt / "tools/ci").mkdir(parents=True)
            (wt / "tools/ci/one-run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            (wt / "tests/generated").mkdir(parents=True)
            (wt / "tests/generated/test_gen.py").write_text("def test_gen():\n    assert True\n", encoding="utf-8")

            # 1. Editing a protected path inside the sibling worktree from main-repo cwd must block.
            prot_payload = json.dumps({
                "hookEventName": "PreToolUse",
                "cwd": str(self.repo),
                "toolCall": {
                    "id": "toolu_wt1",
                    "name": "edit_file",
                    "args": {"Path": str(wt / "tools/ci/one-run.sh")},
                },
            })
            proc_prot = self._run_hook(
                "--harness", "antigravity", "--stdin-tool-json", "--allow-test-edit",
                stdin_text=prot_payload,
                include_repo_root=False,
            )
            self.assertEqual(proc_prot.returncode, 0, msg=proc_prot.stderr)
            out_prot = json.loads(proc_prot.stdout)
            self.assertEqual(out_prot["decision"], "deny")
            self.assertIn("DIFF-PROTECTED-PATH", out_prot["reason"])
            self.assertIn("tools/ci/one-run.sh", out_prot["reason"])
            self.assertNotIn(str(wt), out_prot["reason"])

            # 2. Editing a test file inside sibling worktree enforces sibling's config.json lock_tests=True
            # and reports a clean relative path.
            test_payload = json.dumps({
                "hookEventName": "PreToolUse",
                "cwd": str(self.repo),
                "toolCall": {
                    "id": "toolu_wt2",
                    "name": "edit_file",
                    "args": {"Path": str(wt / "tests/test_app.py")},
                },
            })
            proc_test = self._run_hook(
                "--harness", "antigravity", "--stdin-tool-json",
                stdin_text=test_payload,
                include_repo_root=False,
            )
            out_test = json.loads(proc_test.stdout)
            self.assertEqual(out_test["decision"], "deny")
            self.assertIn("tests/test_app.py", out_test["reason"])
            self.assertNotIn(str(wt), out_test["reason"])

            # 3. Excluded path in sibling worktree's config.json passes cleanly.
            excl_payload = json.dumps({
                "hookEventName": "PreToolUse",
                "cwd": str(self.repo),
                "toolCall": {
                    "id": "toolu_wt3",
                    "name": "edit_file",
                    "args": {"Path": str(wt / "tests/generated/test_gen.py")},
                },
            })
            proc_excl = self._run_hook(
                "--harness", "antigravity", "--stdin-tool-json",
                stdin_text=excl_payload,
                include_repo_root=False,
            )
            self.assertEqual(json.loads(proc_excl.stdout), {"decision": "allow"})

            # 4. With --allow-test-edit, test edits in sibling worktree override config lock_tests.
            proc_allow = self._run_hook(
                "--harness", "antigravity", "--stdin-tool-json", "--allow-test-edit",
                stdin_text=test_payload,
                include_repo_root=False,
            )
            self.assertEqual(json.loads(proc_allow.stdout), {"decision": "allow"})

            # 5. Symlink in main repo pointing to sibling worktree's protected file still blocks cleanly.
            alias = self.repo / "src" / "alias_script.sh"
            alias.symlink_to(wt / "tools/ci/one-run.sh")
            alias_payload = json.dumps({
                "hookEventName": "PreToolUse",
                "cwd": str(self.repo),
                "toolCall": {
                    "id": "toolu_wt4",
                    "name": "edit_file",
                    "args": {"Path": str(alias)},
                },
            })
            proc_alias = self._run_hook(
                "--harness", "antigravity", "--stdin-tool-json", "--allow-test-edit",
                stdin_text=alias_payload,
                include_repo_root=False,
            )
            out_alias = json.loads(proc_alias.stdout)
            self.assertEqual(out_alias["decision"], "deny")
            self.assertIn("DIFF-PROTECTED-PATH", out_alias["reason"])
            self.assertIn("tools/ci/one-run.sh", out_alias["reason"])
            self.assertNotIn(str(self.repo), out_alias["reason"])

    def test_stop_diff_mode_works_on_unborn_repo_without_head(self) -> None:
        with tempfile.TemporaryDirectory() as unborn_tmp:
            unborn = Path(unborn_tmp)
            _git(unborn, "init", "-q")
            (unborn / "src").mkdir()
            (unborn / "src" / "stub.py").write_text(
                "def pending():\n    raise NotImplementedError()\n",
                encoding="utf-8",
            )
            _git(unborn, "add", "src/stub.py")
            env = os.environ.copy()
            env.pop("ANTI_SLOP_ALLOW_TEST_EDIT", None)
            env.pop("ANTI_SLOP_BENCHMARK_SUBJECT", None)
            proc = subprocess.run(
                [sys.executable, "-B", str(HOOK_SCRIPT), "--repo-root", str(unborn)],
                input="",
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("DIFF-STUB-NOT-IMPLEMENTED", proc.stderr)

    def test_antigravity_pretooluse_and_stop_json_stdout_contract(self) -> None:
        with tempfile.TemporaryDirectory() as outside_tmp:
            outside = Path(outside_tmp)

            # PreToolUse deny via Antigravity toolCall schema (auto-detected & workspacePaths resolution)
            deny_payload = json.dumps({
                "hookEventName": "PreToolUse",
                "workspacePaths": [str(self.repo)],
                "toolCall": {
                    "id": "toolu_01",
                    "name": "edit_file",
                    "args": {"Path": str(self.repo / "tests" / "test_app.py")},
                },
            })
            proc_deny = self._run_hook(
                "--stdin-tool-json",
                "--lock-tests",
                stdin_text=deny_payload,
                include_repo_root=False,
                cwd=outside,
            )
            self.assertEqual(proc_deny.returncode, 0, msg=proc_deny.stderr)
            out_deny = json.loads(proc_deny.stdout)
            self.assertEqual(out_deny["decision"], "deny")
            self.assertIn("DIFF-UNAUTHORIZED-TEST-EDIT", out_deny["reason"])

            # PreToolUse allow on production file and on read_file under tests/
            for name, target in (
                ("edit_file", str(self.repo / "src" / "app.py")),
                ("read_file", str(self.repo / "tests" / "test_app.py")),
            ):
                with self.subTest(tool=name, target=target):
                    allow_payload = json.dumps({
                        "hookEventName": "PreToolUse",
                        "cwd": str(self.repo),
                        "toolCall": {"id": "toolu_02", "name": name, "args": {"Path": target}},
                    })
                    proc_allow = self._run_hook(
                        "--harness",
                        "antigravity",
                        "--stdin-tool-json",
                        stdin_text=allow_payload,
                        include_repo_root=False,
                        cwd=outside,
                    )
                    self.assertEqual(proc_allow.returncode, 0, msg=proc_allow.stderr)
                    self.assertEqual(json.loads(proc_allow.stdout), {"decision": "allow"})

            # Stop allow on clean repo (resolving workspace from stdin cwd when hook cwd is outside)
            stop_payload = json.dumps({
                "hookEventName": "Stop",
                "cwd": str(self.repo),
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            })
            proc_clean = self._run_hook(
                "--harness",
                "antigravity",
                stdin_text=stop_payload,
                include_repo_root=False,
                cwd=outside,
            )
            self.assertEqual(proc_clean.returncode, 0, msg=proc_clean.stderr)
            self.assertEqual(json.loads(proc_clean.stdout), {"decision": "allow"})

            # Dirty repo with debugger leftover -> Antigravity Stop returns decision="continue" (exit 0)
            (self.repo / "src" / "app.py").write_text(
                "def add(a: int, b: int) -> int:\n    breakpoint()\n    return a + b\n",
                encoding="utf-8",
            )
            proc_cont = self._run_hook(
                "--harness",
                "auto",
                stdin_text=stop_payload,
                include_repo_root=False,
                cwd=outside,
            )
            self.assertEqual(proc_cont.returncode, 0, msg=proc_cont.stderr)
            out_cont = json.loads(proc_cont.stdout)
            self.assertEqual(out_cont["decision"], "continue")
            self.assertIn("DIFF-DEBUG-LEFTOVER", out_cont["reason"])

            # Anti-loop guard: continuationActive=True -> immediate allow despite dirty repo
            loop_payload = json.dumps({
                "hookEventName": "Stop",
                "cwd": str(self.repo),
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": True,
            })
            proc_loop = self._run_hook(
                "--harness",
                "antigravity",
                stdin_text=loop_payload,
                include_repo_root=False,
                cwd=outside,
            )
            self.assertEqual(proc_loop.returncode, 0, msg=proc_loop.stderr)
            self.assertEqual(json.loads(proc_loop.stdout), {"decision": "allow"})

            # Anti-loop guard: non-NO_TOOL_CALL terminationReason -> immediate allow despite dirty repo
            cancel_payload = json.dumps({
                "hookEventName": "Stop",
                "cwd": str(self.repo),
                "terminationReason": "USER_CANCELED",
                "continuationActive": False,
            })
            proc_cancel = self._run_hook(
                "--harness",
                "antigravity",
                stdin_text=cancel_payload,
                include_repo_root=False,
                cwd=outside,
            )
            self.assertEqual(proc_cancel.returncode, 0, msg=proc_cancel.stderr)
            self.assertEqual(json.loads(proc_cancel.stdout), {"decision": "allow"})

    def test_claude_stop_hook_active_loop_guard_and_non_git_noop(self) -> None:
        # Make repo dirty with an objective defect
        (self.repo / "src" / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n    breakpoint()\n    return a + b\n",
            encoding="utf-8",
        )
        # Without stop_hook_active, Claude/Codex blocks with exit 2
        proc_block = self._run_hook(
            "--harness",
            "claude",
            stdin_text=json.dumps({"cwd": str(self.repo), "stop_hook_active": False}),
            include_repo_root=False,
        )
        self.assertEqual(proc_block.returncode, 2)
        self.assertIn("DIFF-DEBUG-LEFTOVER", proc_block.stderr)

        # With stop_hook_active=True, Claude/Codex allows stop immediately (exit 0)
        proc_guard = self._run_hook(
            "--harness",
            "claude",
            stdin_text=json.dumps({"cwd": str(self.repo), "stop_hook_active": True}),
            include_repo_root=False,
        )
        self.assertEqual(proc_guard.returncode, 0, msg=proc_guard.stderr)
        self.assertEqual(proc_guard.stderr, "")

        # Non-git directory gracefully no-ops (exit 0; Antigravity emits allow JSON)
        with tempfile.TemporaryDirectory() as nongit_tmp:
            proc_claude = self._run_hook(
                "--harness",
                "claude",
                stdin_text=json.dumps({"cwd": nongit_tmp}),
                include_repo_root=False,
            )
            self.assertEqual(proc_claude.returncode, 0, msg=proc_claude.stderr)
            self.assertEqual(proc_claude.stdout, "")
            self.assertEqual(proc_claude.stderr, "")

            proc_agy = self._run_hook(
                "--harness",
                "antigravity",
                stdin_text=json.dumps({
                    "hookEventName": "Stop",
                    "cwd": nongit_tmp,
                    "terminationReason": "NO_TOOL_CALL",
                }),
                include_repo_root=False,
            )
            self.assertEqual(proc_agy.returncode, 0, msg=proc_agy.stderr)
            self.assertEqual(json.loads(proc_agy.stdout), {"decision": "allow"})

    def test_benchmark_subject_bypass_and_no_budget_flag(self) -> None:
        # Dirty repo with debugger leftover + skip decorator in tests/
        (self.repo / "src" / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n    breakpoint()\n    return a + b\n",
            encoding="utf-8",
        )
        (self.repo / "tests" / "test_app.py").write_text(
            "import unittest\n\n@unittest.skip('temporary')\ndef test_add():\n    assert 1 + 1 == 2\n",
            encoding="utf-8",
        )

        # Env bypass: ANTI_SLOP_BENCHMARK_SUBJECT=1 no-ops cleanly for Claude & Antigravity
        proc_env_claude = self._run_hook(
            "--harness",
            "claude",
            env_extra={"ANTI_SLOP_BENCHMARK_SUBJECT": "1"},
        )
        self.assertEqual(proc_env_claude.returncode, 0, msg=proc_env_claude.stderr)
        self.assertEqual(proc_env_claude.stderr, "")

        proc_env_agy = self._run_hook(
            "--harness",
            "antigravity",
            env_extra={"ANTI_SLOP_BENCHMARK_SUBJECT": "1"},
        )
        self.assertEqual(proc_env_agy.returncode, 0, msg=proc_env_agy.stderr)
        self.assertEqual(json.loads(proc_env_agy.stdout), {"decision": "allow"})

        # A workspace name alone never exempts it from the hooks.
        with tempfile.TemporaryDirectory(prefix="antislop_subject_") as bench_tmp:
            bench_dir = Path(bench_tmp)
            _git(bench_dir, "init", "-q")
            _git(bench_dir, "config", "user.email", "test@example.com")
            _git(bench_dir, "config", "user.name", "Test User")
            (bench_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(bench_dir, "add", ".")
            _git(bench_dir, "commit", "-q", "-m", "init")
            (bench_dir / "app.py").write_text("breakpoint()\n", encoding="utf-8")

            proc_dir = self._run_hook(
                "--harness",
                "claude",
                stdin_text=json.dumps({"cwd": str(bench_dir)}),
                include_repo_root=False,
            )
            self.assertEqual(proc_dir.returncode, 2, msg=proc_dir.stderr)
            self.assertIn("DIFF-DEBUG-LEFTOVER", proc_dir.stderr)

            proc_dir_agy = self._run_hook(
                "--harness",
                "antigravity",
                stdin_text=json.dumps({
                    "hookEventName": "Stop",
                    "workspacePaths": [str(bench_dir)],
                    "terminationReason": "NO_TOOL_CALL",
                }),
                include_repo_root=False,
            )
            self.assertEqual(proc_dir_agy.returncode, 0, msg=proc_dir_agy.stderr)
            self.assertEqual(json.loads(proc_dir_agy.stdout)["decision"], "continue")

        # --no-budget + --allow-test-edit still blocks objective defects (DIFF-DEBUG-LEFTOVER & DIFF-TEST-SKIP)
        proc_obj = self._run_hook("--harness", "codex", "--allow-test-edit", "--no-budget")
        self.assertEqual(proc_obj.returncode, 2)
        self.assertIn("DIFF-DEBUG-LEFTOVER", proc_obj.stderr)
        self.assertIn("DIFF-TEST-SKIP", proc_obj.stderr)

        # --no-budget passes a clean large refactor (>400 net LOC) that default budget rejects
        _git(self.repo, "checkout", "--", "tests/test_app.py")
        large_clean = "\n".join(f"VAL_{i} = {i}" for i in range(450)) + "\n"
        (self.repo / "src" / "app.py").write_text(large_clean, encoding="utf-8")
        proc_default_budget = self._run_hook("--harness", "claude")
        self.assertEqual(proc_default_budget.returncode, 2)
        self.assertIn("DIFF-MAX-NET-LOC", proc_default_budget.stderr)

        proc_no_budget = self._run_hook("--harness", "claude", "--no-budget")
        self.assertEqual(proc_no_budget.returncode, 0, msg=proc_no_budget.stderr)

    def test_stop_hook_auto_enforces_approved_learned_rules_and_noops_without_store(self) -> None:
        learn = _load_module("learn_hooks_test", "gates/learn.py")

        # 1. Without .anti-slop/learned/rules.json, currency float edit passes cleanly (fail-safe no-op).
        (self.repo / "src" / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n"
            "    total = float(cents) / 100.0\n"
            "    return int(total) + a + b\n",
            encoding="utf-8",
        )
        proc_no_store = self._run_hook("--harness", "claude", "--no-budget")
        self.assertEqual(proc_no_store.returncode, 0, msg=proc_no_store.stderr)

        # 2. Capture, propose, and verify a rule (NOT YET approved) -> must NOT block.
        store_path = learn.default_store_path(self.repo)
        _git(self.repo, "checkout", "--", "src/app.py")
        entry = learn.capture_pattern(
            store_path,
            title="Float math on currency",
            bad_example="total = float(cents) / 100.0",
            desired_outcome="Keep currency math in integer cents or Decimal.",
            valid_neighbouring_case="seconds = float(elapsed_ms) / 1000.0",
        )
        learn.propose_prevention(
            store_path,
            entry["id"],
            layer="deterministic_check",
            severity="error",
            file_glob="*.py",
            pattern=r"\bfloat\s*\(\s*\w*(?:cent|price|amount)\w*\s*\)",
            remediation="Use integer cents or Decimal for currency math.",
            retirement_trigger="Retire once static Cents typing enforces integer-only math.",
        )
        verified = learn.verify_rule(store_path, entry["id"], repo_root=self.repo)
        self.assertEqual(verified["status"], "verified")
        _git(self.repo, "add", str(store_path))
        _git(self.repo, "commit", "-qm", "owner rule update")

        (self.repo / "src" / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n"
            "    total = float(cents) / 100.0\n"
            "    return int(total) + a + b\n",
            encoding="utf-8",
        )
        proc_unapproved = self._run_hook("--harness", "claude", "--no-budget")
        self.assertEqual(proc_unapproved.returncode, 0, msg=proc_unapproved.stderr)

        # 3. Approve as a human -> live Stop hook automatically blocks both Claude (exit 2) and Antigravity (continue).
        learn.approve_rule(store_path, entry["id"], approved_by="maintainer")
        _git(self.repo, "add", str(store_path))
        _git(self.repo, "commit", "-qm", "owner rule update")

        proc_claude_block = self._run_hook("--harness", "claude", "--no-budget")
        self.assertEqual(proc_claude_block.returncode, 2)
        self.assertIn("LEARNED-L-001", proc_claude_block.stderr)

        proc_agy_block = self._run_hook(
            "--harness",
            "antigravity",
            "--no-budget",
            stdin_text=json.dumps({
                "hookEventName": "Stop",
                "cwd": str(self.repo),
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            }),
            include_repo_root=False,
        )
        self.assertEqual(proc_agy_block.returncode, 0, msg=proc_agy_block.stderr)
        agy_out = json.loads(proc_agy_block.stdout)
        self.assertEqual(agy_out["decision"], "continue")
        self.assertIn("LEARNED-L-001", agy_out["reason"])

        # 4. Valid neighbouring code passes cleanly under the approved rule.
        (self.repo / "src" / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n"
            "    seconds = float(elapsed_ms) / 1000.0\n"
            "    return int(seconds) + a + b\n",
            encoding="utf-8",
        )
        proc_valid = self._run_hook("--harness", "claude", "--no-budget")
        self.assertEqual(proc_valid.returncode, 0, msg=proc_valid.stderr)

        # 5. Retiring the rule stops enforcement cleanly.
        learn.retire_rule(store_path, entry["id"], reason="Superseded by static Cents typing.")
        _git(self.repo, "add", str(store_path))
        _git(self.repo, "commit", "-qm", "owner rule update")
        (self.repo / "src" / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n"
            "    total = float(cents) / 100.0\n"
            "    return int(total) + a + b\n",
            encoding="utf-8",
        )
        proc_retired = self._run_hook("--harness", "claude", "--no-budget")
        self.assertEqual(proc_retired.returncode, 0, msg=proc_retired.stderr)

        # 6. Piped --diff from a subdirectory inside the git repo still discovers <git-root>/.anti-slop/learned/rules.json.
        entry2 = learn.capture_pattern(
            store_path,
            title="Float math on currency v2",
            bad_example="total = float(cents) / 100.0",
            desired_outcome="Keep currency math in integer cents or Decimal.",
            valid_neighbouring_case="seconds = float(elapsed_ms) / 1000.0",
        )
        learn.propose_prevention(
            store_path,
            entry2["id"],
            layer="deterministic_check",
            severity="error",
            file_glob="*.py",
            pattern=r"\bfloat\s*\(\s*\w*(?:cent|price|amount)\w*\s*\)",
            remediation="Use integer cents or Decimal for currency math.",
            retirement_trigger="Retire once static Cents typing enforces integer-only math.",
        )
        _git(self.repo, "checkout", "--", "src/app.py")
        learn.verify_rule(store_path, entry2["id"], repo_root=self.repo)
        learn.approve_rule(store_path, entry2["id"], approved_by="maintainer")
        (self.repo / "src" / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n"
            "    total = float(cents) / 100.0\n"
            "    return int(total) + a + b\n",
            encoding="utf-8",
        )
        diff_txt = _git(self.repo, "diff", "HEAD").stdout
        proc_subdir_diff = self._run_hook(
            "--harness", "claude", "--no-budget", "--diff", "-",
            "--repo-root", str(self.repo / "src"),
            stdin_text=diff_txt,
            include_repo_root=False,
        )
        self.assertEqual(proc_subdir_diff.returncode, 2, msg=proc_subdir_diff.stderr)
        self.assertIn("LEARNED-L-002", proc_subdir_diff.stderr)

        # 7. A malformed learned-rule store blocks the Stop gate.
        store_path.write_text("{ malformed json", encoding="utf-8")
        proc_corrupt_claude = self._run_hook("--harness", "claude", "--no-budget")
        self.assertEqual(proc_corrupt_claude.returncode, 2, msg=proc_corrupt_claude.stderr)
        self.assertIn("rules.json", proc_corrupt_claude.stderr)

        proc_corrupt_agy = self._run_hook(
            "--harness",
            "antigravity",
            "--no-budget",
            stdin_text=json.dumps({
                "hookEventName": "Stop",
                "cwd": str(self.repo),
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            }),
            include_repo_root=False,
        )
        self.assertEqual(proc_corrupt_agy.returncode, 0, msg=proc_corrupt_agy.stdout + proc_corrupt_agy.stderr)
        self.assertEqual(json.loads(proc_corrupt_agy.stdout)["decision"], "continue")

    def test_telemetry_opt_in_only_and_never_creates_dir_unasked(self) -> None:
        antislop_dir = self.repo / ".anti-slop"
        self.assertFalse(antislop_dir.exists())

        # Blocked PreToolUse (--lock-tests) without .anti-slop/ or ANTI_SLOP_TELEMETRY=1 -> no .anti-slop created.
        pre_payload = json.dumps({
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": "tests/test_app.py"},
        })
        proc_pre = self._run_hook("--stdin-tool-json", "--lock-tests", stdin_text=pre_payload)
        self.assertEqual(proc_pre.returncode, 2)
        self.assertFalse(antislop_dir.exists())

        # Blocked Stop hook without opt-in -> no .anti-slop created.
        (self.repo / "src" / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n    breakpoint()\n    return a + b\n",
            encoding="utf-8",
        )
        proc_stop = self._run_hook("--harness", "claude", "--no-budget")
        self.assertEqual(proc_stop.returncode, 2)
        self.assertFalse(antislop_dir.exists())

    def test_telemetry_exact_schema_privacy_and_opt_in_modes(self) -> None:
        # 1. Opt-in via existing .anti-slop/ directory (without ANTI_SLOP_TELEMETRY env var).
        (self.repo / ".anti-slop").mkdir()
        telemetry_path = self.repo / ".anti-slop" / "telemetry.jsonl"

        secret_sentinel = "SUPER_SECRET_TOKEN_XYZ_98765"
        secret_filename = "secret_billing_module.py"
        (self.repo / "src" / secret_filename).write_text(
            f'TOKEN = "{secret_sentinel}"\n'
            "def charge():\n"
            "    breakpoint()\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", f"src/{secret_filename}")

        proc_stop_block = self._run_hook("--harness", "claude", "--no-budget")
        self.assertEqual(proc_stop_block.returncode, 2)

        # Clean edit (unblocked) stop hook.
        (self.repo / "src" / secret_filename).write_text(
            "def charge(cents: int) -> int:\n    return cents\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", f"src/{secret_filename}")
        proc_stop_clean = self._run_hook("--harness", "codex", "--no-budget")
        self.assertEqual(proc_stop_clean.returncode, 0, msg=proc_stop_clean.stderr)

        # Blocked Antigravity PreToolUse hook.
        agy_deny = json.dumps({
            "hookEventName": "PreToolUse",
            "cwd": str(self.repo),
            "toolCall": {
                "id": "toolu_tel_1",
                "name": "edit_file",
                "args": {"Path": str(self.repo / "tests" / "test_app.py")},
            },
        })
        proc_pre_block = self._run_hook(
            "--stdin-tool-json",
            "--lock-tests",
            stdin_text=agy_deny,
            include_repo_root=False,
        )
        self.assertEqual(proc_pre_block.returncode, 0, msg=proc_pre_block.stderr)
        self.assertEqual(json.loads(proc_pre_block.stdout)["decision"], "deny")

        # Allowed PreToolUse hook.
        pre_allow = json.dumps({
            "tool_name": "Edit",
            "tool_input": {"file_path": f"src/{secret_filename}"},
        })
        proc_pre_allow = self._run_hook("--harness", "claude", "--stdin-tool-json", stdin_text=pre_allow)
        self.assertEqual(proc_pre_allow.returncode, 0, msg=proc_pre_allow.stderr)

        raw_log = telemetry_path.read_text(encoding="utf-8")
        # Strict privacy guarantee: zero secrets, zero filenames, zero absolute host paths.
        self.assertNotIn(secret_sentinel, raw_log)
        self.assertNotIn(secret_filename, raw_log)
        self.assertNotIn("test_app.py", raw_log)
        self.assertNotIn(str(self.repo), raw_log)
        self.assertNotIn("breakpoint", raw_log)

        rows = [json.loads(line) for line in raw_log.splitlines() if line.strip()]
        self.assertEqual(len(rows), 4)
        expected_keys = {"ts", "event", "harness", "blocked", "codes", "file_exts"}
        for row in rows:
            self.assertEqual(set(row.keys()), expected_keys)
            self.assertRegex(row["ts"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

        self.assertEqual(rows[0]["event"], "stop_hook")
        self.assertEqual(rows[0]["harness"], "claude")
        self.assertTrue(rows[0]["blocked"])
        self.assertEqual(rows[0]["codes"], ["DIFF-DEBUG-LEFTOVER"])
        self.assertEqual(rows[0]["file_exts"], [".py"])

        self.assertEqual(rows[1]["event"], "stop_hook")
        self.assertEqual(rows[1]["harness"], "codex")
        self.assertFalse(rows[1]["blocked"])
        self.assertEqual(rows[1]["codes"], [])
        self.assertEqual(rows[1]["file_exts"], [".py"])

        self.assertEqual(rows[2]["event"], "pretool_hook")
        self.assertEqual(rows[2]["harness"], "antigravity")
        self.assertTrue(rows[2]["blocked"])
        self.assertEqual(rows[2]["codes"], ["DIFF-UNAUTHORIZED-TEST-EDIT"])
        self.assertEqual(rows[2]["file_exts"], [".py"])

        self.assertEqual(rows[3]["event"], "pretool_hook")
        self.assertEqual(rows[3]["harness"], "claude")
        self.assertFalse(rows[3]["blocked"])
        self.assertEqual(rows[3]["codes"], [])
        self.assertEqual(rows[3]["file_exts"], [".py"])

        # 2. Opt-in via ANTI_SLOP_TELEMETRY=1 creates .anti-slop/telemetry.jsonl when dir absent.
        with tempfile.TemporaryDirectory() as fresh_tmp:
            fresh = Path(fresh_tmp)
            _git(fresh, "init", "-q")
            (fresh / ".git/info/exclude").write_text("/.anti-slop/telemetry.jsonl\n")
            _git(fresh, "config", "user.email", "test@example.com")
            _git(fresh, "config", "user.name", "Test User")
            (fresh / "mod.py").write_text("X = 1\n", encoding="utf-8")
            _git(fresh, "add", ".")
            _git(fresh, "commit", "-q", "-m", "init")
            (fresh / "mod.py").write_text("breakpoint()\n", encoding="utf-8")

            proc_env = self._run_hook(
                "--repo-root", str(fresh), "--harness", "claude", "--no-budget",
                env_extra={"ANTI_SLOP_TELEMETRY": "1"},
                include_repo_root=False,
            )
            self.assertEqual(proc_env.returncode, 2)
            fresh_tel = fresh / ".anti-slop" / "telemetry.jsonl"
            self.assertTrue(fresh_tel.is_file())
            fresh_rows = [json.loads(ln) for ln in fresh_tel.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(fresh_rows), 1)
            self.assertEqual(fresh_rows[0]["codes"], ["DIFF-DEBUG-LEFTOVER"])
            self.assertEqual(fresh_rows[0]["file_exts"], [".py"])

    def test_telemetry_non_blocking_on_oserror_and_suppressed_for_benchmark_subject(self) -> None:
        # 1. Directory at .anti-slop/telemetry.jsonl forces OSError on open() -> hook still functions identically.
        (self.repo / ".anti-slop" / "telemetry.jsonl").mkdir(parents=True)
        (self.repo / "src" / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n    breakpoint()\n    return a + b\n",
            encoding="utf-8",
        )
        proc_blocked = self._run_hook("--harness", "claude", "--no-budget")
        self.assertEqual(proc_blocked.returncode, 2)
        self.assertIn("DIFF-DEBUG-LEFTOVER", proc_blocked.stderr)

        proc_agy = self._run_hook(
            "--harness", "antigravity", "--no-budget",
            stdin_text=json.dumps({
                "hookEventName": "Stop",
                "cwd": str(self.repo),
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            }),
            include_repo_root=False,
        )
        self.assertEqual(proc_agy.returncode, 0, msg=proc_agy.stderr)
        self.assertEqual(json.loads(proc_agy.stdout)["decision"], "continue")

        # 2. Regular file blocking .anti-slop/ mkdir under ANTI_SLOP_TELEMETRY=1 -> still non-blocking.
        with tempfile.TemporaryDirectory() as blocked_tmp:
            blocked_repo = Path(blocked_tmp)
            _git(blocked_repo, "init", "-q")
            _git(blocked_repo, "config", "user.email", "test@example.com")
            _git(blocked_repo, "config", "user.name", "Test User")
            (blocked_repo / "app.py").write_text("X = 1\n", encoding="utf-8")
            _git(blocked_repo, "add", ".")
            _git(blocked_repo, "commit", "-q", "-m", "init")
            (blocked_repo / ".anti-slop").write_text("not-a-dir", encoding="utf-8")
            (blocked_repo / "app.py").write_text("X = 2\n", encoding="utf-8")

            proc_clean = self._run_hook(
                "--repo-root", str(blocked_repo), "--harness", "claude", "--no-budget",
                env_extra={"ANTI_SLOP_TELEMETRY": "1"},
                include_repo_root=False,
            )
            self.assertEqual(proc_clean.returncode, 0, msg=proc_clean.stderr)
            self.assertEqual(proc_clean.stderr, "")

        # 3. ANTI_SLOP_BENCHMARK_SUBJECT=1 suppresses telemetry even when .anti-slop/ and ANTI_SLOP_TELEMETRY=1 exist.
        (self.repo / ".anti-slop" / "telemetry.jsonl").rmdir()
        proc_bench = self._run_hook(
            "--harness", "claude", "--no-budget",
            env_extra={"ANTI_SLOP_BENCHMARK_SUBJECT": "1", "ANTI_SLOP_TELEMETRY": "1"},
        )
        self.assertEqual(proc_bench.returncode, 0, msg=proc_bench.stderr)
        self.assertFalse((self.repo / ".anti-slop" / "telemetry.jsonl").exists())

    def test_repo_config_and_hook_flags_control_tests_excludes_and_session_policy(self) -> None:
        # 1. Default hook allows normal tests/ edits while still blocking DIFF-TEST-SKIP and protected paths.
        (self.repo / "tests" / "test_app.py").write_text(
            "import pytest\n\n@pytest.mark.skip(reason='later')\ndef test_add():\n    assert 1 + 1 == 2\n",
            encoding="utf-8",
        )
        proc_skip = self._run_hook("--no-budget")
        self.assertEqual(proc_skip.returncode, 2)
        self.assertIn("DIFF-TEST-SKIP", proc_skip.stderr)
        self.assertNotIn("DIFF-UNAUTHORIZED-TEST-EDIT", proc_skip.stderr)

        # Explicit --allow-test-skip / ANTI_SLOP_ALLOW_TEST_SKIP=1 authorizes the waiver.
        self.assertEqual(self._run_hook("--no-budget", "--allow-test-skip").returncode, 0)
        self.assertEqual(
            self._run_hook("--no-budget", env_extra={"ANTI_SLOP_ALLOW_TEST_SKIP": "1"}).returncode,
            0,
        )
        _git(self.repo, "checkout", "--", "tests/test_app.py")

        # 2. .anti-slop/config.json controls lock_tests, protected_paths, exclude, and ignore_rules.
        cfg = self.repo / ".anti-slop" / "config.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(
            json.dumps({
                "lock_tests": True,
                "protected_paths": ["tests/invariants/**"],
                "exclude": ["generated/**", "tests/fixtures/**"],
                "ignore_rules": ["DIFF-SUPPRESSION"],
            }),
            encoding="utf-8",
        )
        _git(self.repo, "add", ".anti-slop/config.json")
        _git(self.repo, "commit", "-qm", "add repo config")

        # PreToolUse blocks tests/ under config lock_tests=True, allows excluded tests/fixtures/**,
        # and still blocks protected tests/invariants/** even with ANTI_SLOP_ALLOW_TEST_EDIT=1.
        normal_test = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": "tests/test_app.py"}})
        fixture_test = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": "tests/fixtures/data.py"}})
        invariant_test = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": "tests/invariants/test_inv.py"}})

        self.assertEqual(self._run_hook("--stdin-tool-json", stdin_text=normal_test).returncode, 2)
        self.assertEqual(
            self._run_hook("--stdin-tool-json", stdin_text=normal_test, env_extra={"ANTI_SLOP_ALLOW_TEST_EDIT": "1"}).returncode,
            0,
        )
        self.assertEqual(self._run_hook("--stdin-tool-json", stdin_text=fixture_test).returncode, 0)
        proc_inv = self._run_hook(
            "--stdin-tool-json", stdin_text=invariant_test, env_extra={"ANTI_SLOP_ALLOW_TEST_EDIT": "1"}
        )
        self.assertEqual(proc_inv.returncode, 2)
        self.assertIn("DIFF-PROTECTED-PATH", proc_inv.stderr)

        # Stop honors config exclude + ignore_rules, and hook --exclude skips ad-hoc generated paths.
        (self.repo / "generated").mkdir()
        (self.repo / "generated/gen.py").write_text("breakpoint()\n", encoding="utf-8")
        (self.repo / "vendor").mkdir()
        (self.repo / "vendor/lib.py").write_text("breakpoint()\n", encoding="utf-8")
        (self.repo / "src/app.py").write_text("def add(a, b):\n    return a + b  # type: ignore[no-any-return]\n", encoding="utf-8")
        self.assertEqual(self._run_hook("--no-budget").returncode, 2)  # vendor/lib.py not excluded
        self.assertEqual(self._run_hook("--no-budget", "--exclude", "vendor/**").returncode, 0)

        # 3. SessionStart records .anti-slop/config.json and blocks if removed mid-session.
        session = json.dumps({"session_id": "cfg-session", "cwd": str(self.repo)})
        self.assertEqual(self._run_hook("--session-start", stdin_text=session).returncode, 0)
        cfg.unlink()
        proc_deleted = self._run_hook("--require-session", "--no-budget", stdin_text=session)
        self.assertEqual(proc_deleted.returncode, 2)
        self.assertIn("config.json", proc_deleted.stderr)


class HookExamplesIntegrityTests(unittest.TestCase):
    def test_vendored_example_finds_versioned_python_or_blocks(self) -> None:
        config = json.loads((HOOK_SCRIPT.parent / "claude-settings.example.json").read_text())
        command = config["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / "gates/hooks").mkdir(parents=True)
            (root / "gates/hooks/run_diff_gate_hook.py").symlink_to(HOOK_SCRIPT)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            env = {**os.environ, "PATH": str(bin_dir), "ANTI_SLOP_BENCHMARK_SUBJECT": "1"}
            missing = subprocess.run(["/bin/sh", "-c", command], cwd=root, env=env,
                                     input="{}", capture_output=True, text=True)
            self.assertEqual(missing.returncode, 2, missing.stderr)
            (bin_dir / "python3.11").symlink_to(sys.executable)
            available = subprocess.run(["/bin/sh", "-c", command], cwd=root, env=env,
                                       input="{}", capture_output=True, text=True)
            self.assertEqual(available.returncode, 0, available.stderr)

    def test_example_hook_json_configs_are_valid_and_wire_wrapper(self) -> None:
        # 1. Claude Code example schema
        claude_data = json.loads(
            (REPO_ROOT / "gates/hooks/claude-settings.example.json").read_text(encoding="utf-8")
        )
        self.assertIn("hooks", claude_data)
        claude_hooks = claude_data["hooks"]
        self.assertIn("PreToolUse", claude_hooks)
        self.assertIn("Stop", claude_hooks)
        claude_pre_cmds = [
            h["command"]
            for entry in claude_hooks["PreToolUse"]
            for h in entry.get("hooks", [])
        ]
        claude_stop_cmds = [
            h["command"]
            for entry in claude_hooks["Stop"]
            for h in entry.get("hooks", [])
        ]
        self.assertTrue(
            any("gates/hooks/run_diff_gate_hook.py" in c and "--stdin-tool-json" in c for c in claude_pre_cmds),
            msg=claude_pre_cmds,
        )
        self.assertTrue(
            any("gates/hooks/run_diff_gate_hook.py" in c for c in claude_stop_cmds),
            msg=claude_stop_cmds,
        )

        # 2. Antigravity verified schema: named top-level hook key, grouped PreToolUse, flat Stop array
        agy_data = json.loads(
            (REPO_ROOT / "gates/hooks/antigravity-hooks.example.json").read_text(encoding="utf-8")
        )
        self.assertNotIn("hooks", agy_data)
        self.assertIn("anti-slop-diff-gate", agy_data)
        agy_hook = agy_data["anti-slop-diff-gate"]
        self.assertIn("PreToolUse", agy_hook)
        self.assertIn("Stop", agy_hook)

        agy_pre_cmds = [
            h["command"]
            for group in agy_hook["PreToolUse"]
            for h in group.get("hooks", [])
        ]
        self.assertTrue(
            any(
                "gates/hooks/run_diff_gate_hook.py" in c
                and "--stdin-tool-json" in c
                and "--harness antigravity" in c
                for c in agy_pre_cmds
            ),
            msg=agy_pre_cmds,
        )

        # Antigravity Stop is a flat list of handler objects (no nested "hooks" wrapper)
        self.assertIsInstance(agy_hook["Stop"], list)
        self.assertGreater(len(agy_hook["Stop"]), 0)
        for handler in agy_hook["Stop"]:
            self.assertNotIn("hooks", handler)
            self.assertEqual(handler.get("type"), "command")
        agy_stop_cmds = [h["command"] for h in agy_hook["Stop"]]
        self.assertTrue(
            any(
                "gates/hooks/run_diff_gate_hook.py" in c and "--harness antigravity" in c
                for c in agy_stop_cmds
            ),
            msg=agy_stop_cmds,
        )

    def test_hooks_markdown_docs_pass_diff_check_and_document_exit_2_and_codex_gap(self) -> None:
        hook_docs = [
            "gates/hooks/README.md",
            "gates/hooks/codex-execpolicy.example.md",
            "gates/hooks/run_diff_gate_hook.py",
        ]
        res = diff_check.check_files(hook_docs, repo_root=REPO_ROOT)
        self.assertTrue(res["ok"], msg=res["errors"])

        readme_text = (REPO_ROOT / "gates/hooks/README.md").read_text(encoding="utf-8")
        self.assertIn("exit `2`", readme_text.lower())

        codex_text = (REPO_ROOT / "gates/hooks/codex-execpolicy.example.md").read_text(encoding="utf-8")
        self.assertIn("execpolicy", codex_text)
        self.assertIn("Stop", codex_text)


class ApiChecksContextHygieneTests(unittest.TestCase):
    def test_claude_missing_tool_clear_warns_on_long_horizon_and_passes_valid_neighbours(self) -> None:
        for model in ("claude-opus-5-5", "claude-fable-5-2"):
            for trigger_cfg in (
                {"long_horizon": True},
                {"max_turns": 10},
                {"max_turns": 15, "context_management": {"edits": []}},
            ):
                with self.subTest(model=model, trigger=trigger_cfg):
                    cfg = {
                        "model": model,
                        "thinking": {"type": "adaptive"},
                        "output_config": {"effort": "high"},
                        **trigger_cfg,
                    }
                    res = api_checks.validate_config(cfg)
                    self.assertTrue(res["ok"], msg=res["errors"])
                    self.assertEqual(res["errors"], [])
                    self.assertIn("CLAUDE-MISSING-TOOL-CLEAR", _codes(res["warnings"]))
                    warn = next(w for w in res["warnings"] if w["code"] == "CLAUDE-MISSING-TOOL-CLEAR")
                    self.assertIn("2508.21433", warn["message"])
                    self.assertIn("+29%", warn["message"])
                    self.assertIn("+39%", warn["message"])

            # Valid neighbouring cases: short session or configured tool clearing / observation masking
            for clean_cfg in (
                {"max_turns": 5},
                {
                    "long_horizon": True,
                    "context_management": {"edits": [{"type": "clear_tool_uses_20250919"}]},
                },
                {"max_turns": 20, "clear_tool_uses": True},
                {"long_horizon": True, "observation_masking": True},
            ):
                with self.subTest(model=model, clean=clean_cfg):
                    cfg = {
                        "model": model,
                        "thinking": {"type": "adaptive"},
                        "output_config": {"effort": "high"},
                        **clean_cfg,
                    }
                    res = api_checks.validate_config(cfg)
                    self.assertTrue(res["ok"], msg=res["errors"])
                    self.assertNotIn("CLAUDE-MISSING-TOOL-CLEAR", _codes(res["warnings"]))

        # Non-Claude models do not trigger CLAUDE-MISSING-TOOL-CLEAR
        res_gpt = api_checks.validate_config({
            "model": "gpt-6.2-astra",
            "reasoning": {"effort": "medium"},
            "long_horizon": True,
            "max_turns": 20,
        })
        self.assertTrue(res_gpt["ok"])
        self.assertNotIn("CLAUDE-MISSING-TOOL-CLEAR", _codes(res_gpt["warnings"]))

    def test_harness_lossy_summary_only_warns_for_all_models_and_passes_valid_neighbours(self) -> None:
        base_configs = {
            "gpt-6.2-astra": {"model": "gpt-6.2-astra", "reasoning": {"effort": "medium"}},
            "gpt-6.2-sol": {"model": "gpt-6.2-sol", "reasoning": {"effort": "medium"}},
            "claude-opus-5-5": {"model": "claude-opus-5-5", "thinking": {"type": "adaptive"}},
            "claude-fable-5-2": {"model": "claude-fable-5-2", "thinking": {"type": "adaptive"}},
            "gemini-4-neon": {"model": "gemini-4-neon", "thinking_level": "HIGH"},
        }
        for model, base in base_configs.items():
            with self.subTest(model=model, mode="warn"):
                res = api_checks.validate_config(
                    {**base, "compaction_strategy": "summarize_only"},
                    strict=True,
                )
                self.assertTrue(res["ok"], msg=res["errors"])
                self.assertEqual(res["errors"], [])
                self.assertIn("HARNESS-LOSSY-SUMMARY-ONLY", _codes(res["warnings"]))
                warn = next(w for w in res["warnings"] if w["code"] == "HARNESS-LOSSY-SUMMARY-ONLY")
                self.assertIn("2508.21433", warn["message"])

            # Valid neighbouring cases: paired with observation_masking, checkpoint_reset, or hybrid strategy
            for safe_extra in (
                {"compaction_strategy": "summarize_only", "observation_masking": True},
                {"compaction_strategy": "summarize_only", "checkpoint_reset": True},
                {"compaction_strategy": "observation_masking"},
                {"compaction_strategy": "hybrid"},
            ):
                with self.subTest(model=model, safe=safe_extra):
                    res = api_checks.validate_config({**base, **safe_extra})
                    self.assertTrue(res["ok"], msg=res["errors"])
                    self.assertNotIn("HARNESS-LOSSY-SUMMARY-ONLY", _codes(res["warnings"]))


class ModelDeltasScopingTests(unittest.TestCase):
    def test_r7_model_delta_refinements_in_place(self) -> None:
        data = json.loads((REPO_ROOT / "gates/model_deltas.json").read_text(encoding="utf-8"))
        opus_rules = {r["id"]: r for r in data["models"]["claude-opus-5-5"]["rules"]}
        neon_rules = {r["id"]: r for r in data["models"]["gemini-4-neon"]["rules"]}

        self.assertIn("length-bounded", opus_rules["D-OPU-1"]["rule"])
        for phrase in ("PR description", "review comment", "Slack reply", "chatbot closers", "decorative emojis"):
            self.assertIn(phrase, opus_rules["D-OPU-4"]["rule"])
        self.assertIn("uncapped", neon_rules["D-NEO-2"]["rule"].lower())
        self.assertIn("March 2026", neon_rules["D-NEO-2"]["rule"])


if __name__ == "__main__":
    unittest.main()
