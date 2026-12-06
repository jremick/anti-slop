#!/usr/bin/env python3
"""C# lexical scanning and Layer-1 diff helpers.

Zero third-party dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple


CS_EXTENSIONS = frozenset({".cs"})
CS_SKIP_ATTR_START_RE = re.compile(
    r"\[\s*(?:(?:global::)?(?:Xunit(?:\.v3)?)\.)?"
    r"(?:Fact|Theory|StaFact|StaTheory|SkippableFact|SkippableTheory)(?:Attribute)?\s*\("
)
CS_SKIP_ARG_RE = re.compile(r"\bSkip\s*=\s*(?!null\b)\S")
CS_IGNORE_ATTR_RE = re.compile(
    r"(?:[\[,]\s*|(?:\b(?:NUnit\.Framework|Microsoft\.VisualStudio\.TestTools\.UnitTesting)\.))Ignore(?:Attribute)?(?=\s*(?:\(|\]|,))"
)
CS_RUNTIME_SKIP_RE = re.compile(r"\b(?:Assert\s*\.\s*(?:Skip|Ignore)|Skip\s*\.\s*(?:If|IfNot))\s*\(")
CS_PRAGMA_DISABLE_RE = re.compile(r"^\s*#\s*pragma\s+warning\s+disable\b(.*)$")
CS_NULLABLE_DISABLE_RE = re.compile(r"^\s*#\s*nullable\s+disable\b")
CS_SUPPRESS_ATTR_START_RE = re.compile(
    r"\[\s*(?:(?:assembly|module|return|type|method|property|field)\s*:\s*)?"
    r"(?:(?:global::)?System\.Diagnostics\.CodeAnalysis\.)?SuppressMessage(?:Attribute)?\s*\("
)
CS_JUSTIFICATION_RE = re.compile(r'\bJustification\s*=\s*(?:@?"([^"]*)"|nameof\s*\(\s*([^)]+)\s*\))')
CS_WARNING_ID_RE = re.compile(r"^[A-Za-z]{1,10}\d{3,6}$")
CS_BROAD_CATCH_RE = re.compile(r"\bcatch\b(?:\s*\(\s*(?:(?:global::)?System\.)?Exception(?:\s+[A-Za-z_]\w*)?\s*\))?")
CS_DEBUGGER_RE = re.compile(r"\b(?:(?:global::)?System\.Diagnostics\.)?Debugger\s*\.\s*(?:Break|Launch)\s*\(")


def is_cs_path(path: str) -> bool:
    return path.lower().endswith(".cs")


def _count_quotes(line: str, pos: int) -> int:
    end = pos
    while end < len(line) and line[end] == '"':
        end += 1
    return end - pos


def _consume_cs_multiline(
    line: str, i: int, lineno: int, state: Dict[str, Any],
    chars: List[str], block_buf: List[str], comments: List[Tuple[int, str]],
) -> int:
    if state["in_block"]:
        if line[i : i + 2] == "*/":
            comments.append((lineno, "".join(block_buf)))
            block_buf.clear()
            state["in_block"] = False
            chars.append(" ")
            return i + 2
        block_buf.append(line[i])
        return i + 1
    if state["raw_quotes"] > 0:
        qcount = _count_quotes(line, i)
        if qcount >= state["raw_quotes"]:
            step = state["raw_quotes"]
            chars.append('"' * step)
            state["raw_quotes"] = 0
            return i + step
        return i + max(1, qcount)
    if line[i : i + 2] == '""':
        return i + 2
    if line[i] == '"':
        state["in_verbatim"] = False
        chars.append('"')
    return i + 1


def _open_cs_token(
    line: str, i: int, lineno: int, state: Dict[str, Any],
    chars: List[str], block_buf: List[str], comments: List[Tuple[int, str]],
) -> Tuple[int, str]:
    """Handle comment/string openers at `i`; return `(next_index, quote_char)` or `(-1, '')`."""
    if line[i : i + 2] == "//":
        comments.append((lineno, line[i + 2 :]))
        return len(line), ""
    if line[i : i + 2] == "/*":
        state["in_block"] = True
        block_buf.clear()
        chars.append(" ")
        return i + 2, ""
    if line[i : i + 2] == '@"' or line[i : i + 3] in ('$@"', '@$"'):
        state["in_verbatim"] = True
        chars.append('"')
        return i + (2 if line[i : i + 2] == '@"' else 3), ""
    if line[i] == '"':
        qcount = _count_quotes(line, i)
        if qcount >= 3:
            state["raw_quotes"] = qcount
            chars.append('"' * qcount)
            return i + qcount, ""
        chars.append('"')
        return i + 1, '"'
    if line[i] == "'":
        chars.append("'")
        return i + 1, "'"
    return -1, ""


def _scan_cs_single_line(
    line: str, lineno: int, state: Dict[str, Any], comments: List[Tuple[int, str]]
) -> str:
    chars: List[str] = []
    block_buf: List[str] = []
    quote_char = ""
    i = 0
    n = len(line)
    while i < n:
        if state["in_block"] or state["raw_quotes"] > 0 or state["in_verbatim"]:
            i = _consume_cs_multiline(line, i, lineno, state, chars, block_buf, comments)
            continue
        if quote_char:
            if line[i] == "\\" and i + 1 < n:
                i += 2
            elif line[i] == quote_char:
                chars.append(quote_char)
                quote_char = ""
                i += 1
            else:
                i += 1
            continue
        nxt, q = _open_cs_token(line, i, lineno, state, chars, block_buf, comments)
        if nxt != -1:
            i, quote_char = nxt, q
            continue
        chars.append(line[i])
        i += 1
    if state["in_block"] and block_buf:
        comments.append((lineno, "".join(block_buf)))
    return "".join(chars)


def scan_cs_lines(lines: Sequence[str]) -> Tuple[List[str], List[Tuple[int, str]]]:
    """Stateful C# scanner returning (code_only_lines, [(1-based lineno, comment_body)])."""
    state: Dict[str, Any] = {"in_block": False, "in_verbatim": False, "raw_quotes": 0}
    comments: List[Tuple[int, str]] = []
    code_only = [_scan_cs_single_line(line, idx + 1, state, comments) for idx, line in enumerate(lines)]
    return code_only, comments


def _balanced_paren_span(text: str, open_pos: int) -> Tuple[str, int]:
    depth = 0
    in_str = False
    i = open_pos
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_pos + 1 : i], i + 1
        i += 1
    return text[open_pos + 1 :], n


def extract_brace_block(
    code_only: Sequence[str], start_idx: int, start_col: int = 0
) -> Optional[Tuple[int, int, List[str]]]:
    """Find `{ ... }` at/after `(start_idx, start_col)`; return `(open_idx, end_excl, body_lines)`."""
    n = len(code_only)
    open_idx = start_idx
    brace_pos = code_only[open_idx].find("{", start_col)
    while brace_pos == -1:
        open_idx += 1
        if open_idx >= n:
            return None
        brace_pos = code_only[open_idx].find("{")
        if brace_pos == -1 and code_only[open_idx].strip():
            return None
    after = code_only[open_idx][brace_pos + 1 :]
    depth = 1 + after.count("{") - after.count("}")
    if depth == 0:
        inner = after[: after.rfind("}")].strip()
        return open_idx, open_idx + 1, ([inner] if inner else [])
    body = [after.strip()] if after.strip() else []
    j = open_idx + 1
    while j < n and depth > 0:
        cur = code_only[j]
        depth += cur.count("{") - cur.count("}")
        text = cur.strip() if depth > 0 else cur.rsplit("}", 1)[0].strip()
        if text:
            body.append(text)
        j += 1
    return (open_idx, j, body) if depth == 0 else None


def find_cs_test_skips(source: str) -> List[Tuple[int, str]]:
    """Return [(1-based lineno, label)] for C# xUnit/NUnit/MSTest skip markers."""
    lines = source.splitlines()
    code_only, _ = scan_cs_lines(lines)
    raw_joined = "\n".join(lines)
    hits: List[Tuple[int, str]] = []
    for m in CS_SKIP_ATTR_START_RE.finditer(raw_joined):
        lineno = raw_joined.count("\n", 0, m.start()) + 1
        if CS_SKIP_ATTR_START_RE.search(code_only[lineno - 1]):
            inner, _ = _balanced_paren_span(raw_joined, m.end() - 1)
            if CS_SKIP_ARG_RE.search(inner):
                hits.append((lineno, m.group(0).strip() + "Skip=...)"))
    for idx, line in enumerate(code_only, start=1):
        if CS_IGNORE_ATTR_RE.search(line):
            hits.append((idx, "[Ignore]"))
        m = CS_RUNTIME_SKIP_RE.search(line)
        if m:
            hits.append((idx, m.group(0).strip()))
    return hits


def _has_cs_rationale(comments_by_line: Dict[int, List[str]], code_only: Sequence[str], lineno: int) -> bool:
    if re.search(r"[A-Za-z]{2,}", " ".join(c.strip() for c in comments_by_line.get(lineno, ()))):
        return True
    prev = lineno - 1
    if prev < 1 or code_only[prev - 1].strip():
        return False
    prev_txt = " ".join(c.strip() for c in comments_by_line.get(prev, ())).lstrip("/").strip()
    return bool(re.search(r"[A-Za-z]{2,}", prev_txt))


def _find_cs_directive_suppressions(
    code_only: Sequence[str], comments_by_line: Dict[int, List[str]]
) -> List[Tuple[int, str]]:
    hits: List[Tuple[int, str]] = []
    for lineno, line in enumerate(code_only, start=1):
        pm = CS_PRAGMA_DISABLE_RE.match(line)
        if pm:
            tokens = [t.strip() for t in re.split(r"[,\s]+", pm.group(1).strip()) if t.strip()]
            if not (tokens and all(CS_WARNING_ID_RE.match(t) for t in tokens)):
                hits.append((lineno, "blanket '#pragma warning disable' without warning code(s) and reason"))
            elif not _has_cs_rationale(comments_by_line, code_only, lineno):
                hits.append((lineno, "unjustified '#pragma warning disable' without a reason comment"))
        elif CS_NULLABLE_DISABLE_RE.match(line) and not _has_cs_rationale(comments_by_line, code_only, lineno):
            hits.append((lineno, "unjustified '#nullable disable' without a reason comment"))
    return hits


def find_cs_suppressions(source: str) -> List[Tuple[int, str]]:
    """Return [(1-based lineno, issue)] for unjustified C# warning/nullable suppressions."""
    raw_lines = source.splitlines()
    code_only, comments = scan_cs_lines(raw_lines)
    comments_by_line: Dict[int, List[str]] = {}
    for ln, body in comments:
        comments_by_line.setdefault(ln, []).append(body)
    hits = _find_cs_directive_suppressions(code_only, comments_by_line)
    raw_joined = "\n".join(raw_lines)
    for m in CS_SUPPRESS_ATTR_START_RE.finditer(raw_joined):
        lineno = raw_joined.count("\n", 0, m.start()) + 1
        if "SuppressMessage" not in code_only[lineno - 1]:
            continue
        inner, _ = _balanced_paren_span(raw_joined, m.end() - 1)
        jm = CS_JUSTIFICATION_RE.search(inner)
        reason = (jm.group(1) or jm.group(2) or "").strip() if jm else ""
        if not re.search(r"[A-Za-z0-9]{2,}", reason):
            hits.append((lineno, "unjustified '[SuppressMessage]' without a non-empty Justification"))
    return hits


def find_cs_broad_catches(code_only: Sequence[str]) -> List[Tuple[int, int, List[str]]]:
    """Return [(catch_1based, close_1based, non_blank_body_lines)] for broad C# catch blocks."""
    hits: List[Tuple[int, int, List[str]]] = []
    for idx, line in enumerate(code_only):
        m = CS_BROAD_CATCH_RE.search(line)
        if not m or line[m.end() :].lstrip().startswith(("(", "when")):
            continue
        blk = extract_brace_block(code_only, idx, start_col=m.end())
        if blk is not None:
            hits.append((idx + 1, blk[1], blk[2]))
    return hits


def find_cs_silent_catches(code_only: Sequence[str]) -> List[Tuple[int, int]]:
    return [(start, end) for start, end, body in find_cs_broad_catches(code_only) if not body]


def find_cs_debug_leftovers(code_only: Sequence[str]) -> List[Tuple[int, str]]:
    return [
        (idx, m.group(0).strip())
        for idx, line in enumerate(code_only, start=1)
        for m in [CS_DEBUGGER_RE.search(line)]
        if m
    ]
