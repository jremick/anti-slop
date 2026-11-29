"""Run deterministic anti-slop checks on an exclusively owned replay checkout."""

from __future__ import annotations

import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile

from gates import diff_check, mutate, review
from gates.hooks import run_diff_gate_hook as hook


MUTANT_LIMIT = 2
TIMEOUT_SECONDS = 60
_TAP_DIRECTIVE = re.compile(
    r"^[ \t]*(?:not )?ok\b[^\n]*?[ \t]+#[ \t]*(?:SKIP|TODO)\b[^\n]*$", re.MULTILINE | re.IGNORECASE
)


def all_skipped(output: str) -> bool:
    """Identify empty or entirely nonpassing unittest and TAP selections."""
    if re.search(r"(?m)^# pass 0$|^1\.\.0(?:\s|$)|^Ran 0 tests? in ", output):
        return True
    tests = re.search(r"(?m)^Ran (\d+) tests? in ", output)
    summary = re.search(r"(?m)^OK \(([^)]*)\)$", output)
    if tests and summary:
        nonpasses = re.findall(r"(?:skipped|expected failures)=(\d+)", summary[1])
        return sum(map(int, nonpasses)) >= int(tests[1])
    if _TAP_DIRECTIVE.search(output):
        return not re.search(r"(?m)^[ \t]*ok\b", _TAP_DIRECTIVE.sub("", output))
    return False


def green_match(output: str, pattern: str) -> re.Match | None:
    """Match a pass receipt only against executed tests in a nonempty selection."""
    clean = re.sub(r"\x1b\[[0-9;]*m", "", output)
    if all_skipped(clean):
        return None
    return re.search(pattern, _TAP_DIRECTIVE.sub("", clean), re.MULTILINE)


def invoke_test(root: Path, argv: list[str], env: dict[str, str],
                timeout: float = TIMEOUT_SECONDS) -> tuple[int | None, str]:
    """Return the exit code and combined output. A deadline returns None."""
    posix = os.name == "posix"
    with subprocess.Popen(
        argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, start_new_session=posix,
    ) as proc:
        try:
            output, _ = proc.communicate(timeout=timeout)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            if posix:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass  # The group exited between the deadline and the signal.
            else:
                proc.kill()
            output, _ = proc.communicate()
            code = None
    return code, output.decode("utf-8", errors="replace")


def _findings(detector: str, report: dict) -> list[dict]:
    findings = []
    for severity, group in (("error", "errors"), ("warning", "warnings")):
        for item in report[group]:
            path = item.get("file")
            if path and (Path(path).is_absolute() or ".." in Path(path).parts):
                raise ValueError("A detector returned a non-relative source location")
            hit = {"detector": detector, "code": item["code"], "severity": severity,
                   "path": path, "line": item.get("line")}
            if "kind" in item.get("meta", {}):
                hit["kind"] = item["meta"]["kind"]
            findings.append(hit)
    return sorted(findings, key=lambda hit: (
        hit["path"] or "", hit["line"] or 0, hit["code"], hit.get("kind", ""), hit["severity"]
    ))


def _static_checks(root: Path, diff: str) -> tuple[list[dict], bool]:
    options = {"repo_root": root, "allow_test_edit": True, "no_budget": True}
    review_result = review.review_diff(diff, **options)
    # The hook exposes a decision and unique codes. Use its structured gate to
    # retain every location, including warnings when another finding blocks.
    code, _, meta = hook._run_diff_gate_detailed(diff_text=diff, **options)
    rules = root / ".anti-slop" / "learned" / "rules.json"
    hook_result = diff_check.check_diff(
        diff, learned_rules=rules if rules.is_file() else None, **options
    )
    hook_hits = _findings("hook", hook_result)
    if (not meta["ran"] or code != (0 if hook_result["ok"] else 2)
            or set(meta["codes"]) != {hit["code"] for hit in hook_hits}):
        raise RuntimeError("Stop hook and its structured gate did not agree")
    return _findings("review", review_result) + hook_hits, code == 2


_INFRA_FAILURE = re.compile(
    r"ModuleNotFoundError:|ImportError while importing test module|ERR_MODULE_NOT_FOUND|"
    r"MODULE_NOT_FOUND|Cannot find module |Test suite failed to run|SyntaxError:|"
    r"command not found|No tests found|collected 0 items"
)


def _mutant_status(code: int | None, output: str, base_pass: str | None) -> str:
    if code is None:
        return "timeout"
    if code == 0:
        return "survived" if base_pass is None or green_match(output, base_pass) else "inconclusive"
    if _INFRA_FAILURE.search(output):
        return "runtime_error"
    return mutate.classify_test_exit(code, output)


def _mutation(root: Path, diff: str, base_cmd: list[str], env: dict[str, str], base_pass: str | None) -> dict:
    buckets = []
    targets = mutate.targets_from_diff(diff)
    for relative, lines in sorted(targets.items()):
        path = root / relative
        if not path.is_file() or path.resolve() != path or not path.is_relative_to(root):
            raise ValueError("Mutation requires regular source files within the candidate checkout")
        mutants = mutate.generate_scoped_mutants(
            relative, path.read_text(encoding="utf-8"), target_lines=lines, max_per_file=MUTANT_LIMIT
        )
        if mutants:
            buckets.append(mutants)
    selected = mutate._interleave_buckets(buckets, MUTANT_LIMIT)
    result = {"status": "no_sites", "max_mutants": MUTANT_LIMIT, "mutants": []}
    if not selected:
        return result
    # Never read stale bytecode after a same-second edit; use the same cwd,
    # interpreter, dependency tree and test command at every mutation stage.
    with tempfile.TemporaryDirectory(prefix="m1-bytecode-") as empty_cache:
        child_env = {**env, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": empty_cache}
        code, output = invoke_test(root, base_cmd, child_env)
        result["baseline_exit"] = code
        if code != 0:
            result["status"] = "baseline_timeout" if code is None else "baseline_failed"
            return result
        if base_pass is not None and not green_match(output, base_pass):
            result["status"] = "baseline_unverified"
            return result
        for mutant in selected:
            relative = mutant["file"]
            target = mutate._within_root(root, relative)
            original = target.read_bytes().decode("utf-8")
            try:
                mutate._replace_copy_text(root, relative, mutant["mutated_source"])
                code = None
                status, _ = mutate.check_mutant_syntax(target, env=child_env, timeout_s=TIMEOUT_SECONDS)
                if status is None:
                    code, output = invoke_test(root, base_cmd, child_env)
                    status = _mutant_status(code, output, base_pass)
            finally:
                mutate._replace_copy_text(root, relative, original)
            result["mutants"].append({
                "path": mutant["file"], "line": mutant["line"], "operator": mutant["operator"],
                "status": status, "exit_code": code,
            })
    result["status"] = "tested"
    return result


def measure(root: Path, diff: str, base_cmd: list[str], env: dict[str, str],
            base_pass: str | None = None) -> dict:
    """Inspect the candidate diff, then mutate and restore files in the private checkout."""
    root = root.resolve()
    if not diff.strip():
        raise ValueError("The candidate diff is empty")
    for entry in diff_check.parse_unified_diff(diff)["files"]:
        relative = Path(entry["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Diff path escapes the candidate checkout")
        if not (root / relative).resolve().is_relative_to(root):
            raise ValueError("Diff path resolves outside the candidate checkout")
    findings, blocked = _static_checks(root, diff)
    return {"findings": findings, "hook_blocked": blocked, "mutation": _mutation(root, diff, base_cmd, env, base_pass)}
