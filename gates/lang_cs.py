#!/usr/bin/env python3
"""C# Layer-1 diff helpers and .NET build-config waiver checks.

Zero third-party dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

from pathlib import Path
import re
import sys
from typing import Dict, List, Optional, Sequence, Tuple

_PKG_PARENT = str(Path(__file__).resolve().parents[1])
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from gates.lang_cs_lex import (  # noqa: E402
    extract_brace_block,
    extract_brace_span,
    iter_cs_attributes,
    scan_cs_lines,
    strip_cs_comments,
)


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

__all__ = [
    "CS_EXTENSIONS",
    "DOTNET_TEST_DIR_RE",
    "extract_brace_block",
    "extract_brace_span",
    "find_cs_broad_catches",
    "find_cs_debug_leftovers",
    "find_cs_silent_catches",
    "find_cs_suppressions",
    "find_cs_test_skips",
    "find_dotnet_build_suppressions",
    "is_cs_path",
    "is_dotnet_build_config",
    "is_dotnet_build_output_path",
    "iter_cs_attributes",
    "scan_cs_lines",
    "strip_cs_comments",
]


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


def find_cs_test_skips(source: str) -> List[Tuple[int, int, str]]:
    """Return [(start_ln, end_ln, label)] for C# xUnit/NUnit/MSTest skip markers."""
    lines = source.splitlines()
    code_only, _ = scan_cs_lines(lines)
    comment_stripped = strip_cs_comments(lines)
    hits: List[Tuple[int, int, str]] = []
    for s_ln, e_ln, attr_code, _, _, _, _ in iter_cs_attributes(code_only, comment_stripped):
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
    for s_ln, e_ln, attr_code, attr_raw, _, _, _ in iter_cs_attributes(code_only, comment_stripped):
        if not CS_SUPPRESS_ATTR_NAME_RE.match(attr_code):
            continue
        jm = CS_JUSTIFICATION_RE.search(attr_raw)
        reason = next((g for g in jm.groups() if g is not None), "").strip() if jm else ""
        if (jm and jm.group(4) in ("null", "default")) or not re.search(r"[A-Za-z0-9]{2,}", reason):
            hits.append((s_ln, e_ln, "unjustified '[SuppressMessage]' without a non-empty Justification"))
    return hits


def _scan_xml_lines(lines: Sequence[str]) -> Tuple[List[str], Dict[int, str]]:
    """Strip single- and multi-line `<!-- ... -->` XML comments; return (code_lines, comment_by_line)."""
    code_lines: List[str] = []
    comments_by_line: Dict[int, str] = {}
    in_comment = False
    for idx, line in enumerate(lines, start=1):
        out: List[str] = []
        cbuf: List[str] = []
        i = 0
        while i < len(line):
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
    joined = "\n".join(code_only)
    for m in CS_BROAD_CATCH_RE.finditer(joined):
        start = joined.count("\n", 0, m.start())
        end = start + m.group().count("\n")
        col = m.end() - joined.rfind("\n", 0, m.end()) - 1
        loc = _advance_catch_header(code_only, end, col)
        if loc is None:
            continue
        span = extract_brace_span(code_only, loc[0], start_col=loc[1])
        if span is not None:
            hits.append((start + 1, span[0] + 1, span[1], span[2] + 1, span[3], span[4]))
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
