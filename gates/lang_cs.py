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
CS_SKIP_ATTR_NAME_RE = re.compile(
    r"^(?:(?:global::)?(?:Xunit(?:\.v3)?|NUnit\.Framework|Microsoft\.VisualStudio\.TestTools\.UnitTesting)\.)?"
    r"(?:Fact|Theory|StaFact|StaTheory|SkippableFact|SkippableTheory|Test|TestCase|TestCaseSource|TestMethod|DataTestMethod)"
    r"(?:Attribute)?\s*\("
)
CS_SKIP_ARG_RE = re.compile(
    r"\b(?:Skip|SkipWhen|SkipUnless|Ignore|IgnoreReason)\s*=\s*(?!null\b)\S|\bExplicit\s*=\s*true\b"
)
CS_IGNORE_ATTR_NAME_RE = re.compile(
    r"^(?:(?:global::)?(?:NUnit\.Framework|Microsoft\.VisualStudio\.TestTools\.UnitTesting)\.)?"
    r"(?:Ignore|Explicit)(?:Attribute)?(?:\s*\(|$)"
)
CS_RUNTIME_SKIP_RE = re.compile(
    r"\b(?:Assert\s*\.\s*(?:Skip|SkipWhen|SkipUnless|Ignore)|Skip\s*\.\s*(?:If|IfNot))\s*\("
)
CS_PRAGMA_DISABLE_RE = re.compile(r"^\s*#\s*pragma\s+warning\s+disable\b(.*)$")
CS_NULLABLE_DISABLE_RE = re.compile(r"^\s*#\s*nullable\s+disable\b")
CS_SUPPRESS_ATTR_NAME_RE = re.compile(
    r"^(?:(?:assembly|module|return|type|method|property|field)\s*:\s*)?"
    r"(?:(?:global::)?System\.Diagnostics\.CodeAnalysis\.)?SuppressMessage(?:Attribute)?\s*\("
)
CS_JUSTIFICATION_RE = re.compile(
    r'\bJustification\s*=\s*(?:"""([\s\S]*?)"""|@?"([^"]*)"|nameof\s*\(\s*([^)]+)\s*\)|([A-Za-z_][\w.]*))'
)
CS_WARNING_ID_RE = re.compile(r"^(?:[A-Za-z]{1,10}\d{3,6}|\d{4})$")
CS_BROAD_CATCH_RE = re.compile(
    r"\bcatch\b(?:\s*\(\s*(?:(?:global::)?System\.)?Exception(?:\s+[A-Za-z_]\w*)?\s*\))?"
)
CS_WHEN_TRUE_RE = re.compile(r"^when\s*\(\s*true\s*\)\s*(?:\{|$)")
CS_NOOP_DISCARD_RE = re.compile(r"^(?:;\s*|_\s*=\s*[A-Za-z_]\w*\s*;\s*)$")
CS_DEBUGGER_RE = re.compile(r"\b(?:(?:global::)?System\.Diagnostics\.)?Debugger\s*\.\s*(?:Break|Launch)\s*\(")
CSPROJ_NOWARN_RE = re.compile(r"<NoWarn\b[^>]*>([\s\S]*?)</NoWarn>", re.IGNORECASE)
CSPROJ_TREAT_WARN_FALSE_RE = re.compile(
    r"<TreatWarningsAsErrors\b[^>]*>\s*false\s*</TreatWarningsAsErrors>", re.IGNORECASE
)
EDITORCONFIG_NONE_RE = re.compile(
    r"^\s*dotnet_(?:analyzer_)?diagnostic(?:\.[A-Za-z0-9_.-]+)?\.severity\s*=\s*none\b",
    re.IGNORECASE,
)
_ATTR_OPEN_PREV_CHARS = frozenset({"", "]", "{", "}", ";", "(", ","})


def is_cs_path(path: str) -> bool:
    return path.lower().endswith(".cs")


def is_dotnet_build_config(path: str) -> bool:
    low = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return low.endswith((".csproj", ".props", ".targets")) or low in DOTNET_BUILD_FILENAMES


def is_dotnet_build_output_path(parts: Sequence[str], rel_path: str) -> bool:
    """Return True for .NET build output dirs (`obj/` anywhere, or `bin/` for `.cs` / `bin/Debug|Release`)."""
    dirs = [p.lower() for p in parts[:-1]]
    if "obj" in dirs:
        return True
    if "bin" in dirs:
        if is_cs_path(rel_path):
            return True
        for idx, d in enumerate(dirs[:-1]):
            if d == "bin" and dirs[idx + 1] in ("debug", "release"):
                return True
    return False


def _count_char(line: str, pos: int, ch: str) -> int:
    end = pos
    while end < len(line) and line[end] == ch:
        end += 1
    return end - pos


def _step_interp_expr(line: str, i: int, state: Dict[str, Any], chars: List[str], preserve_strings: bool) -> int:
    """Advance inside a `{...}` interpolation hole (handling verbatim/regular quotes and braces)."""
    n = len(line)
    inner_q = state["inner_q"]
    if inner_q:
        if state["inner_verbatim"]:
            if line[i : i + 2] == '""':
                if preserve_strings:
                    chars.append('""')
                return i + 2
            if line[i] == '"':
                state["inner_q"] = ""
                state["inner_verbatim"] = False
        else:
            if line[i] == "\\" and i + 1 < n:
                if preserve_strings:
                    chars.append(line[i : i + 2])
                return i + 2
            if line[i] == inner_q:
                state["inner_q"] = ""
        if preserve_strings:
            chars.append(line[i])
        return i + 1
    if line[i : i + 2] == '@"':
        state["inner_q"] = '"'
        state["inner_verbatim"] = True
        if preserve_strings:
            chars.append('@"')
        return i + 2
    if line[i] in ('"', "'"):
        state["inner_q"] = line[i]
        state["inner_verbatim"] = False
    elif line[i] == "{":
        state["interp_braces"] += 1
    elif line[i] == "}":
        state["interp_braces"] -= 1
    if preserve_strings:
        chars.append(line[i])
    return i + 1


def _consume_cs_multiline(
    line: str, i: int, lineno: int, state: Dict[str, Any],
    chars: List[str], block_buf: List[str], comments: List[Tuple[int, str]],
    preserve_strings: bool,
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
        qcount = _count_char(line, i, '"')
        if qcount >= state["raw_quotes"]:
            chars.append('"' * qcount)
            state["raw_quotes"] = 0
            return i + qcount
        step = max(1, qcount)
        if preserve_strings:
            chars.append(line[i : i + step])
        return i + step
    if state["in_interp_str"]:
        return _step_interp_string(line, i, state, chars, preserve_strings, is_verbatim=False)
    return _step_interp_string(line, i, state, chars, preserve_strings, is_verbatim=True)


def _step_interp_string(
    line: str, i: int, state: Dict[str, Any], chars: List[str],
    preserve_strings: bool, *, is_verbatim: bool,
) -> int:
    is_interp = state["verbatim_interp"] if is_verbatim else True
    if is_interp and state["interp_braces"] > 0:
        return _step_interp_expr(line, i, state, chars, preserve_strings)
    if is_interp and line[i : i + 2] in ("{{", "}}"):
        if preserve_strings:
            chars.append(line[i : i + 2])
        return i + 2
    if is_interp and line[i] == "{":
        state["interp_braces"] = 1
        if preserve_strings:
            chars.append("{")
        return i + 1
    if is_verbatim and line[i : i + 2] == '""':
        if preserve_strings:
            chars.append('""')
        return i + 2
    if not is_verbatim and line[i] == "\\" and i + 1 < len(line):
        if preserve_strings:
            chars.append(line[i : i + 2])
        return i + 2
    if line[i] == '"':
        if is_verbatim:
            state["in_verbatim"] = False
            state["verbatim_interp"] = False
        else:
            state["in_interp_str"] = False
        chars.append('"')
        return i + 1
    if preserve_strings:
        chars.append(line[i])
    return i + 1


def _open_cs_token(
    line: str, i: int, lineno: int, state: Dict[str, Any],
    chars: List[str], block_buf: List[str], comments: List[Tuple[int, str]],
    preserve_strings: bool,
) -> Tuple[int, str]:
    """Handle comment/string openers at `i`; return `(next_index, simple_quote_char)`."""
    if line[i : i + 2] == "//":
        comments.append((lineno, line[i + 2 :]))
        return len(line), ""
    if line[i : i + 2] == "/*":
        state["in_block"] = True
        block_buf.clear()
        chars.append(" ")
        return i + 2, ""
    if line[i : i + 2] == '@"' or line[i : i + 3] in ('$@"', '@$"'):
        is_vi = line[i : i + 3] in ('$@"', '@$"')
        state["in_verbatim"] = True
        state["verbatim_interp"] = is_vi
        tok = line[i : i + (3 if is_vi else 2)]
        chars.append(tok if preserve_strings else '"')
        return i + len(tok), ""
    if line[i] == "$":
        dcount = _count_char(line, i, "$")
        qcount = _count_char(line, i + dcount, '"')
        if qcount >= 3:
            state["raw_quotes"] = qcount
            chars.append(line[i : i + dcount + qcount] if preserve_strings else '"' * qcount)
            return i + dcount + qcount, ""
        if dcount == 1 and qcount >= 1:
            state["in_interp_str"] = True
            chars.append('$"' if preserve_strings else '"')
            return i + 2, ""
        return -1, ""
    if line[i] == '"':
        qcount = _count_char(line, i, '"')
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


def _step_simple_quote(
    line: str, i: int, quote_char: str, chars: List[str], preserve_strings: bool
) -> Tuple[int, str]:
    if line[i] == "\\" and i + 1 < len(line):
        if preserve_strings:
            chars.append(line[i : i + 2])
        return i + 2, quote_char
    if line[i] == quote_char:
        chars.append(quote_char)
        return i + 1, ""
    if preserve_strings:
        chars.append(line[i])
    return i + 1, quote_char


def _scan_cs_single_line(
    line: str, lineno: int, state: Dict[str, Any], comments: List[Tuple[int, str]],
    *, preserve_strings: bool,
) -> str:
    chars: List[str] = []
    block_buf: List[str] = []
    quote_char = ""
    i = 0
    n = len(line)
    while i < n:
        if state["in_block"] or state["raw_quotes"] > 0 or state["in_verbatim"] or state["in_interp_str"]:
            i = _consume_cs_multiline(line, i, lineno, state, chars, block_buf, comments, preserve_strings)
            continue
        if quote_char:
            i, quote_char = _step_simple_quote(line, i, quote_char, chars, preserve_strings)
            continue
        nxt, q = _open_cs_token(line, i, lineno, state, chars, block_buf, comments, preserve_strings)
        if nxt != -1:
            i, quote_char = nxt, q
            continue
        chars.append(line[i])
        i += 1
    if state["in_block"] and block_buf:
        comments.append((lineno, "".join(block_buf)))
    # Non-verbatim `$"..."` only crosses lines while inside an open `{...}` hole (C# 11).
    if state["in_interp_str"] and state["interp_braces"] == 0:
        state["in_interp_str"] = False
        state["inner_q"] = ""
        state["inner_verbatim"] = False
    return "".join(chars)


def scan_cs_lines(
    lines: Sequence[str], *, preserve_strings: bool = False
) -> Tuple[List[str], List[Tuple[int, str]]]:
    """Stateful C# scanner returning (code_only_lines, [(1-based lineno, comment_body)])."""
    state: Dict[str, Any] = {
        "in_block": False, "in_verbatim": False, "verbatim_interp": False,
        "in_interp_str": False, "raw_quotes": 0, "interp_braces": 0,
        "inner_q": "", "inner_verbatim": False,
    }
    comments: List[Tuple[int, str]] = []
    scanned = [
        _scan_cs_single_line(line, idx + 1, state, comments, preserve_strings=preserve_strings)
        for idx, line in enumerate(lines)
    ]
    return scanned, comments


def strip_cs_comments(lines: Sequence[str]) -> List[str]:
    """Return C# lines with comments stripped while preserving string literal contents."""
    cleaned, _ = scan_cs_lines(lines, preserve_strings=True)
    return cleaned


def _split_top_level_commas(text: str) -> List[Tuple[int, int]]:
    """Return [(start, end)] spans of comma-separated items outside `(...)` and `[...]`."""
    spans: List[Tuple[int, int]] = []
    depth = 0
    seg_start = 0
    for idx, ch in enumerate(text):
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            spans.append((seg_start, idx))
            seg_start = idx + 1
    spans.append((seg_start, len(text)))
    return spans


def _find_attr_list_end(code_joined: str, open_pos: int) -> Optional[int]:
    depth = 0
    for idx in range(open_pos, len(code_joined)):
        ch = code_joined[idx]
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
            if depth == 0 and ch == "]":
                return idx
            if depth < 0:
                return None
    return None


def iter_cs_attributes(
    code_only: Sequence[str], comment_stripped: Sequence[str]
) -> List[Tuple[int, int, str, str]]:
    """Return [(start_ln, end_ln, attr_code, attr_raw)] for C# `[...]` attribute entries."""
    code_joined = "\n".join(code_only)
    raw_joined = "\n".join(comment_stripped)
    if len(code_only) != len(comment_stripped):
        return []
    line_starts_raw: List[int] = [0]
    for ln in comment_stripped:
        line_starts_raw.append(line_starts_raw[-1] + len(ln) + 1)

    attrs: List[Tuple[int, int, str, str]] = []
    i = 0
    n = len(code_joined)
    prev_non_ws = ""
    while i < n:
        ch = code_joined[i]
        if ch == "[" and prev_non_ws in _ATTR_OPEN_PREV_CHARS:
            end_pos = _find_attr_list_end(code_joined, i)
            if end_pos is None:
                break
            inner_code = code_joined[i + 1 : end_pos]
            list_start_ln = code_joined.count("\n", 0, i) + 1
            list_end_ln = code_joined.count("\n", 0, end_pos) + 1
            raw_list_slice = raw_joined[line_starts_raw[list_start_ln - 1] : line_starts_raw[list_end_ln] - 1]
            for seg_s, seg_e in _split_top_level_commas(inner_code):
                piece = inner_code[seg_s:seg_e].strip()
                if not piece:
                    continue
                abs_s = i + 1 + seg_s + (len(inner_code[seg_s:seg_e]) - len(inner_code[seg_s:seg_e].lstrip()))
                abs_e = i + 1 + seg_e - (len(inner_code[seg_s:seg_e]) - len(inner_code[seg_s:seg_e].rstrip()))
                s_ln = code_joined.count("\n", 0, abs_s) + 1
                e_ln = code_joined.count("\n", 0, max(abs_s, abs_e - 1)) + 1
                raw_piece = raw_joined[line_starts_raw[s_ln - 1] : line_starts_raw[e_ln] - 1]
                attrs.append((s_ln, e_ln, piece, raw_piece if s_ln == e_ln else raw_list_slice))
            prev_non_ws = "]"
            i = end_pos + 1
            continue
        if not ch.isspace():
            prev_non_ws = ch
        i += 1
    return attrs


def extract_brace_span(
    code_only: Sequence[str], start_idx: int, start_col: int = 0
) -> Optional[Tuple[int, int, int, int, List[str]]]:
    """Find `{ ... }` at/after `(start_idx, start_col)`; return `(open_idx, open_col, close_idx, close_col, body_lines)`."""
    n = len(code_only)
    open_idx = start_idx
    brace_pos = code_only[open_idx].find("{", start_col)
    if brace_pos != -1 and code_only[open_idx][start_col:brace_pos].strip():
        return None
    while brace_pos == -1:
        open_idx += 1
        if open_idx >= n:
            return None
        brace_pos = code_only[open_idx].find("{")
        if brace_pos != -1:
            if code_only[open_idx][:brace_pos].strip():
                return None
            break
        if code_only[open_idx].strip():
            return None

    depth = 1
    body: List[str] = []
    for j in range(open_idx, n):
        line = code_only[j]
        c_start = brace_pos + 1 if j == open_idx else 0
        for col in range(c_start, len(line)):
            if line[col] == "{":
                depth += 1
            elif line[col] == "}":
                depth -= 1
                if depth == 0:
                    piece = line[c_start:col].strip()
                    if piece:
                        body.append(piece)
                    return open_idx, brace_pos, j, col, body
        piece = line[c_start:].strip()
        if piece:
            body.append(piece)
    return None


def extract_brace_block(
    code_only: Sequence[str], start_idx: int, start_col: int = 0
) -> Optional[Tuple[int, int, List[str]]]:
    """Find `{ ... }` at/after `(start_idx, start_col)`; return `(open_idx, end_excl, body_lines)`."""
    span = extract_brace_span(code_only, start_idx, start_col=start_col)
    if span is None:
        return None
    return span[0], span[2] + 1, span[4]


def find_cs_test_skips(source: str) -> List[Tuple[int, int, str]]:
    """Return [(start_ln, end_ln, label)] for C# xUnit/NUnit/MSTest skip markers."""
    lines = source.splitlines()
    code_only, _ = scan_cs_lines(lines)
    comment_stripped = strip_cs_comments(lines)
    hits: List[Tuple[int, int, str]] = []
    for s_ln, e_ln, attr_code, _ in iter_cs_attributes(code_only, comment_stripped):
        sm = CS_SKIP_ATTR_NAME_RE.match(attr_code)
        if sm and CS_SKIP_ARG_RE.search(attr_code[sm.end() :]):
            hits.append((s_ln, e_ln, "[" + sm.group(0).strip() + "Skip/Ignore/Explicit)]"))
        elif CS_IGNORE_ATTR_NAME_RE.match(attr_code):
            name = attr_code.split("(", 1)[0].strip()
            hits.append((s_ln, e_ln, f"[{name}]"))
    for idx, line in enumerate(code_only, start=1):
        rm = CS_RUNTIME_SKIP_RE.search(line)
        if rm:
            hits.append((idx, idx, rm.group(0).strip()))
    return hits


def _has_cs_rationale(comments_by_line: Dict[int, List[str]], code_only: Sequence[str], lineno: int) -> bool:
    same = " ".join(c.strip() for c in comments_by_line.get(lineno, ()) if not c.startswith("/"))
    if re.search(r"[A-Za-z]{2,}", same):
        return True
    prev = lineno - 1
    if prev < 1 or code_only[prev - 1].strip():
        return False
    prev_txt = " ".join(c.strip() for c in comments_by_line.get(prev, ()) if not c.startswith("/"))
    return bool(re.search(r"[A-Za-z]{2,}", prev_txt))


def _find_cs_directive_suppressions(
    code_only: Sequence[str], comments_by_line: Dict[int, List[str]]
) -> List[Tuple[int, int, str]]:
    hits: List[Tuple[int, int, str]] = []
    for lineno, line in enumerate(code_only, start=1):
        pm = CS_PRAGMA_DISABLE_RE.match(line)
        if pm:
            tokens = [t.strip() for t in re.split(r"[,\s]+", pm.group(1).strip()) if t.strip()]
            if not (tokens and all(CS_WARNING_ID_RE.match(t) for t in tokens)):
                hits.append((lineno, lineno, "blanket '#pragma warning disable' without warning code(s) and reason"))
            elif not _has_cs_rationale(comments_by_line, code_only, lineno):
                hits.append((lineno, lineno, "unjustified '#pragma warning disable' without a reason comment"))
        elif CS_NULLABLE_DISABLE_RE.match(line) and not _has_cs_rationale(comments_by_line, code_only, lineno):
            hits.append((lineno, lineno, "unjustified '#nullable disable' without a reason comment"))
    return hits


def find_cs_suppressions(source: str) -> List[Tuple[int, int, str]]:
    """Return [(start_ln, end_ln, issue)] for unjustified C# warning/nullable suppressions."""
    raw_lines = source.splitlines()
    code_only, comments = scan_cs_lines(raw_lines)
    comment_stripped = strip_cs_comments(raw_lines)
    comments_by_line: Dict[int, List[str]] = {}
    for ln, body in comments:
        comments_by_line.setdefault(ln, []).append(body)
    hits = _find_cs_directive_suppressions(code_only, comments_by_line)
    for s_ln, e_ln, attr_code, attr_raw in iter_cs_attributes(code_only, comment_stripped):
        if not CS_SUPPRESS_ATTR_NAME_RE.match(attr_code):
            continue
        jm = CS_JUSTIFICATION_RE.search(attr_raw)
        reason = next((g for g in jm.groups() if g is not None), "").strip() if jm else ""
        if not re.search(r"[A-Za-z0-9]{2,}", reason):
            hits.append((s_ln, e_ln, "unjustified '[SuppressMessage]' without a non-empty Justification"))
    return hits


def _scan_xml_lines(lines: Sequence[str]) -> Tuple[List[str], Dict[int, str]]:
    """Strip single- and multi-line `<!-- ... -->` XML comments; return (code_lines, comment_text_by_1based_line)."""
    code_lines: List[str] = []
    comments_by_line: Dict[int, str] = {}
    in_comment = False
    for idx, line in enumerate(lines, start=1):
        out: List[str] = []
        cbuf: List[str] = []
        i = 0
        n = len(line)
        while i < n:
            if in_comment:
                end = line.find("-->", i)
                if end == -1:
                    cbuf.append(line[i:])
                    break
                cbuf.append(line[i:end])
                in_comment = False
                i = end + 3
            else:
                start = line.find("<!--", i)
                if start == -1:
                    out.append(line[i:])
                    break
                out.append(line[i:start])
                in_comment = True
                i = start + 4
        code_lines.append("".join(out))
        if cbuf:
            comments_by_line[idx] = " ".join(cbuf)
    return code_lines, comments_by_line


def _has_xml_rationale(xml_code: Sequence[str], comments_by_line: Dict[int, str], start_ln: int) -> bool:
    if re.search(r"[A-Za-z]{2,}", comments_by_line.get(start_ln, "")):
        return True
    ln = start_ln - 1
    while ln >= 1:
        if xml_code[ln - 1].strip():
            return False
        ctext = comments_by_line.get(ln)
        if ctext is None:
            return False
        if re.search(r"[A-Za-z]{2,}", ctext):
            return True
        ln -= 1
    return False


def _editorconfig_comment_text(line: str) -> str:
    for idx, ch in enumerate(line):
        if ch in ("#", ";") and (idx == 0 or line[idx - 1].isspace()):
            return line[idx + 1 :]
    return ""


def _find_editorconfig_suppressions(lines: Sequence[str]) -> List[Tuple[int, int, str]]:
    hits: List[Tuple[int, int, str]] = []
    for idx, line in enumerate(lines):
        if not EDITORCONFIG_NONE_RE.match(line):
            continue
        same_c = _editorconfig_comment_text(line)
        prev_stripped = lines[idx - 1].lstrip() if idx > 0 else ""
        prev_c = prev_stripped[1:] if prev_stripped.startswith(("#", ";")) else ""
        if not re.search(r"[A-Za-z]{2,}", same_c + " " + prev_c):
            hits.append((idx + 1, idx + 1, "unjustified '.editorconfig' diagnostic severity=none without a reason comment"))
    return hits


def find_dotnet_build_suppressions(rel_path: str, source: str) -> List[Tuple[int, int, str]]:
    """Detect unjustified <NoWarn>, <TreatWarningsAsErrors>false, and .editorconfig severity=none."""
    lines = source.splitlines()
    low = rel_path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if low == ".editorconfig":
        return _find_editorconfig_suppressions(lines)
    xml_code, comments_by_line = _scan_xml_lines(lines)
    joined = "\n".join(xml_code)
    hits: List[Tuple[int, int, str]] = []
    for regex, msg, need_text in (
        (CSPROJ_NOWARN_RE, "unjustified '<NoWarn>' suppression without an XML rationale comment", True),
        (
            CSPROJ_TREAT_WARN_FALSE_RE,
            "'<TreatWarningsAsErrors>false</TreatWarningsAsErrors>' weakens build enforcement without a rationale comment",
            False,
        ),
    ):
        for m in regex.finditer(joined):
            if need_text and not m.group(1).strip():
                continue
            start_ln = joined.count("\n", 0, m.start()) + 1
            end_ln = joined.count("\n", 0, max(m.start(), m.end() - 1)) + 1
            if not _has_xml_rationale(xml_code, comments_by_line, start_ln):
                hits.append((start_ln, end_ln, msg))
    return hits


def _advance_catch_header(
    code_only: Sequence[str], idx: int, col: int
) -> Optional[Tuple[int, int]]:
    """Validate optional `when` filter after broad `catch` and return `(line_idx, col)` before `{`."""
    cur_idx = idx
    tail = code_only[cur_idx][col:].lstrip()
    cur_col = len(code_only[cur_idx]) - len(tail)
    while not tail:
        cur_idx += 1
        if cur_idx >= len(code_only):
            return None
        tail = code_only[cur_idx].lstrip()
        cur_col = len(code_only[cur_idx]) - len(tail)
    if tail.startswith("("):
        return None
    if tail.startswith("when"):
        wm = CS_WHEN_TRUE_RE.match(tail)
        if not wm:
            return None
        end_offset = wm.end() - (1 if wm.group(0).endswith("{") else 0)
        return cur_idx, cur_col + end_offset
    return cur_idx, cur_col


def find_cs_broad_catches(code_only: Sequence[str]) -> List[Tuple[int, int, int, int, int, List[str]]]:
    """Return [(catch_ln, open_ln, open_col, close_ln, close_col, body_lines)] (1-based lines)."""
    hits: List[Tuple[int, int, int, int, int, List[str]]] = []
    for idx, line in enumerate(code_only):
        for m in CS_BROAD_CATCH_RE.finditer(line):
            loc = _advance_catch_header(code_only, idx, m.end())
            if loc is None:
                continue
            span = extract_brace_span(code_only, loc[0], start_col=loc[1])
            if span is not None:
                hits.append((idx + 1, span[0] + 1, span[1], span[2] + 1, span[3], span[4]))
    return hits


def find_cs_silent_catches(code_only: Sequence[str]) -> List[Tuple[int, int]]:
    return [
        (catch_ln, close_ln)
        for catch_ln, _, _, close_ln, _, body in find_cs_broad_catches(code_only)
        if not body or (len(body) == 1 and CS_NOOP_DISCARD_RE.match(body[0]))
    ]


def find_cs_debug_leftovers(code_only: Sequence[str]) -> List[Tuple[int, str]]:
    return [
        (idx, m.group(0).strip())
        for idx, line in enumerate(code_only, start=1)
        for m in [CS_DEBUGGER_RE.search(line)]
        if m
    ]
