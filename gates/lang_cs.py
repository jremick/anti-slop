#!/usr/bin/env python3
"""C# lexical scanning and Layer-1 diff helpers.

Zero third-party dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple


CS_EXTENSIONS = frozenset({".cs"})
DOTNET_BUILD_FILENAMES = frozenset({"directory.build.props", "directory.build.targets", ".editorconfig"})
DOTNET_TEST_DIR_RE = re.compile(
    r"^.+\.(?:Tests?|UnitTests?|IntegrationTests?|FunctionalTests?|AcceptanceTests?|Specs?)$",
    re.IGNORECASE,
)
CS_SKIP_ATTR_START_RE = re.compile(
    r"\[\s*(?:(?:global::)?(?:Xunit(?:\.v3)?|NUnit\.Framework|Microsoft\.VisualStudio\.TestTools\.UnitTesting)\.)?"
    r"(?:Fact|Theory|StaFact|StaTheory|SkippableFact|SkippableTheory|Test|TestCase|TestCaseSource|TestMethod|DataTestMethod)"
    r"(?:Attribute)?\s*\("
)
CS_SKIP_ARG_RE = re.compile(
    r"\b(?:Skip|Ignore|IgnoreReason)\s*=\s*(?!null\b)\S|\bExplicit\s*=\s*true\b"
)
CS_IGNORE_ATTR_RE = re.compile(
    r"(?:[\[,]\s*|(?:\b(?:NUnit\.Framework|Microsoft\.VisualStudio\.TestTools\.UnitTesting)\.))(?:Ignore|Explicit)(?:Attribute)?(?=\s*(?:\(|\]|,))"
)
CS_RUNTIME_SKIP_RE = re.compile(
    r"\b(?:Assert\s*\.\s*(?:Skip|SkipWhen|SkipUnless|Ignore)|Skip\s*\.\s*(?:If|IfNot))\s*\("
)
CS_PRAGMA_DISABLE_RE = re.compile(r"^\s*#\s*pragma\s+warning\s+disable\b(.*)$")
CS_NULLABLE_DISABLE_RE = re.compile(r"^\s*#\s*nullable\s+disable\b")
CS_SUPPRESS_ATTR_START_RE = re.compile(
    r"\[\s*(?:(?:assembly|module|return|type|method|property|field)\s*:\s*)?"
    r"(?:(?:global::)?System\.Diagnostics\.CodeAnalysis\.)?SuppressMessage(?:Attribute)?\s*\("
)
CS_JUSTIFICATION_RE = re.compile(r'\bJustification\s*=\s*(?:@?"([^"]*)"|nameof\s*\(\s*([^)]+)\s*\))')
CS_WARNING_ID_RE = re.compile(r"^[A-Za-z]{1,10}\d{3,6}$")
CS_BROAD_CATCH_RE = re.compile(
    r"\bcatch\b(?:\s*\(\s*(?:(?:global::)?System\.)?Exception(?:\s+[A-Za-z_]\w*)?\s*\))?"
)
CS_WHEN_TRUE_RE = re.compile(r"^when\s*\(\s*true\s*\)\s*(?:\{|$)")
CS_NOOP_DISCARD_RE = re.compile(r"^(?:;\s*|_\s*=\s*[A-Za-z_]\w*\s*;\s*)$")
CS_DEBUGGER_RE = re.compile(r"\b(?:(?:global::)?System\.Diagnostics\.)?Debugger\s*\.\s*(?:Break|Launch)\s*\(")
CSPROJ_NOWARN_RE = re.compile(r"<NoWarn\b[^>]*>([^<]+)</NoWarn>", re.IGNORECASE)
CSPROJ_TREAT_WARN_FALSE_RE = re.compile(r"<TreatWarningsAsErrors\b[^>]*>\s*false\s*</TreatWarningsAsErrors>", re.IGNORECASE)
XML_COMMENT_RE = re.compile(r"<!--(.*?)-->")
EDITORCONFIG_NONE_RE = re.compile(r"^\s*dotnet_diagnostic\.[A-Za-z0-9_]+\.severity\s*=\s*none\b", re.IGNORECASE)


def is_cs_path(path: str) -> bool:
    return path.lower().endswith(".cs")


def is_dotnet_build_config(path: str) -> bool:
    low = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return low.endswith((".csproj", ".props", ".targets")) or low in DOTNET_BUILD_FILENAMES


def _count_quotes(line: str, pos: int) -> int:
    end = pos
    while end < len(line) and line[end] == '"':
        end += 1
    return end - pos


def _step_interp_expr(line: str, i: int, state: Dict[str, Any]) -> int:
    """Advance inside a `{...}` interpolation hole (handling nested quotes and braces)."""
    n = len(line)
    inner_q = state["inner_q"]
    if inner_q:
        if line[i] == "\\" and i + 1 < n:
            return i + 2
        if line[i] == inner_q:
            state["inner_q"] = ""
        return i + 1
    if line[i] in ('"', "'"):
        state["inner_q"] = line[i]
    elif line[i] == "{":
        state["interp_braces"] += 1
    elif line[i] == "}":
        state["interp_braces"] -= 1
    return i + 1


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
    if state["verbatim_interp"] and state["interp_braces"] > 0:
        return _step_interp_expr(line, i, state)
    if state["verbatim_interp"] and line[i : i + 2] in ("{{", "}}"):
        return i + 2
    if state["verbatim_interp"] and line[i] == "{":
        state["interp_braces"] = 1
        return i + 1
    if line[i : i + 2] == '""':
        return i + 2
    if line[i] == '"':
        state["in_verbatim"] = False
        state["verbatim_interp"] = False
        chars.append('"')
    return i + 1


def _open_cs_token(
    line: str, i: int, lineno: int, state: Dict[str, Any],
    chars: List[str], block_buf: List[str], comments: List[Tuple[int, str]],
) -> Tuple[int, str, bool]:
    """Handle comment/string openers at `i`; return `(next_index, quote_char, is_interp)`."""
    if line[i : i + 2] == "//":
        comments.append((lineno, line[i + 2 :]))
        return len(line), "", False
    if line[i : i + 2] == "/*":
        state["in_block"] = True
        block_buf.clear()
        chars.append(" ")
        return i + 2, "", False
    if line[i : i + 2] == '@"' or line[i : i + 3] in ('$@"', '@$"'):
        state["in_verbatim"] = True
        state["verbatim_interp"] = line[i : i + 3] in ('$@"', '@$"')
        chars.append('"')
        return i + (3 if state["verbatim_interp"] else 2), "", False
    if line[i : i + 2] == '$"':
        qcount = _count_quotes(line, i + 1)
        if qcount >= 3:
            state["raw_quotes"] = qcount
            chars.append('"' * qcount)
            return i + 1 + qcount, "", False
        chars.append('"')
        return i + 2, '"', True
    if line[i] == '"':
        qcount = _count_quotes(line, i)
        if qcount >= 3:
            state["raw_quotes"] = qcount
            chars.append('"' * qcount)
            return i + qcount, "", False
        chars.append('"')
        return i + 1, '"', False
    if line[i] == "'":
        chars.append("'")
        return i + 1, "'", False
    return -1, "", False


def _step_cs_quote(line: str, i: int, quote_char: str, in_interp: bool, state: Dict[str, Any], chars: List[str]) -> Tuple[int, str, bool]:
    if in_interp and state["interp_braces"] > 0:
        return _step_interp_expr(line, i, state), quote_char, True
    if in_interp and line[i : i + 2] in ("{{", "}}"):
        return i + 2, quote_char, True
    if in_interp and line[i] == "{":
        state["interp_braces"] = 1
        return i + 1, quote_char, True
    if line[i] == "\\" and i + 1 < len(line):
        return i + 2, quote_char, in_interp
    if line[i] == quote_char:
        chars.append(quote_char)
        return i + 1, "", False
    return i + 1, quote_char, in_interp


def _scan_cs_single_line(
    line: str, lineno: int, state: Dict[str, Any], comments: List[Tuple[int, str]]
) -> str:
    chars: List[str] = []
    block_buf: List[str] = []
    quote_char = ""
    in_interp = False
    i = 0
    n = len(line)
    while i < n:
        if state["in_block"] or state["raw_quotes"] > 0 or state["in_verbatim"]:
            i = _consume_cs_multiline(line, i, lineno, state, chars, block_buf, comments)
            continue
        if quote_char:
            i, quote_char, in_interp = _step_cs_quote(line, i, quote_char, in_interp, state, chars)
            continue
        nxt, q, interp = _open_cs_token(line, i, lineno, state, chars, block_buf, comments)
        if nxt != -1:
            i, quote_char, in_interp = nxt, q, interp
            continue
        chars.append(line[i])
        i += 1
    if state["in_block"] and block_buf:
        comments.append((lineno, "".join(block_buf)))
    return "".join(chars)


def scan_cs_lines(lines: Sequence[str]) -> Tuple[List[str], List[Tuple[int, str]]]:
    """Stateful C# scanner returning (code_only_lines, [(1-based lineno, comment_body)])."""
    state: Dict[str, Any] = {
        "in_block": False, "in_verbatim": False, "verbatim_interp": False,
        "raw_quotes": 0, "interp_braces": 0, "inner_q": "",
    }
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
                hits.append((lineno, m.group(0).strip() + "Skip/Ignore/Explicit)"))
    for idx, line in enumerate(code_only, start=1):
        im = CS_IGNORE_ATTR_RE.search(line)
        if im:
            hits.append((idx, f"[{im.group(0).strip('[, ')}]"))
        rm = CS_RUNTIME_SKIP_RE.search(line)
        if rm:
            hits.append((idx, rm.group(0).strip()))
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


def _has_xml_rationale(lines: Sequence[str], idx: int) -> bool:
    for pos in (idx, idx - 1):
        if 0 <= pos < len(lines):
            for cm in XML_COMMENT_RE.finditer(lines[pos]):
                if re.search(r"[A-Za-z]{2,}", cm.group(1)):
                    return True
    return False


def _find_editorconfig_suppressions(lines: Sequence[str]) -> List[Tuple[int, str]]:
    hits: List[Tuple[int, str]] = []
    for idx, line in enumerate(lines):
        if not EDITORCONFIG_NONE_RE.match(line):
            continue
        same_c = line.split("#", 1)[1] if "#" in line else ""
        prev_c = lines[idx - 1].lstrip()[1:] if idx > 0 and lines[idx - 1].lstrip().startswith("#") else ""
        if not re.search(r"[A-Za-z]{2,}", same_c + " " + prev_c):
            hits.append((idx + 1, "unjustified '.editorconfig' diagnostic severity=none without a reason comment"))
    return hits


def find_dotnet_build_suppressions(rel_path: str, source: str) -> List[Tuple[int, str]]:
    """Detect unjustified <NoWarn>, <TreatWarningsAsErrors>false, and .editorconfig severity=none."""
    lines = source.splitlines()
    low = rel_path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if low == ".editorconfig":
        return _find_editorconfig_suppressions(lines)
    hits: List[Tuple[int, str]] = []
    for idx, line in enumerate(lines):
        cleaned = XML_COMMENT_RE.sub("", line)
        nm = CSPROJ_NOWARN_RE.search(cleaned)
        if nm and nm.group(1).strip() and not _has_xml_rationale(lines, idx):
            hits.append((idx + 1, "unjustified '<NoWarn>' suppression without an XML rationale comment"))
        elif CSPROJ_TREAT_WARN_FALSE_RE.search(cleaned) and not _has_xml_rationale(lines, idx):
            hits.append((idx + 1, "'<TreatWarningsAsErrors>false</TreatWarningsAsErrors>' weakens build enforcement without a rationale comment"))
    return hits


def find_cs_broad_catches(code_only: Sequence[str]) -> List[Tuple[int, int, List[str]]]:
    """Return [(catch_1based, close_1based, non_blank_body_lines)] for broad C# catch blocks."""
    hits: List[Tuple[int, int, List[str]]] = []
    for idx, line in enumerate(code_only):
        m = CS_BROAD_CATCH_RE.search(line)
        if not m:
            continue
        tail = line[m.end() :].lstrip()
        if tail.startswith("(") or (tail.startswith("when") and not CS_WHEN_TRUE_RE.match(tail)):
            continue
        blk = extract_brace_block(code_only, idx, start_col=m.end())
        if blk is not None:
            hits.append((idx + 1, blk[1], blk[2]))
    return hits


def find_cs_silent_catches(code_only: Sequence[str]) -> List[Tuple[int, int]]:
    return [
        (start, end)
        for start, end, body in find_cs_broad_catches(code_only)
        if not body or (len(body) == 1 and CS_NOOP_DISCARD_RE.match(body[0]))
    ]


def find_cs_debug_leftovers(code_only: Sequence[str]) -> List[Tuple[int, str]]:
    return [
        (idx, m.group(0).strip())
        for idx, line in enumerate(code_only, start=1)
        for m in [CS_DEBUGGER_RE.search(line)]
        if m
    ]
