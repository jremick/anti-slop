#!/usr/bin/env python3
"""Diff-scoped mutation testing CLI for Python and JS/TS repositories (`anti-slop-mutate`).

Inspired by Google Critique diff-based mutation with arid-node suppression
(Petrovic et al., arXiv:2102.11378): tests whether your test suite actually
catches real bugs injected strictly on the executable Python or JS/TS lines
changed in your current diff (or explicit --files / line ranges).

Safety guarantees:
  - NEVER mutates the user's working tree in place: copies the repository into
    a fresh tempfile.TemporaryDirectory() (ignoring .git, .venv, node_modules,
    __pycache__, runs-local, results) and mutates strictly inside the temp copy.
  - Verifies baseline tests pass on the unmutated temp copy first; exits 2 if
    baseline tests already fail or time out.
  - Sets PYTHONDONTWRITEBYTECODE=1 so stale .pyc files never mask a mutant.

Zero third-party dependencies (Python 3.11+ stdlib only; compatible with 3.9+).
"""

from __future__ import annotations

import argparse
import ast
import copy
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

_PKG_PARENT = str(Path(__file__).resolve().parents[1])
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from gates import diff_check as _dc  # noqa: E402
from gates import review as _review  # noqa: E402


DEFAULT_MAX_MUTANTS = 24
DEFAULT_TIMEOUT_S = 15.0
DEFAULT_MIN_KILL_RATE = 0.65

PYTHON_EXTENSIONS = frozenset({".py"})
JS_TS_EXTENSIONS = frozenset({".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"})
SUPPORTED_EXTENSIONS = PYTHON_EXTENSIONS | JS_TS_EXTENSIONS

COPY_IGNORE_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__",
    "runs-local", "results", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".tox", "dist", "build",
})

ARID_CALL_NAMES = frozenset({
    "print", "debug", "info", "warning", "warn",
    "error", "exception", "critical", "fatal", "log",
})

JS_TS_IMPORT_RE = re.compile(r"^\s*import\b")
JS_TS_PURE_EXPORT_RE = re.compile(r"^\s*export\s+(?:\*|\{)")
JS_TS_TYPE_DECL_RE = re.compile(r"^\s*(?:export\s+)?(?:declare\s+)?(?:interface|type)\b")
JS_TS_DECLARE_RE = re.compile(r"^\s*(?:export\s+)?declare\b")
JS_TS_LOGGING_RE = re.compile(r"^\s*(?:console|logger|log)\.\w+\s*\(")
JS_TS_STRUCTURAL_ONLY_RE = re.compile(
    r"^\s*(?:[\{\}\(\)\[\];,]+|else\s*\{|\}\s*else\s*\{|try\s*\{|finally\s*\{|\}?\s*catch\b[^\{]*\{)\s*$"
)
JS_TS_HEADER_ONLY_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:async\s+)?(?:class|function\*?)\b.*\{\s*$"
)
JS_TS_PROP_TYPE_ONLY_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|readonly|static)\s+)*[A-Za-z_$][\w$]*\??\s*:\s*[^=]+;\s*$"
)
JS_TS_REGEX_PREFIX_RE = re.compile(r"(?:^|[(\[{,;=!?:&|]|\b(?:return|throw|case|in|of|typeof|void))\s*$")
JS_TS_DIV_PREFIX_RE = re.compile(r"[\w$)\]]\s*$")
JS_TS_CASE_RE = re.compile(r"^\s*case\s+\d+\s*:")
JS_TS_IF_WHILE_RE = re.compile(r"\b(if|while)\s*\(")
JS_TS_RETURN_RE = re.compile(r"^(\s*return\s+)(.+?)(;?\s*)$")
JS_TS_THROW_RE = re.compile(r"\bthrow\b")
JS_TS_INT_LITERAL_RE = re.compile(r"(?<![.\w$])(\d+)(?![.\w$])")

JS_TS_COMPARE_RULES: Tuple[Tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"==="), "!==", "=== -> !=="),
    (re.compile(r"!=="), "===", "!== -> ==="),
    (re.compile(r"(?<![=!<>])==(?!=)"), "!=", "== -> !="),
    (re.compile(r"(?<![=!<>])!=(?!=)"), "==", "!= -> =="),
    (re.compile(r"(?<![<])<=(?!=)"), "<", "<= -> <"),
    (re.compile(r"(?<![>=])>=(?!=)"), ">", ">= -> >"),
    (re.compile(r"(?<=\s)<(?=\s)"), "<=", "< -> <="),
    (re.compile(r"(?<=\s)>(?=\s)"), ">=", "> -> >="),
)

JS_TS_BOOL_RULES: Tuple[Tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"&&(?!=)"), "||", "&& -> ||"),
    (re.compile(r"\|\|(?!=)"), "&&", "|| -> &&"),
    (re.compile(r"\btrue\b"), "false", "true -> false"),
    (re.compile(r"\bfalse\b"), "true", "false -> true"),
)

JS_TS_ARITH_RULES: Tuple[Tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"(?<=\s)\+(?=\s)"), "-", "+ -> -"),
    (re.compile(r"(?<=\s)-(?=\s)"), "+", "- -> +"),
    (re.compile(r"(?<=\s)\*(?=\s)"), "/", "* -> /"),
    (re.compile(r"(?<=\s)/(?=\s)"), "*", "/ -> *"),
)


def detect_language(path: str | Path) -> Optional[str]:
    """Return 'python', 'js_ts', or None based on file extension."""
    suffix = Path(str(path)).suffix.lower()
    if suffix in PYTHON_EXTENSIONS:
        return "python"
    if suffix in JS_TS_EXTENSIONS:
        return "js_ts"
    return None


def is_mutable_path(path: str | Path) -> bool:
    """Return True when path is a supported non-test source file."""
    return detect_language(path) is not None and not _dc._is_test_file(str(path))

COMPARE_SWAPS: Dict[type, Tuple[str, type]] = {
    ast.Eq: ("== -> !=", ast.NotEq),
    ast.NotEq: ("!= -> ==", ast.Eq),
    ast.Lt: ("< -> <=", ast.LtE),
    ast.LtE: ("<= -> <", ast.Lt),
    ast.Gt: ("> -> >=", ast.GtE),
    ast.GtE: (">= -> >", ast.Gt),
    ast.Is: ("is -> is not", ast.IsNot),
    ast.IsNot: ("is not -> is", ast.Is),
    ast.In: ("in -> not in", ast.NotIn),
    ast.NotIn: ("not in -> in", ast.In),
}

BINOP_SWAPS: Dict[type, Tuple[str, type]] = {
    ast.Add: ("+ -> -", ast.Sub),
    ast.Sub: ("- -> +", ast.Add),
    ast.Mult: ("* -> -", ast.Sub),
    ast.FloorDiv: ("// -> *", ast.Mult),
    ast.Div: ("/ -> *", ast.Mult),
}

BOOLOP_SWAPS: Dict[type, Tuple[str, type]] = {
    ast.And: ("and -> or", ast.Or),
    ast.Or: ("or -> and", ast.And),
}

CATEGORY_ORDER: Tuple[str, ...] = (
    "condition", "compare", "validation", "return_value",
    "arithmetic", "boolean", "boundary",
)

LINE_SPEC_RE = re.compile(r"^\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*$")


def parse_file_target_spec(raw: str) -> Tuple[str, Optional[Set[int]]]:
    """Parse 'path.py', 'path.py:12', or 'path.py:10-25,40-45' into (path, line_set_or_None)."""
    if ":" not in raw:
        return raw, None
    head, tail = raw.rsplit(":", 1)
    if not head or not LINE_SPEC_RE.match(tail):
        return raw, None
    lines: Set[int] = set()
    for part in tail.split(","):
        if "-" in part:
            s_str, e_str = part.split("-", 1)
            start, end = int(s_str), int(e_str)
            if start <= 0 or end < start:
                raise ValueError(f"Invalid line range '{part}' in '{raw}'.")
            lines.update(range(start, end + 1))
        else:
            ln = int(part)
            if ln <= 0:
                raise ValueError(f"Invalid line number '{part}' in '{raw}'.")
            lines.add(ln)
    return head, lines


def _is_main_guard(node: ast.If) -> bool:
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq):
        return False
    pair = (test.left, test.comparators[0])
    has_dunder = any(isinstance(x, ast.Name) and x.id == "__name__" for x in pair)
    has_main = any(isinstance(x, ast.Constant) and x.value == "__main__" for x in pair)
    return has_dunder and has_main


def _is_type_checking_guard(node: ast.If) -> bool:
    test = node.test
    return (
        (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING")
        or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")
    )


def _is_arid_call(node: ast.Call) -> bool:
    func = node.func
    name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
    return name in ARID_CALL_NAMES


def _mark_subtree(node: Optional[ast.AST], arid: Set[int]) -> None:
    if node is None:
        return
    for sub in ast.walk(node):
        arid.add(id(sub))


def _mark_func_arid(node: ast.FunctionDef | ast.AsyncFunctionDef, arid: Set[int]) -> None:
    _mark_subtree(node.returns, arid)
    for dec in node.decorator_list:
        _mark_subtree(dec, arid)
    all_args = list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs)
    for arg in all_args:
        _mark_subtree(arg.annotation, arid)
    for special in (node.args.vararg, node.args.kwarg):
        if special is not None:
            _mark_subtree(special.annotation, arid)


def _collect_arid_node_ids(tree: ast.Module) -> Set[int]:
    """Return ids of AST nodes in non-productive/arid contexts (docstrings, annotations, logging, __main__)."""
    arid: Set[int] = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            _mark_subtree(body[0], arid)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _mark_func_arid(node, arid)
        elif isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                _mark_subtree(dec, arid)
        elif isinstance(node, ast.AnnAssign):
            _mark_subtree(node.annotation, arid)
        elif isinstance(node, ast.If) and (_is_main_guard(node) or _is_type_checking_guard(node)):
            _mark_subtree(node, arid)
        elif isinstance(node, ast.Call) and _is_arid_call(node):
            _mark_subtree(node, arid)
    return arid


def _build_parent_map(tree: ast.AST) -> Dict[int, ast.AST]:
    parents: Dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent
    return parents


def _replace_child_node(parent: ast.AST, old_node: ast.AST, new_node: ast.AST) -> bool:
    for field_name, val in ast.iter_fields(parent):
        if val is old_node:
            setattr(parent, field_name, new_node)
            return True
        if isinstance(val, list):
            for i, item in enumerate(val):
                if item is old_node:
                    val[i] = new_node
                    return True
    return False


def _enclosing_stmt(node: ast.AST, parents: Dict[int, ast.AST]) -> Optional[ast.stmt]:
    cur: Optional[ast.AST] = node
    while cur is not None:
        if isinstance(cur, ast.stmt):
            return cur
        cur = parents.get(id(cur))
    return None


def _format_mutated_line(
    target: ast.AST,
    mutated_node: ast.AST,
    parents: Dict[int, ast.AST],
    category: str,
) -> str:
    """Produce a concise single-line preview of the mutated statement or header."""
    if category == "validation":
        return "pass"
    stmt = _enclosing_stmt(mutated_node, parents) or _enclosing_stmt(target, parents)
    try:
        if isinstance(stmt, ast.If):
            return f"if {ast.unparse(stmt.test)}:"
        if isinstance(stmt, ast.While):
            return f"while {ast.unparse(stmt.test)}:"
        if isinstance(stmt, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Return, ast.Assert, ast.Expr)):
            return ast.unparse(stmt).splitlines()[0]
        return ast.unparse(mutated_node).splitlines()[0]
    except (AttributeError, ValueError, RecursionError):
        return "<mutated>"


def _classify_literal_site(
    rel_path: str,
    idx: int,
    node: ast.Constant,
    lineno: int,
    parents: Dict[int, ast.AST],
) -> Optional[Tuple[str, int, str, int]]:
    if type(node.value) is bool:
        label = "True -> False" if node.value else "False -> True"
        return ("boolean", idx, f"{rel_path}:{lineno} boolean ({label})", lineno)
    if type(node.value) is int:
        parent = parents.get(id(node))
        if isinstance(parent, ast.UnaryOp) and isinstance(parent.op, ast.USub):
            return None
        new_val = node.value + 1 if node.value >= 0 else node.value - 1
        delta = "+1" if node.value >= 0 else "-1"
        return ("boundary", idx, f"{rel_path}:{lineno} boundary ({node.value} -> {new_val}, {delta})", lineno)
    return None


def _classify_node_site(
    rel_path: str,
    idx: int,
    node: ast.AST,
    lineno: int,
    parents: Dict[int, ast.AST],
) -> Optional[Tuple[str, int, str, int]]:
    if isinstance(node, (ast.If, ast.While, ast.IfExp)):
        return ("condition", idx, f"{rel_path}:{lineno} condition (negate)", lineno)
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in COMPARE_SWAPS:
        return ("compare", idx, f"{rel_path}:{lineno} compare ({COMPARE_SWAPS[type(node.ops[0])][0]})", lineno)
    if isinstance(node, ast.BinOp) and type(node.op) in BINOP_SWAPS:
        is_str_add = isinstance(node.op, ast.Add) and any(
            isinstance(side, ast.Constant) and isinstance(side.value, (str, bytes))
            for side in (node.left, node.right)
        )
        if not is_str_add:
            return ("arithmetic", idx, f"{rel_path}:{lineno} arithmetic ({BINOP_SWAPS[type(node.op)][0]})", lineno)
    if isinstance(node, ast.BoolOp) and type(node.op) in BOOLOP_SWAPS:
        return ("boolean", idx, f"{rel_path}:{lineno} boolean ({BOOLOP_SWAPS[type(node.op)][0]})", lineno)
    if isinstance(node, ast.Constant):
        return _classify_literal_site(rel_path, idx, node, lineno, parents)
    if isinstance(node, ast.Return):
        if isinstance(node.value, ast.Constant) and type(node.value.value) is bool:
            return None
        is_none = node.value is None or (isinstance(node.value, ast.Constant) and node.value.value is None)
        desc = "None -> 1" if is_none else "value -> None"
        return ("return_value", idx, f"{rel_path}:{lineno} return ({desc})", lineno)
    if isinstance(node, ast.Raise) and node.exc is not None:
        return ("validation", idx, f"{rel_path}:{lineno} validation (raise -> pass)", lineno)
    return None


def _collect_candidate_sites(
    rel_path: str,
    base_tree: ast.Module,
    target_lines: Optional[Set[int]],
) -> List[Tuple[str, int, str, int]]:
    """Collect (category, node_index, description, lineno) sites matching target_lines."""
    arid_ids = _collect_arid_node_ids(base_tree)
    parents = _build_parent_map(base_tree)
    sites: List[Tuple[str, int, str, int]] = []
    for idx, node in enumerate(ast.walk(base_tree)):
        if id(node) in arid_ids:
            continue
        lineno = getattr(node, "lineno", 0)
        if lineno <= 0 or (target_lines is not None and lineno not in target_lines):
            continue
        site = _classify_node_site(rel_path, idx, node, lineno, parents)
        if site is not None:
            sites.append(site)
    return sites


def _select_sites_round_robin(
    sites: Sequence[Tuple[str, int, str, int]],
    max_per_file: int,
) -> List[Tuple[str, int, str, int]]:
    """Sample sites round-robin across categories, preferring distinct lines first."""
    by_cat: Dict[str, List[Tuple[str, int, str, int]]] = {}
    for item in sites:
        by_cat.setdefault(item[0], []).append(item)

    selected: List[Tuple[str, int, str, int]] = []
    seen_indices: Set[int] = set()
    covered_lines: Set[int] = set()

    for pass_distinct in (True, False):
        round_idx = 0
        while len(selected) < max_per_file:
            added_any = False
            for cat in CATEGORY_ORDER:
                bucket = by_cat.get(cat) or []
                for cand in bucket[round_idx:]:
                    if cand[1] in seen_indices:
                        continue
                    if pass_distinct and cand[3] in covered_lines:
                        continue
                    selected.append(cand)
                    seen_indices.add(cand[1])
                    covered_lines.add(cand[3])
                    added_any = True
                    break
                if len(selected) >= max_per_file:
                    break
            if not added_any:
                break
            round_idx += 1
    return selected


def _mutate_constant_node(
    target: ast.Constant,
    cat: str,
    parents: Dict[int, ast.AST],
) -> Optional[ast.AST]:
    parent = parents.get(id(target))
    if parent is None:
        return None
    if cat == "boolean" and type(target.value) is bool:
        replacement = ast.Constant(value=not target.value)
    elif cat == "boundary" and type(target.value) is int:
        new_val = target.value + 1 if target.value >= 0 else target.value - 1
        replacement = ast.Constant(value=new_val)
    else:
        return None
    if not _replace_child_node(parent, target, replacement):
        return None
    parents[id(replacement)] = parent
    return replacement


def _apply_mutation(
    tree_copy: ast.Module,
    target_idx: int,
    cat: str,
) -> Optional[Tuple[ast.AST, ast.AST, Dict[int, ast.AST]]]:
    """Mutate tree_copy in place at target_idx; return (orig_target, mutated_node, parents) or None."""
    parents = _build_parent_map(tree_copy)
    target = list(ast.walk(tree_copy))[target_idx]
    mutated_node: ast.AST = target

    if cat == "condition" and isinstance(target, (ast.If, ast.While, ast.IfExp)):
        is_not = isinstance(target.test, ast.UnaryOp) and isinstance(target.test.op, ast.Not)
        target.test = target.test.operand if is_not else ast.UnaryOp(op=ast.Not(), operand=target.test)
    elif cat == "compare" and isinstance(target, ast.Compare) and len(target.ops) == 1:
        target.ops[0] = COMPARE_SWAPS[type(target.ops[0])][1]()
    elif cat == "arithmetic" and isinstance(target, ast.BinOp):
        target.op = BINOP_SWAPS[type(target.op)][1]()
    elif cat == "boolean" and isinstance(target, ast.BoolOp):
        target.op = BOOLOP_SWAPS[type(target.op)][1]()
    elif isinstance(target, ast.Constant):
        replaced = _mutate_constant_node(target, cat, parents)
        if replaced is None:
            return None
        mutated_node = replaced
    elif cat == "return_value" and isinstance(target, ast.Return):
        is_none = target.value is None or (isinstance(target.value, ast.Constant) and target.value.value is None)
        target.value = ast.Constant(value=1 if is_none else None)
    elif cat == "validation" and isinstance(target, ast.Raise):
        parent = parents.get(id(target))
        if parent is None or not _replace_child_node(parent, target, ast.Pass()):
            return None
    else:
        return None
    return target, mutated_node, parents


def _mask_single_js_ts_line(
    line: str,
    in_block: bool,
    in_template: bool,
) -> Tuple[str, bool, bool, bool]:
    """Mask one JS/TS line while tracking block-comment and template-literal state."""
    n = len(line)
    chars: List[str] = [" "] * n
    quoted = False
    in_quote: Optional[str] = None
    i = 0

    while i < n:
        ch = line[i]
        if in_block:
            if line[i : i + 2] == "*/":
                in_block = False
                i += 2
            else:
                i += 1
            continue
        if in_template or in_quote is not None:
            quoted = True
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            delim = "`" if in_template else in_quote
            if ch == delim:
                chars[i] = ch
                if in_template:
                    in_template = False
                else:
                    in_quote = None
            i += 1
            continue
        if line[i : i + 2] == "//":
            break
        if line[i : i + 2] == "/*":
            in_block = True
            i += 2
            continue
        if ch in ("'", '"', "`"):
            quoted = True
            chars[i] = ch
            if ch == "`":
                in_template = True
            else:
                in_quote = ch
            i += 1
            continue
        if ch == "/" and JS_TS_REGEX_PREFIX_RE.search("".join(chars[:i])):
            end_rx = _scan_js_regex_end(line, i)
            if end_rx is not None:
                i = end_rx
                continue
        chars[i] = ch
        i += 1

    return "".join(chars), quoted, in_block, in_template


def _mask_js_ts_lines(lines: Sequence[str]) -> Tuple[List[str], List[bool]]:
    """Mask JS/TS comments, string/template interiors, and regex literals with spaces (1:1 indices)."""
    masked_lines: List[str] = []
    has_quotes: List[bool] = []
    in_block = False
    in_template = False
    for line in lines:
        masked, quoted, in_block, in_template = _mask_single_js_ts_line(line, in_block, in_template)
        masked_lines.append(masked)
        has_quotes.append(quoted)
    return masked_lines, has_quotes


def _scan_js_regex_end(line: str, start: int) -> Optional[int]:
    """Return index past closing `/flags` for a same-line JS regex literal, or None."""
    n = len(line)
    i = start + 1
    in_class = False
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            i += 1
            while i < n and line[i].isalpha():
                i += 1
            return i
        i += 1
    return None


def _is_balanced_single_line(text: str) -> bool:
    """Return True if (), [], {} are balanced and never drop below 0 within text."""
    pairs = {")": "(", "]": "[", "}": "{"}
    stack: List[str] = []
    for ch in text:
        if ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack[-1] != pairs[ch]:
                return False
            stack.pop()
    return not stack


def _find_matching_paren(text: str, open_idx: int) -> Optional[int]:
    depth = 0
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return idx
    return None


def _collect_js_ts_arid_lines(masked_lines: Sequence[str]) -> Set[int]:
    """Return 1-based line numbers for comments, blank lines, imports/exports, types, and console logging."""
    arid: Set[int] = set()
    skip_brace_depth = 0
    in_import = False
    in_type_alias = False
    in_log_parens = 0

    for idx, mline in enumerate(masked_lines):
        ln = idx + 1
        stripped = mline.strip()
        if not stripped:
            arid.add(ln)
            continue
        if skip_brace_depth > 0:
            arid.add(ln)
            skip_brace_depth += mline.count("{") - mline.count("}")
            if skip_brace_depth < 0:
                skip_brace_depth = 0
            continue
        if in_import:
            arid.add(ln)
            if ";" in stripped or " from " in stripped:
                in_import = False
            continue
        if in_type_alias:
            arid.add(ln)
            if ";" in stripped or (not stripped.endswith(("|", "&")) and not stripped.startswith(("|", "&"))):
                in_type_alias = False
            continue
        if in_log_parens > 0:
            arid.add(ln)
            in_log_parens += mline.count("(") - mline.count(")")
            if in_log_parens < 0:
                in_log_parens = 0
            continue

        if JS_TS_TYPE_DECL_RE.match(stripped) or JS_TS_DECLARE_RE.match(stripped):
            arid.add(ln)
            delta = mline.count("{") - mline.count("}")
            if delta > 0:
                skip_brace_depth = delta
            elif ";" not in stripped and stripped.endswith(("=", "|", "&")):
                in_type_alias = True
            continue
        if JS_TS_IMPORT_RE.match(stripped) or JS_TS_PURE_EXPORT_RE.match(stripped):
            arid.add(ln)
            if "{" in stripped and "}" not in stripped:
                in_import = True
            continue
        if JS_TS_LOGGING_RE.match(stripped):
            arid.add(ln)
            pdelta = mline.count("(") - mline.count(")")
            if pdelta > 0:
                in_log_parens = pdelta
            continue
        if (
            JS_TS_STRUCTURAL_ONLY_RE.match(stripped)
            or JS_TS_HEADER_ONLY_RE.match(stripped)
            or JS_TS_PROP_TYPE_ONLY_RE.match(stripped)
        ):
            arid.add(ln)
    return arid


def _collect_js_ts_return_sites(
    raw_line: str,
    masked_line: str,
) -> Tuple[List[Tuple[str, str, str]], bool, bool]:
    """Return ([(cat, label, mutated_line)], is_return_bool, is_return_zero)."""
    ret_m = JS_TS_RETURN_RE.match(masked_line)
    if ret_m is None:
        return [], False, False
    expr_masked = ret_m.group(2).strip()
    expr_start, expr_end = ret_m.start(2), ret_m.end(2)
    raw_expr = raw_line[expr_start:expr_end].strip()
    if expr_masked == "true":
        return [("return_value", "return true -> return false", raw_line[:expr_start] + "false" + raw_line[expr_end:])], True, False
    if expr_masked == "false":
        return [("return_value", "return false -> return true", raw_line[:expr_start] + "true" + raw_line[expr_end:])], True, False
    if expr_masked == "0":
        return [("return_value", "return 0 -> return 1", raw_line[:expr_start] + "1" + raw_line[expr_end:])], False, True
    if (
        expr_masked not in ("null", "undefined")
        and raw_expr
        and _is_balanced_single_line(expr_masked)
        and not expr_masked.endswith((",", "?", ":", "&&", "||", "+", "-", "*", "/", "(", "[", "{"))
    ):
        return [("return_value", "return value -> return 0", raw_line[:expr_start] + "0" + raw_line[expr_end:])], False, False
    return [], False, False


def _collect_js_ts_operator_sites(
    raw_line: str,
    masked_line: str,
    has_quote: bool,
    is_return_bool: bool,
) -> List[Tuple[str, str, str]]:
    """Collect compare, boolean, and arithmetic swap mutations for one JS/TS line."""
    out: List[Tuple[str, str, str]] = []
    for pat, repl, label in JS_TS_COMPARE_RULES:
        for m in pat.finditer(masked_line):
            out.append(("compare", label, raw_line[: m.start()] + repl + raw_line[m.end() :]))
    for pat, repl, label in JS_TS_BOOL_RULES:
        if is_return_bool and repl in ("true", "false"):
            continue
        for m in pat.finditer(masked_line):
            out.append(("boolean", label, raw_line[: m.start()] + repl + raw_line[m.end() :]))
    for pat, repl, label in JS_TS_ARITH_RULES:
        if label.startswith("+") and has_quote:
            continue
        for m in pat.finditer(masked_line):
            if label.startswith("/") and not JS_TS_DIV_PREFIX_RE.search(masked_line[: m.start()]):
                continue
            out.append(("arithmetic", label, raw_line[: m.start()] + repl + raw_line[m.end() :]))
    return out


def _collect_js_ts_line_sites(
    rel_path: str,
    lineno: int,
    raw_line: str,
    masked_line: str,
    has_quote: bool,
    start_idx: int,
) -> List[Tuple[str, int, str, int, str]]:
    """Collect single-line JS/TS mutation candidates: (category, site_id, desc, lineno, mutated_line)."""
    raw_candidates: List[Tuple[str, str, str]] = []

    cond_m = JS_TS_IF_WHILE_RE.search(masked_line)
    if cond_m is not None:
        open_idx = cond_m.end() - 1
        close_idx = _find_matching_paren(masked_line, open_idx)
        if close_idx is not None:
            inner = raw_line[open_idx + 1 : close_idx].strip()
            if inner:
                raw_candidates.append(("condition", "negate", raw_line[: open_idx + 1] + f"!({inner})" + raw_line[close_idx:]))

    ret_cands, is_return_bool, is_return_zero = _collect_js_ts_return_sites(raw_line, masked_line)
    raw_candidates.extend(ret_cands)
    raw_candidates.extend(_collect_js_ts_operator_sites(raw_line, masked_line, has_quote, is_return_bool))

    throw_m = JS_TS_THROW_RE.search(masked_line)
    if throw_m is not None:
        tail = masked_line[throw_m.start() :].strip()
        if _is_balanced_single_line(tail) and not tail.endswith((",", "(", "[", "{", "+", "&&", "||")):
            raw_candidates.append(("validation", "throw -> noop", raw_line[: throw_m.start()] + ";"))

    if not is_return_zero and not JS_TS_CASE_RE.match(masked_line):
        for m in JS_TS_INT_LITERAL_RE.finditer(masked_line):
            val = int(m.group(1))
            new_val = val + 1
            raw_candidates.append(("boundary", f"{val} -> {new_val}", raw_line[: m.start(1)] + str(new_val) + raw_line[m.end(1) :]))

    sites: List[Tuple[str, int, str, int, str]] = []
    next_id = start_idx
    for cat, label, mutated_line in raw_candidates:
        if mutated_line != raw_line:
            sites.append((cat, next_id, f"{rel_path}:{lineno} {cat} ({label})", lineno, mutated_line))
            next_id += 1
    return sites


def generate_js_ts_mutants(
    rel_path: str,
    source: str,
    *,
    target_lines: Optional[Set[int]] = None,
    max_per_file: int = DEFAULT_MAX_MUTANTS,
) -> List[Dict[str, Any]]:
    """Generate deterministic single-site JS/TS mutants scoped to target_lines."""
    raw_lines = source.splitlines()
    if not raw_lines:
        return []
    masked_lines, has_quotes = _mask_js_ts_lines(raw_lines)
    arid_lines = _collect_js_ts_arid_lines(masked_lines)

    full_sites: List[Tuple[str, int, str, int, str]] = []
    for idx, raw_line in enumerate(raw_lines):
        lineno = idx + 1
        if lineno in arid_lines:
            continue
        if target_lines is not None and lineno not in target_lines:
            continue
        full_sites.extend(
            _collect_js_ts_line_sites(
                rel_path,
                lineno,
                raw_line,
                masked_lines[idx],
                has_quotes[idx],
                len(full_sites),
            )
        )
    if not full_sites:
        return []

    by_id = {item[1]: item[4] for item in full_sites}
    rr_input = [(cat, sid, desc, ln) for cat, sid, desc, ln, _ in full_sites]
    selected = _select_sites_round_robin(rr_input, max_per_file)

    trailing_nl = "\n" if source.endswith("\n") else ""
    mutants: List[Dict[str, Any]] = []
    seen_sources: Set[str] = set()
    for cat, sid, desc, lineno in selected:
        mut_line = by_id[sid]
        new_lines = list(raw_lines)
        new_lines[lineno - 1] = mut_line
        mutated_source = "\n".join(new_lines) + trailing_nl
        if mutated_source == source or mutated_source in seen_sources:
            continue
        seen_sources.add(mutated_source)
        mutants.append({
            "file": rel_path,
            "line": lineno,
            "operator": cat,
            "description": desc,
            "original_line": raw_lines[lineno - 1].strip(),
            "mutated_line": mut_line.strip(),
            "mutated_source": mutated_source,
        })
    return mutants


def generate_scoped_mutants(
    rel_path: str,
    source: str,
    *,
    target_lines: Optional[Set[int]] = None,
    max_per_file: int = DEFAULT_MAX_MUTANTS,
) -> List[Dict[str, Any]]:
    """Generate deterministic single-site Python AST or JS/TS mutants scoped to target_lines."""
    lang = detect_language(rel_path)
    if lang == "js_ts":
        return generate_js_ts_mutants(
            rel_path, source, target_lines=target_lines, max_per_file=max_per_file
        )
    if lang != "python":
        return []
    try:
        base_tree = ast.parse(source)
    except SyntaxError:
        return []

    sites = _collect_candidate_sites(rel_path, base_tree, target_lines)
    if not sites:
        return []

    selected = _select_sites_round_robin(sites, max_per_file)
    source_lines = source.splitlines()
    mutants: List[Dict[str, Any]] = []
    seen_sources: Set[str] = set()

    for cat, target_idx, desc, lineno in selected:
        tree_copy = copy.deepcopy(base_tree)
        applied = _apply_mutation(tree_copy, target_idx, cat)
        if applied is None:
            continue
        target, mutated_node, parents = applied
        ast.fix_missing_locations(tree_copy)
        try:
            mutated_source = ast.unparse(tree_copy) + "\n"
        except (AttributeError, ValueError, RecursionError):
            continue
        if mutated_source == source or mutated_source in seen_sources:
            continue
        seen_sources.add(mutated_source)

        orig_line = source_lines[lineno - 1].strip() if 1 <= lineno <= len(source_lines) else ""
        mutants.append({
            "file": rel_path,
            "line": lineno,
            "operator": cat,
            "description": desc,
            "original_line": orig_line,
            "mutated_line": _format_mutated_line(target, mutated_node, parents, cat),
            "mutated_source": mutated_source,
        })
    return mutants


def _within_root(root: Path, relative: str) -> Path:
    """Check both the supplied path and its current destination, including after each trial."""
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"Mutation requires a relative path within the repository: {relative}")
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Mutation target resolves outside the repository copy: {relative}")
    return resolved


def _copy_mutation_workspace(root: Path, destination: Path) -> None:
    """Copy regular files, then recreate internal aliases using only paths inside the copy."""
    aliases: Dict[Path, Path] = {}

    def ignore(directory: str, entries: List[str]) -> Set[str]:
        skipped = set()
        for name in entries:
            path = Path(directory) / name
            if name in COPY_IGNORE_DIRS or name.endswith((".pyc", ".pyo")):
                skipped.add(name)
            elif path.is_symlink():
                skipped.add(name)
                try:
                    resolved = path.resolve(strict=True)
                except (OSError, RuntimeError):
                    continue
                if resolved.is_relative_to(root):
                    aliases[path.relative_to(root)] = resolved.relative_to(root)
        return skipped

    shutil.copytree(root, destination, symlinks=False, ignore=ignore)
    for alias, target in aliases.items():
        link = destination / alias
        copied_target = destination / target
        if copied_target.exists():
            link.symlink_to(os.path.relpath(copied_target, link.parent), target_is_directory=copied_target.is_dir())


def _rewrite_cmd_for_copy(test_cmd: Sequence[str], src_root: Path, copy_root: Path) -> List[str]:
    effective: List[str] = []
    for arg in test_cmd:
        try:
            p = Path(arg)
            if p.is_absolute():
                effective.append(str(copy_root / p.resolve().relative_to(src_root)))
                continue
        except (OSError, ValueError):
            pass
        effective.append(arg)
    return effective


def _interleave_buckets(
    buckets: Sequence[Sequence[Dict[str, Any]]],
    max_mutants: int,
) -> List[Dict[str, Any]]:
    selected: List[Dict[str, Any]] = []
    round_idx = 0
    while len(selected) < max_mutants:
        added = False
        for bucket in buckets:
            if round_idx < len(bucket):
                selected.append(bucket[round_idx])
                added = True
                if len(selected) >= max_mutants:
                    break
        if not added:
            break
        round_idx += 1
    return selected


def _validate_mutation_target(entry: Dict[str, Any], root: Path, revision: Optional[str]) -> None:
    """Mutation needs the actual target on disk, even when a patch alone is reviewable."""
    rel = entry["path"]
    path = _within_root(root, rel)
    if path.is_file():
        source = path.read_text(encoding="utf-8")
        if revision is None:
            if _dc._matches_postimage(entry, source):
                return
        else:
            selected = _dc._postimage(entry, root, revision)
            if selected is not None and source.splitlines() == selected.splitlines():
                return
    raise ValueError(f"Mutation target {rel} does not match the selected change. Check out the patch first.")


def targets_from_diff(
    diff_text: str, *, repo_root: Optional[Path] = None, revision: Optional[str] = None,
) -> Dict[str, Optional[Set[int]]]:
    """Extract {rel_path: set_of_added_lines} for non-test Python and JS/TS files in a unified diff."""
    targets: Dict[str, Set[int]] = {}
    for entry in _dc.parse_unified_diff(diff_text)["files"]:
        rel = entry["path"]
        if entry["is_deleted"] or not entry["added_lines"] or not is_mutable_path(rel):
            continue
        if repo_root is not None:
            _validate_mutation_target(entry, repo_root, revision)
        targets.setdefault(rel, set()).update(ln for ln, _ in entry["added_lines"])
    return targets


def _public_mutant_record(m: Dict[str, Any]) -> Dict[str, Any]:
    return {k: m[k] for k in ("file", "line", "operator", "description", "original_line", "mutated_line")}


def _baseline_failure_report(
    *,
    mode: str,
    cmd_list: List[str],
    min_kill_rate: float,
    error: str,
    returncode: Optional[int] = None,
    duration_s: float = 0.0,
    output_tail: str = "",
) -> Dict[str, Any]:
    baseline: Dict[str, Any] = {
        "passed": False,
        "returncode": returncode,
        "duration_s": round(duration_s, 3),
        "error": error,
    }
    if output_tail:
        baseline["output_tail"] = output_tail
    return {
        "ok": False,
        "exit_code": 2,
        "mode": mode,
        "test_cmd": cmd_list,
        "baseline": baseline,
        "scope": {"files_targeted": [], "changed_lines": {}},
        "summary": {
            "mutants_generated": 0, "mutants_tested": 0, "killed": 0,
            "survived": 0, "timed_out": 0, "runtime_errors": 0, "invalid": 0, "scored": 0, "kill_rate": None,
            "min_kill_rate": min_kill_rate,
        },
        "survived_mutants": [], "killed_mutants": [], "timed_out_mutants": [],
        "runtime_error_mutants": [], "invalid_mutants": [],
    }


def run_test_process(cmd: Sequence[str], root: Path, env: Dict[str, str],
                     timeout_s: float) -> subprocess.CompletedProcess[str]:
    """Bound a test command and its POSIX process group to the same deadline."""
    posix = os.name == "posix"
    with subprocess.Popen(cmd, cwd=root, env=env, start_new_session=posix,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors="replace") as proc:
        try:
            output, _ = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            if posix:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass  # The process group finished before the signal.
            else:
                proc.kill()
            raise
        return subprocess.CompletedProcess(cmd, proc.returncode, output)


def _run_baseline_check(
    effective_cmd: Sequence[str],
    copy_root: Path,
    env: Dict[str, str],
    timeout_s: float,
) -> Tuple[bool, float, Optional[int], str, str]:
    """Run unmutated test command; return (passed, duration_s, returncode, error, output_tail)."""
    t0 = time.monotonic()
    try:
        proc = run_test_process(effective_cmd, copy_root, env, max(timeout_s * 2.0, 20.0))
    except FileNotFoundError:
        return False, time.monotonic() - t0, None, f"Test command executable not found: {effective_cmd[0]}", ""
    except subprocess.TimeoutExpired:
        return False, time.monotonic() - t0, None, "Baseline test command timed out before mutation testing.", ""
    dur = time.monotonic() - t0
    if proc.returncode != 0:
        tail = proc.stdout.strip()[-600:]
        err = f"Baseline tests failed (exit {proc.returncode}); fix failing tests before mutation testing."
        return False, dur, proc.returncode, err, tail
    return True, dur, 0, "", ""


_ASSERTION_FAILURE = re.compile(
    r"^\s*(?:E\s+)?(?:AssertionError(?:\s*\[ERR_ASSERTION\])?(?:$|:)|"
    r"assertionError:|code:\s*['\"]ERR_ASSERTION['\"]|"
    r"error:\s*['\"]?AssertionError|Failed: (?:DID NOT RAISE|DID NOT WARN))"
    r"|^E\s+assert\s",
    re.MULTILINE,
)


_TEST_FAILURE = re.compile(
    r"^[ \t]*(?:"
    r"FAILED \((?:failures|errors)=[1-9]\d*|"                 # unittest
    r"FAILED \S+::\S+|"                                      # pytest short summary
    r"(?:=+ )?(?:\d+ \w+, )*[1-9]\d* failed\b(?:,.*)?(?: in | *$)|"
    r"(?:Tests:|Tests\s+)\s*.*?\b[1-9]\d* failed\b|"         # Jest / Vitest
    r"expect\(received\)\.\w+\(|"                             # Jest matcher diagnostic
    r"[1-9]\d* failing\s*$|"                                  # Mocha
    r"not ok\b|(?:#|ℹ) fail [1-9]\d*\b"                       # TAP / node:test
    r")", re.MULTILINE,
)

# Reporters can emit a failed-test summary even if loading the suite, a fixture,
# or a worker failed. Those diagnostics take precedence over the summary.
_RUNNER_FAILURE = re.compile(
    r"^[ \t]*(?:#\s*|E\s+)?(?:"
    r"(?:Fatal Python error|FATAL ERROR|Segmentation fault|Aborted \(core dumped\))\b|"
    r"(?:SyntaxError|IndentationError|TabError|MemoryError)(?=[: \n]|$)|"
    r"ImportError: Failed to import test module:|ERROR: .*\(unittest\.loader\._FailedTest\.|"
    r"signal:\s*['\"]?SIG[A-Z]+|"
    r"A jest worker process was terminated|exitCode:\s*[1-9]\d*\s+signal:.*\n\s*error: ['\"]test failed['\"]|"
    r"test at [^\n]+:1:1\n✖ [^\n]+\n\s*['\"]test failed['\"]|"
    r"⎯+\s*Failed Suites [1-9]\d*\b|"
    r"_* *ERROR collecting |"
    r"!+ Interrupted: \d+ errors? during collection\b|"
    r"(?:●\s+)?Test suite failed to run|"
    r"(?:collected 0 items|No tests found|.*: command not found)\b"
    r")", re.MULTILINE | re.IGNORECASE,
)

_FIXTURE_FAILURE = re.compile(
    r"^[ \t]*(?:_* *ERROR at (?:setup|teardown) of |ERROR \S+::|"
    r"(?:FAIL|ERROR): (?:setUp|tearDown)(?:Class|Module)\b|"
    r'File ".+", line \d+, in (?:asyncSetUp|asyncTearDown|setUp|tearDown)\s*$|'
    r"failureType:\s*['\"]hookFailed['\"]|at TestHook\.run\b|"
    r'(?:\d+\) )?"(?:before|after) (?:all|each)" hook)', re.MULTILINE,
)

_IMPORT_FAILURE = re.compile(
    r"^[ \t]*(?:#\s*|E\s+)?(?:ImportError:|ModuleNotFoundError:|"
    r"(?:Error(?: \[[A-Z_]+\])?: )?Cannot find (?:module|package)\b|"
    r"code:\s*['\"](?:MODULE_NOT_FOUND|ERR_MODULE_NOT_FOUND)['\"])", re.MULTILINE,
)

# An import can also fail *inside* a test that exercised a mutated code path.
# Trust a named test diagnostic when the reporter distinguishes it from setup.
_EXECUTED_TEST = re.compile(
    r"^[ \t]*(?:ERROR: \w+ \(|FAILED \S+::|failureType:\s*['\"]testCodeFailure['\"]|"
    r"test at [^\n]+:\d+:\d+\n✖ |at (?:async )?TestContext\.|● .+ › |⎯+\s*Failed Tests [1-9]\d*\b)", re.MULTILINE,
)

_RUNNER_TIMEOUT = re.compile(
    r"""failureType:\s*['"]testTimeoutFailure['"]|Test timed out (?:in|after) \d+\s*ms|"""
    r"Exceeded timeout of \d+ ms for a test|Error: Timeout of \d+ms exceeded",
    re.IGNORECASE,
)


def _fixture_run_killed(output: str, root: Optional[Path], mutant_file: Optional[str]) -> bool:
    # A separate body failure still kills the mutant when another fixture fails.
    if re.search(r"^FAILED \S+::|^(?:=+ )?[1-9]\d* failed, ", output, re.MULTILINE):
        return True
    for case in re.split(r"(?m)^(?=(?:FAIL|ERROR): \w+ \()", output)[1:]:
        if "Traceback (most recent call last):" in case and not _FIXTURE_FAILURE.search(case):
            return True
    if root is None or mutant_file is None:
        return False

    # Match the raising frame, not an intermediate call or an unrelated file
    # with the same basename. Python prints frames outermost first; JS reverses them.
    path = "(?:" + re.escape(mutant_file) + "|" + re.escape(str(root / mutant_file)) + ")"
    python_origin = (
        rf'^  File "{path}", line \d+,[^\n]*\n(?: {{4,}}[^\n]*\n)*'
        r'[\w.]+(?::[^\n]*)?$(?!\n\n(?:During handling of|The above exception))'
    )
    pytest_origin = rf"^{path}:\d+: (?:[\w.]+(?:Error|Exception)\b|in [^\n]+\n(?: {{4,}}[^\n]*\n)*E   \w)"
    js_origin = (
        r"^[ \t]*(?:stack: \|-|[\w.]*(?:Error|Exception)(?: \[.+?\])?:[^\n]*)\n"
        rf"[ \t]+(?:at )?(?:[^\n(]*\()?(?:file://)?{path}:\d+:\d+"
    )
    return bool(re.search("|".join((python_origin, pytest_origin, js_origin)), output, re.MULTILINE))


def classify_test_exit(returncode: int, output: str, *, root: Optional[Path] = None,
                       mutant_file: Optional[str] = None) -> str:
    """Score a failed test, including an exception raised during the test body."""
    if returncode == 0:
        return "survived"
    # A shell wrapper may translate a signal into exit status 128 + signum.
    if returncode < 0 or returncode - 128 in signal.valid_signals():
        return "runtime_error"
    output = re.sub(r"\x1b\[[0-9;]*m", "", output)
    if _RUNNER_FAILURE.search(output):
        return "runtime_error"
    if _RUNNER_TIMEOUT.search(output):
        return "timeout"
    if _FIXTURE_FAILURE.search(output):
        return "killed" if _fixture_run_killed(output, root, mutant_file) else "runtime_error"
    if _IMPORT_FAILURE.search(output) and not _EXECUTED_TEST.search(output):
        return "runtime_error"
    if _TEST_FAILURE.search(output) or _ASSERTION_FAILURE.search(output):
        return "killed"
    return "runtime_error"


def check_mutant_syntax(path: Path, *, env: Dict[str, str], timeout_s: float) -> Tuple[Optional[str], str]:
    """Parse JS/TS without executing it. Unsupported runtimes and I/O failures are unscored."""
    if path.suffix.lower() not in JS_TS_EXTENSIONS:
        return None, ""
    if path.suffix.lower() in {".ts", ".mts", ".cts"}:
        # Node --check parses typed .ts files as JavaScript in some releases.
        parse = "require('node:module').stripTypeScriptTypes(require('node:fs').readFileSync(process.argv[1], 'utf8'))"
        cmd = ["node", "-e", parse, str(path.resolve())]
    else:
        cmd = ["node", "--check", str(path.resolve())]
    try:
        proc = subprocess.run(
            cmd, cwd=path.parent, env=env, capture_output=True,
            text=True, errors="replace", timeout=timeout_s, check=False,
        )
    except subprocess.TimeoutExpired:
        return "timeout", "Node syntax check timed out."
    except OSError as exc:
        return "runtime_error", str(exc)
    output = (proc.stderr or proc.stdout).strip()
    if proc.returncode != 0:
        syntax_error = re.search(r"^SyntaxError(?: \[ERR_INVALID_TYPESCRIPT_SYNTAX\])?:", output, re.MULTILINE)
        return ("invalid" if syntax_error else "runtime_error"), output[-600:]
    return None, ""


def run_mutant_command(cmd: Sequence[str], root: Path, env: Dict[str, str], timeout_s: float,
                       *, mutant_file: Optional[str] = None) -> Tuple[str, str]:
    try:
        proc = run_test_process(cmd, root, env, timeout_s)
    except subprocess.TimeoutExpired:
        return "timeout", "Test command timed out."
    except OSError as exc:
        return "runtime_error", str(exc)
    status = classify_test_exit(proc.returncode, proc.stdout, root=root, mutant_file=mutant_file)
    return status, proc.stdout.strip()[-600:]


def _replace_copy_text(root: Path, relative: str, source: str) -> None:
    # Replace the directory entry, so even a hard link created by a test cannot
    # cause a write through to the original inode.
    target = _within_root(root, relative)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp:
        temp.write(source.encode("utf-8"))
        staged = Path(temp.name)
    try:
        shutil.copymode(target, staged)
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)


@contextmanager
def _mutation_trial(snapshot: Path, src_root: Path, command: Sequence[str]) -> Iterator[Tuple[Path, List[str]]]:
    """Only copy the pristine, already filtered snapshot. Its symlinks are relative and internal."""
    with tempfile.TemporaryDirectory(prefix="antislop_trial_") as tmp:
        root = Path(tmp).resolve() / snapshot.name
        shutil.copytree(snapshot, root, symlinks=True)
        yield root, _rewrite_cmd_for_copy(command, src_root, root)


def _run_isolated_mutant(
    mutant: Dict[str, Any], snapshot: Path, src_root: Path, command: Sequence[str],
    env: Dict[str, str], timeout_s: float,
) -> Tuple[str, str]:
    rel = mutant["file"]
    with _mutation_trial(snapshot, src_root, command) as (root, cmd):
        _replace_copy_text(root, rel, mutant["mutated_source"])
        status, detail = check_mutant_syntax(_within_root(root, rel), env=env, timeout_s=timeout_s)
        if status is not None:
            return status, detail
        result = run_mutant_command(cmd, root, env, timeout_s, mutant_file=rel)
        # Still reject a test that redirected the target outside the workspace.
        _within_root(root, rel)
        return result


def _evaluate_mutants(
    selected_mutants: Sequence[Dict[str, Any]],
    snapshot: Path,
    src_root: Path,
    command: Sequence[str],
    env: Dict[str, str],
    timeout_s: float,
) -> Dict[str, List[Dict[str, Any]]]:
    outcomes: Dict[str, List[Dict[str, Any]]] = {
        "survived": [], "killed": [], "timeout": [], "runtime_error": [], "invalid": [],
    }
    for mutant in selected_mutants:
        status, detail = _run_isolated_mutant(mutant, snapshot, src_root, command, env, timeout_s)
        record = _public_mutant_record(mutant)
        if status in {"invalid", "runtime_error", "timeout"}:
            record["detail"] = detail
        outcomes[status].append(record)
    return outcomes


def _default_test_cmd_for_targets(targets: Dict[str, Optional[Set[int]]]) -> List[str]:
    langs = {detect_language(rel) for rel in targets if is_mutable_path(rel)}
    if langs == {"js_ts"}:
        return ["node", "--test"]
    return [sys.executable, "-B", "-m", "unittest", "discover"]


def run_diff_mutation(
    repo_root: Path | str,
    targets: Dict[str, Optional[Set[int]]],
    *,
    test_cmd: Optional[Sequence[str]] = None,
    max_mutants: int = DEFAULT_MAX_MUTANTS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    min_kill_rate: float = DEFAULT_MIN_KILL_RATE,
    mode: str = "diff",
) -> Dict[str, Any]:
    """Run diff-scoped Python/JS/TS mutation testing inside an isolated temporary copy of repo_root."""
    src_root = Path(repo_root).resolve()
    cmd_list = list(test_cmd) if test_cmd else _default_test_cmd_for_targets(targets)
    if not src_root.is_dir():
        return _baseline_failure_report(
            mode=mode, cmd_list=cmd_list, min_kill_rate=min_kill_rate,
            error=f"Repository root directory not found: {src_root}",
        )

    for rel in targets:
        _within_root(src_root, rel)

    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    with tempfile.TemporaryDirectory(prefix="antislop_mutate_") as tmp:
        copy_root = Path(tmp).resolve() / src_root.name
        _copy_mutation_workspace(src_root, copy_root)

        valid_targets = [
            (_dc._normalize_relpath(rel), targets[rel])
            for rel in sorted(targets)
            if is_mutable_path(_dc._normalize_relpath(rel))
            and _within_root(copy_root, _dc._normalize_relpath(rel)).is_file()
        ]
        changed_lines_map: Dict[str, Optional[List[int]]] = {}
        buckets: List[List[Dict[str, Any]]] = []
        for rel, line_set in valid_targets:
            text = _within_root(copy_root, rel).read_text(encoding="utf-8")
            changed_lines_map[rel] = sorted(line_set) if line_set is not None else None
            bucket = generate_scoped_mutants(rel, text, target_lines=line_set, max_per_file=max_mutants)
            if bucket:
                buckets.append(bucket)

        selected = _interleave_buckets(buckets, max_mutants)
        baseline = {"passed": None, "returncode": None, "duration_s": 0.0, "error": None}
        if selected:
            with _mutation_trial(copy_root, src_root, cmd_list) as (trial, cmd):
                base_ok, base_dur, base_rc, base_err, base_tail = _run_baseline_check(cmd, trial, env, timeout_s)
            if not base_ok:
                return _baseline_failure_report(
                    mode=mode, cmd_list=cmd_list, min_kill_rate=min_kill_rate,
                    error=base_err, returncode=base_rc, duration_s=base_dur, output_tail=base_tail,
                )
            baseline.update(passed=True, returncode=0, duration_s=round(base_dur, 3))
        outcomes = _evaluate_mutants(
            selected, copy_root, src_root, cmd_list, env, timeout_s
        )

        tested = len(selected)
        killed = len(outcomes["killed"])
        scored = killed + len(outcomes["survived"])
        kill_rate = killed / scored if scored else None
        passed_gate = kill_rate is not None and kill_rate >= min_kill_rate
        if tested == 0:
            exit_code = 3
        elif not scored:
            exit_code = 2
        else:
            exit_code = 0 if passed_gate else 1
        return {
            "ok": passed_gate,
            "exit_code": exit_code,
            "mode": mode,
            "test_cmd": cmd_list,
            "baseline": baseline,
            "scope": {"files_targeted": [rel for rel, _ in valid_targets], "changed_lines": changed_lines_map},
            "summary": {
                "mutants_generated": sum(len(b) for b in buckets),
                "mutants_tested": tested,
                "scored": scored,
                "killed": killed,
                "survived": len(outcomes["survived"]),
                "timed_out": len(outcomes["timeout"]),
                "runtime_errors": len(outcomes["runtime_error"]),
                "invalid": len(outcomes["invalid"]),
                "kill_rate": round(kill_rate, 4) if kill_rate is not None else None,
                "min_kill_rate": min_kill_rate,
            },
            "survived_mutants": outcomes["survived"],
            "killed_mutants": outcomes["killed"],
            "timed_out_mutants": outcomes["timeout"],
            "runtime_error_mutants": outcomes["runtime_error"],
            "invalid_mutants": outcomes["invalid"],
        }


def run_mutation_for_files(
    workspace_root: Path | str,
    rel_paths: Sequence[str],
    *,
    test_cmd: Optional[Sequence[str]] = None,
    max_mutants: int = DEFAULT_MAX_MUTANTS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    min_kill_rate: float = DEFAULT_MIN_KILL_RATE,
) -> Dict[str, Any]:
    """Run whole-file Python/JS/TS mutation testing across explicit relative file paths."""
    targets: Dict[str, Optional[Set[int]]] = {
        _dc._normalize_relpath(rel): None for rel in rel_paths
    }
    return run_diff_mutation(
        workspace_root,
        targets,
        test_cmd=test_cmd,
        max_mutants=max_mutants,
        timeout_s=timeout_s,
        min_kill_rate=min_kill_rate,
        mode="files",
    )


def _format_survived_section(survived: Sequence[Dict[str, Any]], *, markdown: bool) -> List[str]:
    lines: List[str] = []
    if markdown:
        lines.extend(["### Survived Mutants (Test Suite Blind Spots)", ""])
        for idx, m in enumerate(survived, start=1):
            lines.append(f"{idx}. `{m['file']}:{m['line']}` (`{m['operator']}`)")
            lines.append(f"   - **Original:** `{m['original_line']}`")
            lines.append(f"   - **Mutated:** `{m['mutated_line']}`")
            lines.append("")
    else:
        heading = "Survived Mutants (Test Suite Blind Spots)"
        lines.extend([heading, "-" * len(heading)])
        for idx, m in enumerate(survived, start=1):
            lines.append(f"{idx}. {m['file']}:{m['line']} [{m['operator']}] ({m['description']})")
            lines.append(f"   Original: {m['original_line']}")
            lines.append(f"   Mutated:  {m['mutated_line']}")
            lines.append("")
    return lines


def format_mutation_report(report: Dict[str, Any], *, markdown: bool = False) -> str:
    """Format mutation testing results in crisp plain English or Markdown."""
    baseline = report["baseline"]
    summary = report["summary"]
    survived = report["survived_mutants"]
    header = ["## Anti-Slop Diff-Scoped Mutation Report", ""] if markdown else [
        "Anti-Slop Diff-Scoped Mutation Report", "=====================================",
    ]
    if baseline["passed"] is None:
        return "\n".join(header + ["No mutable executable Python or JS/TS lines found in the selected scope.",
                                   "Baseline test command skipped."])
    if not baseline["passed"]:
        status_line = f"- **Baseline tests:** FAILED ({baseline['error']})" if markdown else f"Baseline tests: FAILED ({baseline['error']})"
        lines = header + [status_line]
        if baseline.get("output_tail"):
            lines.extend(["", baseline["output_tail"]])
        return "\n".join(lines).rstrip()

    tested, killed, surv_n, timed_out = (
        summary["mutants_tested"], summary["killed"], summary["survived"], summary["timed_out"],
    )
    rate_str = f"{summary['kill_rate']:.1%}" if summary["kill_rate"] is not None else "N/A"
    min_rate = summary["min_kill_rate"]
    status = "PASS" if report["ok"] else "FAIL"
    n_files = len(report["scope"]["files_targeted"])
    if markdown:
        lines = header + [
            f"- **Baseline tests:** PASSED ({baseline['duration_s']:.2f}s)",
            f"- **Targeted files:** {n_files}",
            f"- **Mutants:** {tested} selected, {summary['scored']} scored, {killed} killed, {surv_n} survived",
            f"- **Unscored:** {timed_out} timed out, {summary['runtime_errors']} runtime errors, {summary['invalid']} invalid",
            f"- **Kill rate:** {rate_str} (threshold: {min_rate:.0%}) -> **{status}**",
            "",
        ]
    else:
        lines = header + [
            f"Baseline tests: PASSED ({baseline['duration_s']:.2f}s)",
            f"Targeted files: {n_files}",
            f"Mutants selected: {tested} | Scored: {summary['scored']} | Killed: {killed} | Survived: {surv_n}",
            f"Unscored: {timed_out} timed out, {summary['runtime_errors']} runtime errors, {summary['invalid']} invalid",
            f"Kill rate: {rate_str} (minimum: {min_rate:.0%}) -> {status}",
            "",
        ]
    if tested == killed:
        lines.append(f"All {tested} mutants on your changed lines were killed by the test suite.")
    elif survived:
        lines.extend(_format_survived_section(survived, markdown=markdown))
    return "\n".join(lines).rstrip()


def _resolve_targets_from_files(
    raw_specs: Sequence[str],
    *,
    raw_root: Path,
    root: Path,
    toplevel: Optional[Path],
) -> Dict[str, Optional[Set[int]]]:
    targets: Dict[str, Optional[Set[int]]] = {}
    for raw in raw_specs:
        path_str, line_set = parse_file_target_spec(raw)
        p = Path(path_str)
        rel = _dc._normalize_relpath(path_str)
        if p.is_absolute():
            try:
                rel = str(p.resolve().relative_to(root)).replace("\\", "/")
            except ValueError:
                raise ValueError(f"File '{path_str}' is outside repo root '{root}'.")
        elif toplevel is not None and raw_root != toplevel:
            cand = (raw_root / p).resolve()
            if cand.is_file():
                try:
                    rel = str(cand.relative_to(toplevel)).replace("\\", "/")
                except ValueError:
                    pass
        if rel not in targets:
            targets[rel] = line_set
        elif targets[rel] is None or line_set is None:
            targets[rel] = None
        else:
            targets[rel].update(line_set)
    return targets


def _resolve_diff_targets(args: argparse.Namespace, root: Path) -> Dict[str, Optional[Set[int]]]:
    if args.diff is not None:
        from gates.git_diff import read_patch
        return targets_from_diff(read_patch(root, args.diff), repo_root=root)
    if args.base is not None:
        rc, diff_text, git_err = _review._collect_git_diff(root, base_ref=args.base)
        if rc != 0:
            raise ValueError(f"Unable to read git diff in {root}: {git_err.strip()}")
        return targets_from_diff(diff_text, repo_root=root, revision="HEAD")
    piped = "" if sys.stdin.isatty() else sys.stdin.read()
    if piped.strip():
        return targets_from_diff(piped, repo_root=root)
    rc, diff_text, git_err = _review._collect_git_diff(root, include_untracked=not args.no_untracked)
    if rc != 0:
        raise ValueError(
            f"Unable to read git diff in {root}: {git_err.strip()} "
            "(pass --files or --diff outside a git repository)."
        )
    return targets_from_diff(diff_text, repo_root=root)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run diff-scoped mutation testing in an isolated temp copy to verify "
            "whether your tests catch real bugs introduced on your changed Python or JS/TS lines."
        )
    )
    parser.add_argument("--diff", default=None, help="Path to unified diff, or '-' for stdin.")
    parser.add_argument("--base", default=None, help="Git base ref to diff against (e.g., origin/main).")
    parser.add_argument("--no-untracked", action="store_true", help="Exclude untracked source files when auto-diffing git.")
    parser.add_argument("--files", nargs="+", default=None, help="Explicit Python or JS/TS files to mutate (optional :LINE or :START-END).")
    parser.add_argument("--repo-root", default=".", help="Target repository root (default: '.').")
    parser.add_argument("--test-cmd", default=None, help='Test command to run (default: unittest for Python, "node --test" for JS/TS).')
    parser.add_argument("--max-mutants", type=int, default=DEFAULT_MAX_MUTANTS, help=f"Max mutants (default: {DEFAULT_MAX_MUTANTS}).")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help=f"Per-mutant timeout seconds (default: {DEFAULT_TIMEOUT_S:g}).")
    parser.add_argument("--min-kill-rate", type=float, default=DEFAULT_MIN_KILL_RATE, help=f"Minimum kill rate to exit 0 (default: {DEFAULT_MIN_KILL_RATE}; 0 for report-only).")
    parser.add_argument("--markdown", action="store_true", help="Format output as Markdown.")
    parser.add_argument("--json", action="store_true", dest="emit_json", help="Emit structured JSON.")
    parser.add_argument("paths", nargs="*", metavar="PATH", help="Optional positional Python or JS/TS file targets.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.max_mutants < 1 or args.timeout <= 0 or not (0.0 <= args.min_kill_rate <= 1.0):
        print("error: invalid numeric threshold (--max-mutants >= 1, --timeout > 0, 0.0 <= --min-kill-rate <= 1.0)", file=sys.stderr)
        return 2

    raw_root = Path(args.repo_root).resolve()
    toplevel = _review._resolve_git_toplevel(raw_root) if args.repo_root == "." else None
    root = toplevel if toplevel is not None else raw_root
    cmd_tokens = shlex.split(args.test_cmd) if args.test_cmd else None

    try:
        raw_files = list(args.files or []) + list(args.paths or [])
        if raw_files:
            mode = "files"
            targets = _resolve_targets_from_files(raw_files, raw_root=raw_root, root=root, toplevel=toplevel)
        else:
            mode = "diff"
            targets = _resolve_diff_targets(args, root)
        report = run_diff_mutation(
            root, targets, test_cmd=cmd_tokens, max_mutants=args.max_mutants,
            timeout_s=args.timeout, min_kill_rate=args.min_kill_rate, mode=mode,
        )
    except (OSError, ValueError) as exc:
        if args.emit_json:
            print(json.dumps({"ok": False, "exit_code": 2, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(report, indent=2) if args.emit_json else format_mutation_report(report, markdown=args.markdown))
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
