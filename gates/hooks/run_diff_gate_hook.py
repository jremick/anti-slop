#!/usr/bin/env python3
"""Thin CLI hook adapter wrapping gates/diff_check.py for agent lifecycles.

Works both per-repository and as a global user hook across Claude Code,
Antigravity, and Codex CLI with zero external dependencies (stdlib Python only):

  1. PreToolUse (`--stdin-tool-json`): reads a Claude Code, Codex, or
     Antigravity JSON tool-invocation payload on stdin and blocks edits to
     protected paths (`.anti-slop/**`, `.anti-slop/protected-paths.json`,
     `.anti-slop/config.json` `protected_paths`, `--protect-path`), plus
     optional edits under `tests/` when `--lock-tests`,
     `ANTI_SLOP_LOCK_TESTS=1`, or `.anti-slop/config.json` `lock_tests=true`
     is active (overridden by `--allow-test-edit` or `ANTI_SLOP_ALLOW_TEST_EDIT=1`).
  2. Stop / post-edit diff gate (default): resolves the git repository root
     from `--repo-root` or stdin JSON (`cwd` / `workspacePaths[0]`), collects
     the session diff including commits and non-ignored untracked files, and runs `gates/diff_check.py`.

Harness output contracts (`--harness {auto,claude,codex,antigravity}`):
  - Claude Code / Codex: exit 0 on pass; exit 2 + concise remediation on stderr
    on policy violation (exit 1 is reserved for non-blocking hook errors).
  - Antigravity (explicit `--harness antigravity` or auto-detected via
    camelCase stdin keys `hookEventName` / `toolCall` / `continuationActive` /
    `terminationReason` / `workspacePaths`): JSON on stdout with exit 0:
      * PreToolUse: `{"decision": "allow"}` or `{"decision": "deny", "reason": "..."}`
      * Stop: `{"decision": "allow"}` or `{"decision": "continue", "reason": "..."}`

Built-in global-safety guards:
  - Benchmark isolation: immediate no-op when `ANTI_SLOP_BENCHMARK_SUBJECT=1` is set.
  - Non-git graceful no-op: in diff-gate mode, non-git directories pass cleanly.
  - After checking policy, the anti-loop guard allows stop when `stop_hook_active` is
    true (Claude/Codex), `continuationActive` is true (Antigravity), or
    `terminationReason` is present and not `"NO_TOOL_CALL"`.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple


_PKG_PARENT = str(Path(__file__).resolve().parents[2])
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

HARNESS_CHOICES = ("auto", "claude", "codex", "antigravity")
INSTALL_CHOICES = ("claude", "antigravity", "codex")

CLAUDE_PRETOOL_MATCHER = "Edit|Write|MultiEdit|NotebookEdit"
ANTIGRAVITY_PRETOOL_MATCHER = (
    "edit_file|write_file|write_to_file|replace_file_content|multi_replace_file_content"
)
CODEX_EDIT_MATCHER = "apply_patch|edit_file|write_file|Edit|Write"

ANTIGRAVITY_SCHEMA_KEYS = frozenset({
    "hookEventName",
    "toolCall",
    "continuationActive",
    "terminationReason",
    "workspacePaths",
})

READ_ONLY_TOOLS = frozenset({
    "read",
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "glob",
    "grep",
    "grep_search",
    "find_by_name",
    "ls",
    "list_dir",
})

PATH_KEYS = (
    "file_path",
    "path",
    "target_file",
    "TargetFile",
    "Path",
    "AbsolutePath",
    "FilePath",
    "TargetPath",
    "DestinationPath",
    "OldPath",
    "NewPath",
    "notebook_path",
    "destination",
    "dest",
    "new_path",
    "old_path",
)

CONTAINER_KEYS = ("tool_input", "input", "arguments", "args", "parameters")

PATCH_PATH_RE = re.compile(
    r"^(?:(?:\+\+\+|---)\s+(?:[ab]/)?|\*\*\*\s+(?:(?:Update|Add|Delete)\s+File|Move\s+to):\s+)(.+?)(?:\t.*)?$"
)

TELEMETRY_EVENTS = frozenset({"stop_hook", "pretool_hook"})
TELEMETRY_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{1,63}$")
TELEMETRY_EXT_RE = re.compile(r"^\.[a-z0-9]{1,16}$")
DEFAULT_MAX_CONSECUTIVE_BLOCKS = 3  # [Heuristic] Stop-hook loop circuit breaker


def _import_diff_check() -> Any:
    from gates import diff_check as _dc

    return _dc


def _count_trailing_block_streak(
    repo_root: Path,
    current_codes: Sequence[str],
) -> int:
    """Count consecutive trailing blocked stop_hook turns in local telemetry matching current_codes."""
    telemetry_path = repo_root / ".anti-slop" / "telemetry.jsonl"
    if not telemetry_path.is_file():
        return 0
    try:
        lines = telemetry_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0

    current_set = set(current_codes)
    streak = 0
    for raw in reversed(lines):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or obj.get("event") != "stop_hook":
            continue
        if obj.get("blocked") is not True:
            break
        prior_codes = set(obj.get("codes") or []) if isinstance(obj.get("codes"), list) else set()
        if current_set and prior_codes and not (current_set & prior_codes):
            break
        streak += 1
    return streak


def _extract_patch_paths(patch_text: str, out: List[str]) -> None:
    for line in patch_text.splitlines():
        m = PATCH_PATH_RE.match(line)
        if m:
            candidate = m.group(1).strip()
            if candidate and candidate != "/dev/null":
                out.append(candidate)


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _env_falsy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("0", "false", "no", "off")


def _sanitize_telemetry_codes(raw_codes: Sequence[str]) -> List[str]:
    cleaned: Set[str] = set()
    for raw in raw_codes:
        if isinstance(raw, str):
            token = raw.strip()
            if TELEMETRY_CODE_RE.match(token):
                cleaned.add(token)
    return sorted(cleaned)


def _sanitize_telemetry_exts(file_exts: Sequence[str]) -> List[str]:
    cleaned: Set[str] = set()
    for item in file_exts:
        if isinstance(item, str):
            norm = item.strip().lower()
            if TELEMETRY_EXT_RE.match(norm):
                cleaned.add(norm)
    return sorted(cleaned)


def _extract_file_exts_from_paths(paths: Sequence[str]) -> List[str]:
    raw_exts: List[str] = []
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip():
            continue
        cleaned = raw.strip().replace("\\", "/")
        if cleaned not in ("", "/dev/null"):
            raw_exts.append(Path(cleaned).suffix)
    return _sanitize_telemetry_exts(raw_exts)


def _extract_diff_file_exts(diff_text: str, extra_paths: Sequence[str] = ()) -> List[str]:
    paths: List[str] = list(extra_paths)
    for line in diff_text.splitlines():
        if line.startswith("+++ ") or line.startswith("--- "):
            target = line[4:].split("\t", 1)[0].strip()
            if target and target != "/dev/null":
                if target.startswith("a/") or target.startswith("b/"):
                    target = target[2:]
                paths.append(target)
        elif line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                b_path = parts[3]
                if b_path.startswith("b/"):
                    b_path = b_path[2:]
                paths.append(b_path)
    return _extract_file_exts_from_paths(paths)


def record_hook_telemetry(
    *,
    repo_root: Path,
    event: str,
    harness: str,
    blocked: bool,
    codes: Sequence[str],
    file_exts: Sequence[str],
) -> bool:
    """Append one strictly local, privacy-safe JSONL telemetry event when opted in.

    Activates ONLY when `<repo_root>/.anti-slop` already exists OR
    `ANTI_SLOP_TELEMETRY=1` is set. Never runs for benchmark subjects, never
    creates `.anti-slop/` unasked, and never blocks or fails a hook on OSError.
    """
    if event not in TELEMETRY_EVENTS or _env_truthy("ANTI_SLOP_BENCHMARK_SUBJECT") or _env_falsy("ANTI_SLOP_TELEMETRY"):
        return False

    env_opt_in = _env_truthy("ANTI_SLOP_TELEMETRY")
    antislop_dir = repo_root / ".anti-slop"
    try:
        dir_exists = antislop_dir.is_dir()
    except OSError:
        return False

    if not dir_exists and not env_opt_in:
        return False

    # Keep the hook's own log out of the diff while protecting all tracked policy files.
    if subprocess.run(
        ["git", "check-ignore", "-q", "--", ".anti-slop/telemetry.jsonl"], cwd=repo_root,
        capture_output=True,
    ).returncode != 0:
        return False

    eff_harness = harness if harness in ("claude", "codex", "antigravity") else "claude"
    record: Dict[str, Any] = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "event": event,
        "harness": eff_harness,
        "blocked": bool(blocked),
        "codes": _sanitize_telemetry_codes(codes),
        "file_exts": _sanitize_telemetry_exts(file_exts),
    }

    try:
        if env_opt_in and not dir_exists:
            antislop_dir.mkdir(parents=True, exist_ok=True)
        telemetry_path = antislop_dir / "telemetry.jsonl"
        with telemetry_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":"), ensure_ascii=True) + "\n")
    except OSError:
        return False
    return True


def _read_stdin_safely(*, always_read: bool = False) -> str:
    try:
        if not always_read and sys.stdin.isatty():
            return ""
        return sys.stdin.read()
    except OSError:
        return ""


def _parse_stdin_json(raw: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not raw.strip():
        return None, None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, str(exc)
    if isinstance(parsed, dict):
        return parsed, None
    return None, None


def detect_harness(requested: str, payload: Optional[Dict[str, Any]]) -> str:
    """Resolve effective harness contract from `--harness` and stdin schema."""
    if requested in ("claude", "codex", "antigravity"):
        return requested
    if isinstance(payload, dict) and any(k in payload for k in ANTIGRAVITY_SCHEMA_KEYS):
        return "antigravity"
    return "claude"


def _resolve_target_dir(
    repo_root_arg: Optional[str],
    payload: Optional[Dict[str, Any]],
) -> Path:
    """Resolve target directory from explicit `--repo-root` or stdin JSON `cwd`/`workspacePaths[0]`."""
    if repo_root_arg not in (None, "", "."):
        return Path(str(repo_root_arg)).resolve()
    if isinstance(payload, dict):
        cwd = payload.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            return Path(cwd.strip()).resolve()
        ws_paths = payload.get("workspacePaths")
        if isinstance(ws_paths, list):
            for item in ws_paths:
                if isinstance(item, str) and item.strip():
                    return Path(item.strip()).resolve()
    return Path(repo_root_arg or ".").resolve()


def _should_allow_stop_immediately(payload: Optional[Dict[str, Any]]) -> bool:
    """Anti-loop Stop guard for Claude Code, Codex, and Antigravity."""
    if not isinstance(payload, dict):
        return False
    if payload.get("stop_hook_active") is True:
        return True
    if payload.get("continuationActive") is True:
        return True
    if "terminationReason" in payload and payload.get("terminationReason") != "NO_TOOL_CALL":
        return True
    return False


def _resolve_git_toplevel(target_dir: Path) -> Optional[Path]:
    """Return resolved git worktree root for target_dir, or None if not in a git repo."""
    if not target_dir.is_dir():
        return None
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=target_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    top = proc.stdout.strip()
    return Path(top).resolve() if top else None


def _candidate_paths(raw: str, repo_root: Path, cwd: Path) -> Set[str]:
    cleaned = raw.strip().replace("\\", "/")
    if cleaned in ("", "/dev/null"):
        return set()
    candidate = cwd / cleaned
    lexical = Path(os.path.abspath(candidate))
    # An absolute harness path may spell the worktree root through a symlink.
    # Preserve the components below the root so an edit of a symlink entry is checked.
    if not lexical.is_relative_to(repo_root):
        for parent in lexical.parents:
            if parent.resolve() == repo_root:
                lexical = repo_root / lexical.relative_to(parent)
                break
    paths = (lexical, candidate.parent.resolve() / candidate.name, candidate.resolve())
    return {
        path.relative_to(repo_root).as_posix() if path.is_relative_to(repo_root) else path.as_posix()
        for path in paths
    }


def _is_test_path(norm_path: str) -> bool:
    if not norm_path:
        return False
    if norm_path == "tests":
        return True
    return bool(_import_diff_check()._is_test_path(norm_path))


def _extract_paths_from_obj(obj: Any, out: List[str]) -> None:
    if isinstance(obj, str):
        if obj.strip():
            out.append(obj.strip())
        return
    if isinstance(obj, list):
        for item in obj:
            _extract_paths_from_obj(item, out)
        return
    if not isinstance(obj, dict):
        return

    for key in PATH_KEYS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            out.append(val.strip())

    for list_key in ("edits", "files", "paths"):
        items = obj.get(list_key)
        if isinstance(items, list):
            _extract_paths_from_obj(items, out)

    for patch_key in ("patch", "diff", "raw_patch", "patch_text"):
        patch_val = obj.get(patch_key)
        if isinstance(patch_val, str):
            _extract_patch_paths(patch_val, out)


def extract_tool_edit_paths(payload: Dict[str, Any]) -> List[str]:
    """Extract target file paths from a PreToolUse JSON payload.

    Supports Claude Code (`tool_name` / `tool_input`), Codex (`tool_name` / `input`),
    and Antigravity (`toolCall.name` / `toolCall.args`). Returns an empty list for
    explicitly read-only tools so read/search calls under `tests/` are never blocked.
    """
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else None
    tool_name = str(
        (tool_call.get("name") if tool_call else None)
        or payload.get("tool_name")
        or payload.get("tool")
        or payload.get("name")
        or ""
    ).strip().lower()
    if tool_name in READ_ONLY_TOOLS:
        return []

    raw_paths: List[str] = []
    sources: List[Dict[str, Any]] = [payload]
    if tool_call is not None:
        sources.append(tool_call)

    for src in sources:
        _extract_paths_from_obj(src, raw_paths)
        for container_key in CONTAINER_KEYS:
            sub = src.get(container_key)
            if isinstance(sub, dict):
                _extract_paths_from_obj(sub, raw_paths)
            elif isinstance(sub, str):
                stripped = sub.strip()
                if stripped.startswith("{"):
                    try:
                        parsed_sub = json.loads(stripped)
                    except json.JSONDecodeError:
                        parsed_sub = None
                    if isinstance(parsed_sub, dict):
                        _extract_paths_from_obj(parsed_sub, raw_paths)
                    else:
                        _extract_patch_paths(sub, raw_paths)
                elif stripped:
                    _extract_patch_paths(sub, raw_paths)

    seen: Set[str] = set()
    unique: List[str] = []
    for item in raw_paths:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def _find_existing_parent_dir(path: Path) -> Optional[Path]:
    for candidate in (path.parent, *path.parent.parents):
        try:
            if candidate.is_dir():
                return candidate
        except OSError:
            return None
    return None


def _resolve_target_worktrees(raw: str, resolved_repo_root: Path, cwd: Path) -> List[Path]:
    """Return distinct git worktree roots containing the lexical or resolved edit target."""
    cleaned = raw.strip().replace("\\", "/")
    if cleaned in ("", "/dev/null"):
        return []
    candidate = cwd / cleaned
    lexical = Path(os.path.abspath(candidate))
    probes = (lexical, candidate.parent.resolve() / candidate.name, candidate.resolve())
    roots: List[Path] = []
    for probe in probes:
        existing_dir = _find_existing_parent_dir(probe)
        if existing_dir is None:
            continue
        top = _resolve_git_toplevel(existing_dir)
        if top is not None and top != resolved_repo_root and top not in roots:
            roots.append(top)
    return roots


def _load_pretooluse_root_policy(
    dc: Any,
    target_root: Path,
    *,
    learned_rules: Optional[str | Path],
    root_baseline: Optional[str],
    protect_paths: Optional[Sequence[str]],
    allow_protected_edit: bool,
    allow_test_edit: Optional[bool],
    excludes: Optional[Sequence[str]],
) -> Tuple[List[Tuple[str, re.Pattern[str]]], List[re.Pattern[str]], bool]:
    repo_config, protected_globs, _ = dc.load_worktree_policy(
        target_root, learned_rules=learned_rules, baseline=root_baseline, protect_paths=protect_paths,
    )
    protected_compiled = [] if allow_protected_edit else dc._compile_protected_patterns(protected_globs)
    merged_excludes = list(dict.fromkeys(list(repo_config.get("exclude") or []) + list(excludes or [])))
    exclude_patterns = dc._compile_exclude_patterns(merged_excludes)
    ignored_codes = set(repo_config.get("ignore_rules") or [])
    if allow_test_edit is not None:
        effective_allow_test_edit = allow_test_edit
    elif "DIFF-UNAUTHORIZED-TEST-EDIT" in ignored_codes:
        effective_allow_test_edit = True
    else:
        effective_allow_test_edit = not bool(repo_config.get("lock_tests", False))
    return protected_compiled, exclude_patterns, effective_allow_test_edit


def _collect_root_blocks(
    dc: Any,
    candidate_norms: Iterable[str],
    policy: Tuple[List[Tuple[str, re.Pattern[str]]], List[re.Pattern[str]], bool],
    *,
    blocked_protected: List[Tuple[str, str]],
    blocked_tests: List[str],
    skip_absolute: bool = False,
    skip_under_root: Optional[Path] = None,
) -> None:
    protected_compiled, exclude_patterns, effective_allow_test_edit = policy
    for norm in sorted(candidate_norms):
        if norm.startswith("/"):
            if skip_absolute:
                continue
            if skip_under_root is not None and Path(norm).is_relative_to(skip_under_root):
                continue
        if protected_compiled:
            matched_glob = dc.match_protected_path("./" + norm, protected_compiled)
            if matched_glob is not None and not any(p == norm for p, _ in blocked_protected):
                blocked_protected.append((norm, matched_glob))
        if (
            not effective_allow_test_edit
            and _is_test_path(norm)
            and not dc._is_excluded_path(norm, exclude_patterns)
            and norm not in blocked_tests
        ):
            blocked_tests.append(norm)


def _run_pretooluse_detailed(
    raw_json: str,
    *,
    repo_root: Path,
    allow_test_edit: Optional[bool] = None,
    allow_protected_edit: bool = False,
    protect_paths: Optional[Sequence[str]] = None,
    excludes: Optional[Sequence[str]] = None,
    learned_rules: Optional[str | Path] = None,
    baseline: str | None = None,
) -> Tuple[int, str, Dict[str, Any]]:
    empty_meta: Dict[str, Any] = {"ran": False, "codes": [], "file_exts": []}
    if not raw_json.strip():
        return 0, "", empty_meta

    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        return 1, f"[anti-slop hook] Failed to parse PreToolUse JSON: {exc}", empty_meta

    if not isinstance(payload, dict):
        return 0, "", empty_meta

    edit_paths = extract_tool_edit_paths(payload)
    file_exts = _extract_file_exts_from_paths(edit_paths)

    dc = _import_diff_check()
    resolved_repo_root = repo_root.resolve()
    policy_by_root: Dict[Path, Tuple[List[Tuple[str, re.Pattern[str]]], List[re.Pattern[str]], bool]] = {}

    def _get_policy_for_root(
        target_root: Path, *, root_baseline: Optional[str],
    ) -> Tuple[List[Tuple[str, re.Pattern[str]]], List[re.Pattern[str]], bool]:
        if target_root not in policy_by_root:
            policy_by_root[target_root] = _load_pretooluse_root_policy(
                dc,
                target_root,
                learned_rules=learned_rules,
                root_baseline=root_baseline,
                protect_paths=protect_paths,
                allow_protected_edit=allow_protected_edit,
                allow_test_edit=allow_test_edit,
                excludes=excludes,
            )
        return policy_by_root[target_root]

    try:
        primary_policy = _get_policy_for_root(resolved_repo_root, root_baseline=baseline)
    except (ValueError, OSError) as exc:
        return 2, f"[anti-slop hook] Policy error: {exc}", empty_meta

    blocked_protected: List[Tuple[str, str]] = []
    blocked_tests: List[str] = []
    payload_cwd = payload.get("cwd")
    cwd = Path(payload_cwd) if isinstance(payload_cwd, str) and Path(payload_cwd).is_absolute() else repo_root
    try:
        for raw in edit_paths:
            sibling_roots = _resolve_target_worktrees(raw, resolved_repo_root, cwd)
            if sibling_roots:
                # Check each sibling git worktree containing the target (clean relative paths and
                # worktree-local policy), plus lexical paths inside repo_root so symlink aliases
                # rooted in repo_root cannot escape protection.
                for sib_root in sibling_roots:
                    try:
                        sib_policy = _get_policy_for_root(sib_root, root_baseline=None)
                    except (ValueError, OSError) as exc:
                        return 2, f"[anti-slop hook] Policy error: {exc}", empty_meta
                    _collect_root_blocks(
                        dc, _candidate_paths(raw, sib_root, cwd), sib_policy,
                        blocked_protected=blocked_protected,
                        blocked_tests=blocked_tests,
                        skip_under_root=resolved_repo_root,
                    )
                _collect_root_blocks(
                    dc, _candidate_paths(raw, resolved_repo_root, cwd), primary_policy,
                    blocked_protected=blocked_protected, blocked_tests=blocked_tests, skip_absolute=True,
                )
            else:
                _collect_root_blocks(
                    dc, _candidate_paths(raw, resolved_repo_root, cwd), primary_policy,
                    blocked_protected=blocked_protected, blocked_tests=blocked_tests,
                )
    except (OSError, RuntimeError, ValueError) as exc:
        return 2, f"[anti-slop hook] Unable to resolve edit path: {exc}", empty_meta

    if blocked_protected or blocked_tests:
        messages: List[str] = []
        codes: List[str] = []
        if blocked_protected:
            codes.append("DIFF-PROTECTED-PATH")
            targets = ", ".join(f"{p} ({g})" for p, g in blocked_protected)
            messages.append(
                f"[anti-slop hook] Blocked [DIFF-PROTECTED-PATH]: attempted edit to protected path ({targets}).\n"
                "Remediation: Escalate contract, spec, decision, or invariant changes to the human owner. "
                "Pass --allow-protected-edit or set ANTI_SLOP_ALLOW_PROTECTED_EDIT=1 only when explicitly authorized."
            )
        if blocked_tests:
            codes.append("DIFF-UNAUTHORIZED-TEST-EDIT")
            targets = ", ".join(blocked_tests)
            messages.append(
                f"[anti-slop hook] Blocked [DIFF-UNAUTHORIZED-TEST-EDIT]: attempted edit under tests/ ({targets}).\n"
                "Remediation: Fix the production code instead of weakening tests. "
                "Pass --allow-test-edit or set ANTI_SLOP_ALLOW_TEST_EDIT=1 only when test changes are explicitly authorized."
            )
        return 2, "\n".join(messages), {"ran": True, "codes": codes, "file_exts": file_exts}

    return 0, "", {"ran": True, "codes": [], "file_exts": file_exts}


def run_pretooluse_check(
    raw_json: str,
    *,
    repo_root: Path,
    allow_test_edit: Optional[bool] = None,
    allow_protected_edit: bool = False,
    protect_paths: Optional[Sequence[str]] = None,
    excludes: Optional[Sequence[str]] = None,
) -> Tuple[int, str]:
    """Inspect PreToolUse stdin JSON and block protected-path or locked test edits with code 2."""
    code, message, _ = _run_pretooluse_detailed(
        raw_json,
        repo_root=repo_root,
        allow_test_edit=allow_test_edit,
        allow_protected_edit=allow_protected_edit,
        protect_paths=protect_paths,
        excludes=excludes,
    )
    return code, message


SESSION_POLICIES = (
    ".anti-slop/config.json",
    ".anti-slop/protected-paths.json",
    ".anti-slop/learned/rules.json",
)


class _MissingSessionBaselineError(ValueError):
    """Raised when no SessionStart baseline file exists yet for the session."""


def _session_baseline(root: Path, harness: str, session_id: str, *, start: bool) -> str:
    from gates.git_diff import git_output, head_or_empty_tree

    # git-dir is per worktree; hash the untrusted harness ID before using it as a filename.
    git_dir = Path(os.fsdecode(git_output(root, "rev-parse", "--absolute-git-dir").rstrip(b"\n")))
    key = hashlib.sha256((harness + "\0" + session_id).encode()).hexdigest()
    path = git_dir / "anti-slop-sessions" / key
    if start and not path.exists():
        state = {
            "base": head_or_empty_tree(root),
            "present": [name for name in SESSION_POLICIES if (root / name).is_file()],
        }
        path.parent.mkdir(mode=0o700, exist_ok=True)
        # Publish a complete record once; a resume or concurrent start keeps the original baseline.
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8") as pending:
            json.dump(state, pending)
            pending.flush()
            try:
                os.link(pending.name, path)
            except FileExistsError:
                pass
    if not path.is_file():
        raise _MissingSessionBaselineError(
            "Session baseline unavailable. Install the SessionStart hook and start a fresh session."
        )
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or not isinstance(state.get("base"), str) or not re.fullmatch(
        r"(?:[0-9a-f]{40}|[0-9a-f]{64})", state["base"]
    ):
        raise ValueError("Invalid session baseline")
    present = state.get("present")
    if not isinstance(present, list) or any(item not in SESSION_POLICIES for item in present):
        raise ValueError("Invalid session policy inventory")
    for name in present:
        if not (root / name).is_file():
            raise ValueError(f"Policy present at session start is now missing: {name}")
    return state["base"]


def _format_remediation(payload: Dict[str, Any]) -> str:
    errors = payload.get("errors") or []
    lines = [f"[anti-slop hook] Blocked by gates/diff_check.py ({len(errors)} error(s)):"]
    for item in errors:
        code = item.get("code", "DIFF-ERROR")
        loc = ""
        if "file" in item:
            loc = f"{item['file']}:{item['line']}: " if "line" in item else f"{item['file']}: "
        message = item.get("message", "diff gate violation")
        remediation = item.get("remediation", "Resolve the violation and re-run.")
        lines.append(f"- [{code}] {loc}{message} -> {remediation}")
    return "\n".join(lines)


def _run_diff_gate_detailed(
    *,
    repo_root: Path,
    diff_text: Optional[str] = None,
    baseline: str | None = None,
    staged_only: bool = False,
    allow_test_edit: Optional[bool] = None,
    allow_test_skip: Optional[bool] = None,
    allow_protected_edit: bool = False,
    protect_paths: Optional[Sequence[str]] = None,
    excludes: Optional[Sequence[str]] = None,
    no_budget: bool = False,
    max_net_loc: Optional[int] = None,
    max_files: Optional[int] = None,
    learned_rules: Optional[Path | str] = None,
) -> Tuple[int, str, Dict[str, Any]]:
    """Run gates/diff_check.py on git diff, returning (exit_code, message, telemetry_meta)."""
    toplevel = _resolve_git_toplevel(repo_root)
    use_index = staged_only and diff_text is None
    if diff_text is None:
        if toplevel is None:
            return 0, "", {"ran": False, "repo_root": repo_root, "codes": [], "file_exts": []}
        repo_root = toplevel
        from gates.git_diff import working_tree_diff

        try:
            diff_text = working_tree_diff(repo_root, staged_only=staged_only, baseline=baseline)
        except (ValueError, OSError) as exc:
            return 2, f"[anti-slop hook] Cannot inspect session diff: {exc}", {"ran": False}
    elif toplevel is not None:
        repo_root = toplevel

    try:
        _, effective_learned_rules = _import_diff_check().validate_worktree_policy(
            repo_root, learned_rules=learned_rules, baseline=baseline, protect_paths=protect_paths,
        )
    except (ValueError, OSError) as exc:
        return 2, f"[anti-slop hook] Policy error: {exc}", {"ran": False}

    if not diff_text.strip():
        return 0, "", {"ran": False, "repo_root": repo_root, "codes": [], "file_exts": []}

    diff_check_script = Path(__file__).resolve().parents[1] / "diff_check.py"
    cmd = [
        sys.executable,
        "-B",
        str(diff_check_script),
        "--diff",
        "-",
        "--repo-root",
        str(repo_root),
        "--json",
    ]
    if use_index:
        cmd.append("--index-source")
    if allow_test_edit is True:
        cmd.append("--allow-test-edit")
    elif allow_test_edit is False:
        cmd.append("--lock-tests")
    if allow_test_skip is True:
        cmd.append("--allow-test-skip")
    if allow_protected_edit:
        cmd.append("--allow-protected-edit")
    if protect_paths:
        for pat in protect_paths:
            if str(pat).strip():
                cmd.extend(["--protect-path", str(pat).strip()])
    if excludes:
        for pat in excludes:
            if str(pat).strip():
                cmd.extend(["--exclude", str(pat).strip()])
    if no_budget:
        cmd.append("--no-budget")
    else:
        if max_net_loc is not None:
            cmd.extend(["--max-net-loc", str(max_net_loc)])
        if max_files is not None:
            cmd.extend(["--max-files", str(max_files)])

    if effective_learned_rules is not None:
        cmd.extend(["--learned-rules", str(effective_learned_rules)])

    proc = subprocess.run(
        cmd,
        input=diff_text,
        capture_output=True,
        text=True,
        check=False,
    )

    unrun_meta: Dict[str, Any] = {"ran": False, "repo_root": repo_root, "codes": [], "file_exts": []}
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        detail = (proc.stderr or proc.stdout).strip() or f"diff_check.py exited {proc.returncode}"
        return 2, f"[anti-slop hook] Diff gate returned no valid result: {detail}", unrun_meta
    if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
        detail = payload.get("error") if isinstance(payload, dict) else "unexpected JSON"
        return 2, f"[anti-slop hook] Diff gate error: {detail}", unrun_meta

    errors_list = payload.get("errors") or []
    warnings_list = payload.get("warnings") or []
    all_findings = [
        item for item in list(errors_list) + list(warnings_list) if isinstance(item, dict)
    ]
    codes = _sanitize_telemetry_codes([str(item.get("code") or "") for item in all_findings])
    finding_files = [
        str(item["file"]) for item in all_findings if isinstance(item.get("file"), str)
    ]
    meta: Dict[str, Any] = {
        "ran": True,
        "repo_root": repo_root,
        "codes": codes,
        "file_exts": _extract_diff_file_exts(diff_text, finding_files),
    }

    if not payload.get("ok") or proc.returncode != 0:
        return 2, _format_remediation(payload), meta

    if warnings_list:
        warn_lines = [
            f"[anti-slop hook] warning [{w.get('code', 'DIFF-WARN')}]: {w.get('message', '')}"
            for w in warnings_list
        ]
        return 0, "\n".join(warn_lines), meta

    return 0, "", meta


def run_diff_gate(
    *,
    repo_root: Path,
    diff_text: Optional[str] = None,
    staged_only: bool = False,
    allow_test_edit: Optional[bool] = None,
    allow_test_skip: Optional[bool] = None,
    allow_protected_edit: bool = False,
    protect_paths: Optional[Sequence[str]] = None,
    excludes: Optional[Sequence[str]] = None,
    no_budget: bool = False,
    max_net_loc: Optional[int] = None,
    max_files: Optional[int] = None,
    learned_rules: Optional[Path | str] = None,
) -> Tuple[int, str]:
    """Run gates/diff_check.py on git diff and map violations to code 2."""
    code, message, _ = _run_diff_gate_detailed(
        repo_root=repo_root,
        diff_text=diff_text,
        staged_only=staged_only,
        allow_test_edit=allow_test_edit,
        allow_test_skip=allow_test_skip,
        allow_protected_edit=allow_protected_edit,
        protect_paths=protect_paths,
        excludes=excludes,
        no_budget=no_budget,
        max_net_loc=max_net_loc,
        max_files=max_files,
        learned_rules=learned_rules,
    )
    return code, message


UVX_HOOK_BASE_COMMAND = "uvx --from git+https://github.com/jremick/anti-slop anti-slop-hook"

EPHEMERAL_CACHE_MARKERS = (
    "/.cache/uv/",
    "/caches/uv/",
    "/uv/cache/",
    "/pipx/.cache/",
    "/pipx/shared/",
)


def _is_ephemeral_cache_path(path: Path) -> bool:
    """Return True if path lives in an ephemeral uvx/uv/pipx cache directory."""
    candidates: List[Path] = [path]
    try:
        resolved = path.resolve()
        if resolved != path:
            candidates.append(resolved)
    except OSError:
        pass

    uv_cache_raw = os.environ.get("UV_CACHE_DIR", "").strip()
    uv_cache_dir: Optional[Path] = None
    if uv_cache_raw:
        try:
            uv_cache_dir = Path(uv_cache_raw).resolve()
        except OSError:
            uv_cache_dir = None

    for cand in candidates:
        if any(part == "archive-v0" for part in cand.parts):
            return True
        norm = cand.as_posix().lower()
        if any(marker in norm for marker in EPHEMERAL_CACHE_MARKERS):
            return True
        if uv_cache_dir is not None:
            try:
                cand.resolve().relative_to(uv_cache_dir)
                return True
            except (OSError, ValueError):
                pass
    return False


def _find_permanent_console_script(name: str = "anti-slop-hook") -> Optional[Path]:
    """Find a non-ephemeral executable on PATH (skipping uvx archive-v0 cache bins)."""
    path_env = os.environ.get("PATH", "")
    for raw_dir in path_env.split(os.pathsep):
        if not raw_dir:
            continue
        candidate = Path(raw_dir) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            if not _is_ephemeral_cache_path(candidate):
                return candidate
    return None


def _resolve_portable_hook_base_command() -> str:
    """Use the installed hook, uvx for transient paths, or the installer's Python."""
    if _find_permanent_console_script("anti-slop-hook") is not None:
        return "anti-slop-hook"
    script_path = Path(__file__).resolve()
    if _is_ephemeral_cache_path(script_path) or _is_ephemeral_cache_path(Path(sys.executable)):
        return UVX_HOOK_BASE_COMMAND
    return f"{shlex.quote(sys.executable)} -B {shlex.quote(str(script_path))}"


def _install_target_path(target: str, home: Optional[Path] = None) -> Path:
    base_home = home if home is not None else Path.home()
    if target == "claude":
        return base_home / ".claude" / "settings.json"
    if target == "antigravity":
        return base_home / ".gemini" / "config" / "hooks.json"
    if target == "codex":
        return base_home / ".codex" / "hooks.json"
    raise ValueError(f"Unsupported install target: {target}")


def _is_antislop_hook_command(command: Any) -> bool:
    if not isinstance(command, str):
        return False
    return "anti-slop-hook" in command or "run_diff_gate_hook.py" in command


def _upsert_grouped_hook_event(
    existing_entries: List[Any],
    *,
    matcher: Optional[str],
    command: str,
) -> Tuple[List[Any], bool]:
    """Insert or update a single anti-slop hook entry without duplicating or disturbing other hooks."""
    updated: List[Any] = []
    found_existing = False

    for raw_entry in copy.deepcopy(existing_entries):
        if not isinstance(raw_entry, dict):
            updated.append(raw_entry)
            continue
        sub_hooks = raw_entry.get("hooks")
        if isinstance(sub_hooks, list):
            new_sub: List[Any] = []
            had_antislop = False
            for handler in sub_hooks:
                if isinstance(handler, dict) and _is_antislop_hook_command(handler.get("command")):
                    had_antislop = True
                    if not found_existing:
                        found_existing = True
                        patched = copy.deepcopy(handler)
                        patched["type"] = "command"
                        patched["command"] = command
                        new_sub.append(patched)
                    # Drop any accidental duplicate anti-slop handlers.
                else:
                    new_sub.append(handler)
            if had_antislop and not new_sub:
                continue
            raw_entry["hooks"] = new_sub
            updated.append(raw_entry)
        elif _is_antislop_hook_command(raw_entry.get("command")):
            if not found_existing:
                found_existing = True
                raw_entry["type"] = "command"
                raw_entry["command"] = command
                updated.append(raw_entry)
        else:
            updated.append(raw_entry)

    if not found_existing:
        new_entry: Dict[str, Any] = {
            "hooks": [{"type": "command", "command": command}],
        }
        if matcher is not None:
            new_entry = {
                "matcher": matcher,
                "hooks": [{"type": "command", "command": command}],
            }
        updated.append(new_entry)

    return updated, updated != existing_entries


def _antigravity_entry_contains_antislop(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    for event_val in entry.values():
        if not isinstance(event_val, list):
            continue
        for item in event_val:
            if not isinstance(item, dict):
                continue
            if _is_antislop_hook_command(item.get("command")):
                return True
            sub_hooks = item.get("hooks")
            if isinstance(sub_hooks, list):
                for h in sub_hooks:
                    if isinstance(h, dict) and _is_antislop_hook_command(h.get("command")):
                        return True
    return False


def _merge_install_config(
    target: str,
    existing: Dict[str, Any],
    *,
    base_cmd: str,
    allow_test_edit: bool = False,
    lock_tests: bool = False,
) -> Tuple[Dict[str, Any], bool]:
    """Return (updated_config, changed) for target CLI without mutating existing."""
    updated: Dict[str, Any] = copy.deepcopy(existing)
    command = f"{base_cmd} --harness {target}"
    suffix = " --lock-tests" if lock_tests else (" --allow-test-edit" if allow_test_edit else "")
    # An interpreter or console script removed after installation must also block.
    start_cmd = f"{command} --session-start || exit 2"
    pre_cmd = f"{command} --stdin-tool-json --require-session{suffix} || exit 2"
    diff_cmd = f"{command} --no-budget --require-session{suffix} || exit 2"

    if target in ("claude", "codex"):
        raw_hooks = updated.get("hooks")
        if raw_hooks is None:
            hooks_dict: Dict[str, Any] = {}
            updated["hooks"] = hooks_dict
        elif isinstance(raw_hooks, dict):
            hooks_dict = raw_hooks
        else:
            raise ValueError("Expected top-level 'hooks' field to be a JSON object.")

        events = [
            ("SessionStart", None, start_cmd),
            ("PreToolUse", CLAUDE_PRETOOL_MATCHER if target == "claude" else CODEX_EDIT_MATCHER, pre_cmd),
            ("Stop", None, diff_cmd),
        ]
        if target == "codex":
            events.append(("PostToolUse", CODEX_EDIT_MATCHER, diff_cmd))

        for event_name, matcher, cmd in events:
            raw_list = hooks_dict.get(event_name)
            if raw_list is None:
                current_list: List[Any] = []
            elif isinstance(raw_list, list):
                current_list = raw_list
            else:
                raise ValueError(f"Expected 'hooks.{event_name}' to be a JSON list.")
            merged_list, _ = _upsert_grouped_hook_event(
                current_list,
                matcher=matcher,
                command=cmd,
            )
            hooks_dict[event_name] = merged_list

        return updated, updated != existing

    if target == "antigravity":
        desired_pre = [
            {
                "matcher": ANTIGRAVITY_PRETOOL_MATCHER,
                "hooks": [
                    {
                        "type": "command",
                        "command": pre_cmd,
                        "timeout": 15,
                    }
                ],
            }
        ]
        desired_start = [{"type": "command", "command": start_cmd, "timeout": 15}]
        desired_stop = [
            {
                "type": "command",
                "command": diff_cmd,
                "timeout": 15,
            }
        ]

        hook_key = "anti-slop-diff-gate"
        if hook_key not in updated:
            for existing_key, existing_val in updated.items():
                if _antigravity_entry_contains_antislop(existing_val):
                    hook_key = existing_key
                    break

        existing_block = updated.get(hook_key)
        if existing_block is None:
            updated[hook_key] = {
                "SessionStart": desired_start,
                "PreToolUse": desired_pre,
                "Stop": desired_stop,
            }
        elif isinstance(existing_block, dict):
            new_block = copy.deepcopy(existing_block)
            raw_pre = new_block.get("PreToolUse")
            if raw_pre is None:
                new_block["PreToolUse"] = desired_pre
            elif isinstance(raw_pre, list):
                merged_pre, _ = _upsert_grouped_hook_event(
                    raw_pre,
                    matcher=ANTIGRAVITY_PRETOOL_MATCHER,
                    command=pre_cmd,
                )
                for group in merged_pre:
                    if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                        for h in group["hooks"]:
                            if isinstance(h, dict) and h.get("command") == pre_cmd and "timeout" not in h:
                                h["timeout"] = 15
                new_block["PreToolUse"] = merged_pre
            else:
                raise ValueError(f"Expected '{hook_key}.PreToolUse' to be a JSON list.")

            for name, desired in (("SessionStart", desired_start), ("Stop", desired_stop)):
                handlers = new_block.get(name, [])
                if not isinstance(handlers, list):
                    raise ValueError(f"Expected '{hook_key}.{name}' to be a JSON list.")
                merged = []
                found = False
                for handler in handlers:
                    if isinstance(handler, dict) and _is_antislop_hook_command(handler.get("command")):
                        if not found:
                            merged.append({**desired[0], **handler, "command": desired[0]["command"]})
                            found = True
                    else:
                        merged.append(handler)
                if not found:
                    merged.extend(desired)
                new_block[name] = merged

            updated[hook_key] = new_block
        else:
            raise ValueError(f"Expected top-level '{hook_key}' entry to be a JSON object.")

        return updated, updated != existing

    raise ValueError(f"Unsupported install target: {target}")


def install_hook(
    target: str,
    *,
    dry_run: bool = False,
    allow_test_edit: bool = False,
    lock_tests: bool = False,
    home: Optional[Path] = None,
    base_cmd: Optional[str] = None,
) -> Dict[str, Any]:
    """Safely install or update user-level anti-slop hooks for claude, antigravity, or codex."""
    config_path = _install_target_path(target, home=home)
    resolved_cmd = base_cmd or _resolve_portable_hook_base_command()
    existing_data: Dict[str, Any] = {}
    file_exists = config_path.exists()

    if file_exists:
        try:
            raw_text = config_path.read_text(encoding="utf-8")
            if raw_text.strip():
                parsed = json.loads(raw_text)
                if not isinstance(parsed, dict):
                    return {
                        "ok": False,
                        "target": target,
                        "config_path": str(config_path),
                        "backup_path": None,
                        "command": resolved_cmd,
                        "changed": False,
                        "dry_run": dry_run,
                        "config": None,
                        "error": f"Expected JSON object in {config_path}, got {type(parsed).__name__}.",
                    }
                existing_data = parsed
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "ok": False,
                "target": target,
                "config_path": str(config_path),
                "backup_path": None,
                "command": resolved_cmd,
                "changed": False,
                "dry_run": dry_run,
                "config": None,
                "error": f"Failed to parse existing config {config_path}: {exc}",
            }

    try:
        updated_config, changed = _merge_install_config(
            target,
            existing_data,
            base_cmd=resolved_cmd,
            allow_test_edit=allow_test_edit,
            lock_tests=lock_tests,
        )
    except ValueError as exc:
        return {
            "ok": False,
            "target": target,
            "config_path": str(config_path),
            "backup_path": None,
            "command": resolved_cmd,
            "changed": False,
            "dry_run": dry_run,
            "config": None,
            "error": f"Unsupported config structure in {config_path}: {exc}",
        }

    backup_path: Optional[Path] = (
        config_path.with_name(config_path.name + ".bak-antislop")
        if (file_exists and changed)
        else None
    )

    if changed and not dry_run:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        if backup_path is not None:
            shutil.copy2(config_path, backup_path)
        config_path.write_text(json.dumps(updated_config, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "target": target,
        "config_path": str(config_path),
        "backup_path": str(backup_path) if backup_path is not None else None,
        "command": resolved_cmd,
        "changed": changed,
        "dry_run": dry_run,
        "config": updated_config,
        "error": None,
    }


def _run_install_cli(
    target: str,
    *,
    dry_run: bool,
    allow_test_edit: bool,
    lock_tests: bool = False,
) -> int:
    res = install_hook(
        target,
        dry_run=dry_run,
        allow_test_edit=allow_test_edit,
        lock_tests=lock_tests,
    )
    if not res["ok"]:
        print(f"[anti-slop hook] {res['error']}", file=sys.stderr)
        return 1

    prefix = "[dry-run] " if dry_run else ""
    if not res["changed"]:
        print(f"{prefix}anti-slop hooks already up to date in {res['config_path']} (no changes).")
    elif dry_run:
        backup_note = f" (backup: {res['backup_path']})" if res["backup_path"] else ""
        print(f"{prefix}Would update {res['config_path']}{backup_note}")
        print(f"{prefix}Wired command: {res['command']}")
    else:
        if res["backup_path"]:
            print(f"Backed up existing config to {res['backup_path']}")
        print(f"Installed anti-slop {target} hooks in {res['config_path']}")
        print(f"Wired command: {res['command']}")

    if dry_run:
        print(json.dumps(res["config"], indent=2))

    if isinstance(res.get("command"), str) and res["command"].startswith("uvx "):
        print(
            "Tip: Run `uv tool install git+https://github.com/jremick/anti-slop` then re-run "
            f"`anti-slop-hook --install {target}` for instant startup without uvx resolution."
        )

    if target == "codex":
        print(
            "Codex installs SessionStart, PreToolUse, PostToolUse, and Stop handlers. "
            "Review and trust the new hook definitions before starting a session."
        )

    return 0


def _emit_result(*, harness: str, mode: str, code: int, message: str) -> int:
    """Format output and exit status for the active CLI harness contract."""
    if harness == "antigravity":
        if code == 0:
            print(json.dumps({"decision": "allow"}))
            if message:
                print(message, file=sys.stderr)
            return 0
        if code == 2:
            decision = "deny" if mode == "pretooluse" else "continue"
            print(json.dumps({"decision": decision, "reason": message}))
            return 0
        if message:
            print(message, file=sys.stderr)
        return code

    if message:
        print(message, file=sys.stderr)
    return code


def main(argv: Optional[Sequence[str]] = None) -> int:
    if sys.version_info < (3, 11):
        print("[anti-slop hook] Python 3.11 or newer is required.", file=sys.stderr)
        return 2
    try:
        return _run(argv)
    except Exception as exc:
        # Claude/Codex treat an uncaught exception's default status 1 as non-blocking.
        print(f"[anti-slop hook] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


def _run(argv: Optional[Sequence[str]]) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Global-safe CLI hook wrapper around gates/diff_check.py for "
            "Claude Code, Antigravity, and Codex harnesses."
        )
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help=(
            "Repository root for git diff and relative path checks "
            "(default: '.'; falls back to stdin JSON cwd / workspacePaths[0] when '.' or omitted)."
        ),
    )
    parser.add_argument(
        "--harness",
        choices=HARNESS_CHOICES,
        default="auto",
        help="Target CLI hook output contract (default: auto).",
    )
    parser.add_argument(
        "--stdin-tool-json",
        action="store_true",
        help="PreToolUse mode: read tool-invocation JSON from stdin and block protected-path or locked tests/ edits.",
    )
    parser.add_argument("--session-start", action="store_true", help="Capture the starting Git revision for the harness session.")
    parser.add_argument("--require-session", action="store_true", help="Block when the harness session ID or its starting revision is missing.")
    parser.add_argument(
        "--diff",
        default=None,
        help="Optional path to a unified diff file instead of running git diff (use '-' for stdin).",
    )
    parser.add_argument(
        "--staged-only",
        action="store_true",
        help="Inspect only staged git changes (`git diff --cached`) instead of staged + unstaged.",
    )
    test_edit_group = parser.add_mutually_exclusive_group()
    test_edit_group.add_argument(
        "--allow-test-edit",
        dest="test_edit_mode",
        action="store_const",
        const="allow",
        default=None,
        help="Explicitly authorize edits under tests/ (overrides --lock-tests or .anti-slop/config.json; also ANTI_SLOP_ALLOW_TEST_EDIT=1).",
    )
    test_edit_group.add_argument(
        "--lock-tests",
        dest="test_edit_mode",
        action="store_const",
        const="lock",
        help="Block all edits under tests/ (DIFF-UNAUTHORIZED-TEST-EDIT; also ANTI_SLOP_LOCK_TESTS=1 or .anti-slop/config.json lock_tests=true).",
    )
    parser.add_argument(
        "--allow-test-skip",
        action="store_true",
        help="Authorize newly added test-skip/waiver annotations (also enabled via ANTI_SLOP_ALLOW_TEST_SKIP=1).",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        dest="excludes",
        metavar="GLOB",
        help="Repeatable '**'-aware glob pattern for paths to skip (merged with .anti-slop/config.json exclude; never bypasses protected paths).",
    )
    parser.add_argument(
        "--protect-path",
        action="append",
        default=[],
        dest="protect_paths",
        metavar="GLOB",
        help=(
            "Repeatable glob pattern for protected specs, decisions, or invariant tests "
            "(merged with .anti-slop/protected-paths.json and .anti-slop/config.json if present)."
        ),
    )
    parser.add_argument(
        "--allow-protected-edit",
        action="store_true",
        help="Authorize edits to protected paths (also enabled via ANTI_SLOP_ALLOW_PROTECTED_EDIT=1).",
    )
    parser.add_argument(
        "--max-consecutive-blocks",
        type=int,
        default=DEFAULT_MAX_CONSECUTIVE_BLOCKS,
        help=(
            f"Append a loop circuit-breaker escalation after N consecutive matching Stop blocks "
            f"in local telemetry (default: {DEFAULT_MAX_CONSECUTIVE_BLOCKS} [Heuristic]; <=0 disables)."
        ),
    )
    parser.add_argument(
        "--no-budget",
        action="store_true",
        help="Disable heuristic --max-net-loc and --max-files diff budgets (block objective defects only).",
    )
    parser.add_argument(
        "--max-net-loc",
        type=int,
        default=None,
        help="Override gates/diff_check.py --max-net-loc budget.",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=None,
        help="Override gates/diff_check.py --max-files budget.",
    )
    parser.add_argument(
        "--learned-rules",
        default=None,
        help=(
            "Optional path to an approved anti-slop-learn rules JSON store "
            "(by default, auto-enforces <repo-root>/.anti-slop/learned/rules.json if present)."
        ),
    )
    parser.add_argument(
        "--install",
        choices=INSTALL_CHOICES,
        default=None,
        help=(
            "Install user-level anti-slop hooks for claude (~/.claude/settings.json), "
            "antigravity (~/.gemini/config/hooks.json), or codex (~/.codex/hooks.json) "
            "with automatic *.bak-antislop backup and deduplication."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview --install changes and resulting JSON config without writing to disk.",
    )
    args = parser.parse_args(argv)

    if args.install is not None:
        return _run_install_cli(
            args.install,
            dry_run=args.dry_run,
            allow_test_edit=(args.test_edit_mode == "allow"),
            lock_tests=(args.test_edit_mode == "lock"),
        )

    mode = "pretooluse" if args.stdin_tool_json else "stop"
    raw_stdin = ""
    stdin_payload: Optional[Dict[str, Any]] = None
    if args.stdin_tool_json:
        raw_stdin = _read_stdin_safely(always_read=True)
        stdin_payload, _ = _parse_stdin_json(raw_stdin)
    elif args.diff != "-":
        raw_stdin = _read_stdin_safely(always_read=False)
        stdin_payload, _ = _parse_stdin_json(raw_stdin)

    harness = detect_harness(args.harness, stdin_payload)
    target_dir = _resolve_target_dir(args.repo_root, stdin_payload)

    if _env_truthy("ANTI_SLOP_BENCHMARK_SUBJECT"):
        return _emit_result(harness=harness, mode=mode, code=0, message="")

    effective_root = _resolve_git_toplevel(target_dir)
    payload = stdin_payload or {}
    session_id = payload.get("session_id") or payload.get("conversationId")
    allow_stop_immediately = mode == "stop" and _should_allow_stop_immediately(stdin_payload)
    baseline = None
    if effective_root is not None and (args.require_session or args.session_start or session_id):
        try:
            if not isinstance(session_id, str) or not session_id.strip():
                raise _MissingSessionBaselineError("Session baseline requires a harness session ID")
            baseline = _session_baseline(effective_root, harness, session_id, start=args.session_start)
        except _MissingSessionBaselineError as exc:
            if not allow_stop_immediately:
                return _emit_result(harness=harness, mode=mode, code=2, message=f"[anti-slop hook] {exc}")
        except (OSError, ValueError) as exc:
            return _emit_result(harness=harness, mode=mode, code=2, message=f"[anti-slop hook] {exc}")
    if args.session_start:
        if harness == "antigravity":
            print("{}")
        return 0

    if allow_stop_immediately:
        if effective_root is not None:
            try:
                _import_diff_check().validate_worktree_policy(
                    effective_root, learned_rules=args.learned_rules, baseline=baseline,
                )
            except (OSError, ValueError) as exc:
                return _emit_result(harness=harness, mode=mode, code=2, message=f"[anti-slop hook] Policy error: {exc}")
        if harness == "codex" and payload.get("hook_event_name") == "Stop":
            print("{}")
        return _emit_result(harness=harness, mode=mode, code=0, message="")

    allow_test_edit: Optional[bool]
    if args.test_edit_mode == "allow" or _env_truthy("ANTI_SLOP_ALLOW_TEST_EDIT"):
        allow_test_edit = True
    elif args.test_edit_mode == "lock" or _env_truthy("ANTI_SLOP_LOCK_TESTS"):
        allow_test_edit = False
    else:
        allow_test_edit = None
    allow_test_skip: Optional[bool] = (
        True if (args.allow_test_skip or _env_truthy("ANTI_SLOP_ALLOW_TEST_SKIP")) else None
    )
    allow_protected_edit = args.allow_protected_edit or _env_truthy("ANTI_SLOP_ALLOW_PROTECTED_EDIT")

    if args.stdin_tool_json:
        effective_root = effective_root or target_dir
        code, message, meta = _run_pretooluse_detailed(
            raw_stdin,
            baseline=baseline,
            learned_rules=args.learned_rules,
            repo_root=effective_root,
            allow_test_edit=allow_test_edit,
            allow_protected_edit=allow_protected_edit,
            protect_paths=args.protect_paths,
            excludes=args.excludes,
        )
        if meta["ran"] and code in (0, 2):
            record_hook_telemetry(
                repo_root=effective_root,
                event="pretool_hook",
                harness=harness,
                blocked=(code == 2),
                codes=meta["codes"],
                file_exts=meta["file_exts"],
            )
    else:
        diff_text: Optional[str] = None
        if args.diff is not None:
            if args.diff == "-":
                diff_text = sys.stdin.read()
            else:
                diff_text = Path(args.diff).read_text(encoding="utf-8")
        code, message, meta = _run_diff_gate_detailed(
            repo_root=target_dir,
            diff_text=diff_text,
            staged_only=args.staged_only,
            baseline=baseline,
            allow_test_edit=allow_test_edit,
            allow_test_skip=allow_test_skip,
            allow_protected_edit=allow_protected_edit,
            protect_paths=args.protect_paths,
            excludes=args.excludes,
            no_budget=args.no_budget,
            max_net_loc=args.max_net_loc,
            max_files=args.max_files,
            learned_rules=args.learned_rules,
        )
        if meta["ran"] and code == 2 and args.max_consecutive_blocks > 0:
            prior_streak = _count_trailing_block_streak(meta["repo_root"], meta["codes"])
            total_streak = prior_streak + 1
            if total_streak >= args.max_consecutive_blocks:
                codes_lbl = ", ".join(meta["codes"]) or "repeated violation"
                cb_note = (
                    f"[CIRCUIT-BREAKER] Repeated stop-hook block ({total_streak} consecutive turns on {codes_lbl}). "
                    "Stop retrying blindly: reset to a fresh context boundary, escalate to the human owner, "
                    "or run a clean-room cross-family audit (`anti-slop audit`)."
                )
                message = f"{message}\n{cb_note}" if message else cb_note
        if meta["ran"] and code in (0, 2):
            record_hook_telemetry(
                repo_root=meta["repo_root"],
                event="stop_hook",
                harness=harness,
                blocked=(code == 2),
                codes=meta["codes"],
                file_exts=meta["file_exts"],
            )

    if harness == "codex" and payload.get("hook_event_name") == "Stop" and code == 0:
        print("{}")
    return _emit_result(harness=harness, mode=mode, code=code, message=message)


if __name__ == "__main__":
    raise SystemExit(main())
