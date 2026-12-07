#!/usr/bin/env python3
"""C# Layer-2 structural and Layer-3 architecture helpers.

Zero third-party dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

_PKG_PARENT = str(Path(__file__).resolve().parents[1])
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from gates import lang_cs as _cs  # noqa: E402


CS_TEST_ATTR_NAME_RE = re.compile(
    r"^(?:(?:global::)?(?:Xunit(?:\.v3)?|NUnit\.Framework|Microsoft\.VisualStudio\.TestTools\.UnitTesting)\.)?"
    r"(?:Fact|Theory|Test|TestCase|TestCaseSource|TestMethod|DataTestMethod|StaFact|StaTheory|SkippableFact|SkippableTheory)"
    r"(?:Attribute)?(?:\s*\(|$)"
)
CS_ATTR_ASSERT_RE = re.compile(r"\b(?:ExpectedResult\s*=|ExpectedException(?:Attribute)?\b)")
CS_REAL_ASSERT_RE = re.compile(
    r"\b(?:(?:Collection|String|Classic|File|Directory)?Assert\s*\.\s*\w+|Assert[A-Z]\w*\s*\(|Should\w*\s*\("
    r"|Expect\w*\s*\(|Throws\w*\s*\(|Check[A-Z]\w*\s*\(|Ensure[A-Z]\w*\s*\(|Require[A-Z]\w*\s*\("
    r"|Is\s*\.\s*\w+|(?!MustHaveHappened\b)Must\w*\s*\(|Fail\s*\()"
)
CS_MOCK_SETUP_RE = re.compile(
    r"\b(?:new\s+Mock\s*<|Mock\s*\.\s*Of\s*<|Substitute\s*\.\s*For\s*<|A\s*\.\s*Fake\s*<)"
)
CS_MOCK_VERIFY_RE = re.compile(
    r"\.\s*(?:Verify(?:Get|Set|All|NoOtherCalls)?\s*\(|Received\s*(?:\([^)]*\))?\s*\.|DidNotReceive\s*\(|MustHaveHappened\w*\s*\()"
)
CS_TAUTOLOGY_RE = re.compile(
    r"\bAssert\s*\.\s*(?:True\s*\(\s*true\s*\)|False\s*\(\s*false\s*\))"
    r"|\bAssert\s*\.\s*(?:Equal|Same|StrictEqual)\s*\(\s*(true|false|\d+|__STR_[0-9a-f]{8}__|[A-Za-z_]\w*)\s*,\s*\1\s*\)"
)
CS_STRING_LIT_RE = re.compile(r'"""[\s\S]*?"""|@"(?:""|[^"])*"|"(?:\\.|[^"\\])*"')
CS_ENV_FALLBACK_RE = re.compile(
    r'\b(?:(?:global::)?System\.)?Environment\s*\.\s*GetEnvironmentVariable\s*\(\s*"([^"]+)"\s*\)\s*\?\?\s*"([^"]+)"'
)
CS_ENV_READ_RE = re.compile(
    r'\b(?:(?:global::)?System\.)?Environment\s*\.\s*GetEnvironmentVariable\s*\(\s*"([^"]+)"\s*\)'
)
CS_LOG_OR_THROW_RE = re.compile(
    r"\b(?:throw\b|Console\s*\.\s*Error|Debug\s*\.\s*Write|Trace\s*\.\s*Write|\w*[Ll]og(?:ger)?\s*\.\s*\w+)"
)
CS_NON_STRING_LITERAL_RETURN_RE = re.compile(
    r"\breturn\s+(?:null|false|true|default(?:\([^)]*\))?|-?\d+(?:\.\d+)?[mMfFdDuUlL]*|\[\]|string\.Empty"
    r"|(?:Array|Enumerable)\.Empty<[^>]+>\s*\(\s*\))\s*;"
)
CS_CODE_STRING_RETURN_RE = re.compile(r'\breturn\s+""\s*;')
CS_RAW_EMPTY_STRING_RETURN_RE = re.compile(r'\breturn\s+(?:@|\$|@\$|\$@)?""\s*;')
CS_TYPE_DECL_RE = re.compile(r"\b(?:class|struct|record|interface|enum|namespace|delegate)\b")
CS_METHOD_START_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|sealed|async|new|unsafe|extern|partial|readonly)\s+)+"
    r"(?:[A-Za-z_][\w.<>,?\[\]\s]*?\s+)?([A-Za-z_]\w*)\s*(?:<[^>]+>)?\s*\("
)
CS_NON_METHOD_KEYWORDS = frozenset({
    "if", "else", "for", "foreach", "while", "switch", "catch", "using", "lock", "fixed",
    "return", "new", "where", "class", "struct", "record", "interface", "enum", "namespace", "delegate",
})
CS_BRANCH_RE = re.compile(r"\b(?:if|for|foreach|while|case|catch)\b|&&|\|\||\?\?")
CS_BODY_OPENER_RE = re.compile(r"=>|\{|;")
CS_COMMENT_STRONG_RE = re.compile(
    r"^(?:using\s+[A-Za-z_][\w.]*\s*;|namespace\s+[A-Za-z_][\w.]*|"
    r"(?:public|private|protected|internal)\s+(?:static\s+|async\s+|readonly\s+|sealed\s+|override\s+)*"
    r"(?:class|struct|record|interface|void|Task|var|[A-Z]\w*)\b|"
    r"(?:var|await|return|throw|foreach|while|switch)\b.*(?:;|\{)\s*$|if\s*\([^)]*\)\s*(?:\{|return\b|throw\b)|"
    r"[A-Za-z_][\w.<>]*(?:\s*\([^)]*\))?\s*=\s*[^=].*;\s*$|[A-Za-z_][\w.]*\s*\([^)]*\)\s*;\s*$)"
)
CS_COMMENT_WEAK_RE = re.compile(r"^(?:\{|\}|\};|\);|else\s*\{?|catch\b|finally\s*\{?)$")


def _find_cs_param_close(code_only: Sequence[str], sig_idx: int, sig_offset: int = 0) -> Optional[Tuple[int, int]]:
    pdepth = 0
    opened = False
    for j in range(sig_idx, min(len(code_only), sig_idx + 20)):
        line = code_only[j]
        for col in range(sig_offset if j == sig_idx else 0, len(line)):
            ch = line[col]
            if ch == "(":
                pdepth += 1
                opened = True
            elif ch == ")" and opened:
                pdepth -= 1
                if pdepth == 0:
                    return j, col + 1
    return None


def _find_cs_body_opener(
    code_only: Sequence[str], sig_idx: int, sig_offset: int = 0
) -> Optional[Tuple[str, int, int]]:
    """Return `("block"|"expr", line_idx, col)` for a C# method signature, or `None` if bodiless."""
    close = _find_cs_param_close(code_only, sig_idx, sig_offset)
    if close is None:
        return None
    for j in range(close[0], min(len(code_only), close[0] + 12)):
        col_base = close[1] if j == close[0] else 0
        m = CS_BODY_OPENER_RE.search(code_only[j][col_base:])
        if m:
            tok = m.group(0)
            if tok == ";":
                return None
            return ("expr" if tok == "=>" else "block"), j, col_base + m.start()
    return None


def _extract_cs_expr_body(
    comment_stripped: Sequence[str], code_only: Sequence[str], start_idx: int, arrow_col: int
) -> Optional[Tuple[int, str, str]]:
    depth = 0
    end_idx = -1
    for j in range(start_idx, len(code_only)):
        line = code_only[j]
        for col in range(arrow_col + 2 if j == start_idx else 0, len(line)):
            ch = line[col]
            if ch in "({[":
                depth += 1
            elif ch in ")}]" and depth > 0:
                depth -= 1
            elif ch == ";" and depth == 0:
                end_idx = j
                break
        if end_idx != -1:
            break
    if end_idx == -1:
        return None
    code_part = "\n".join([code_only[start_idx][arrow_col + 2 :]] + list(code_only[start_idx + 1 : end_idx + 1]))
    raw_arrow = comment_stripped[start_idx].find("=>")
    raw_head = comment_stripped[start_idx][raw_arrow + 2 :] if raw_arrow != -1 else ""
    raw_part = "\n".join([raw_head] + list(comment_stripped[start_idx + 1 : end_idx + 1]))
    return end_idx + 1, code_part, raw_part


def _extract_cs_test_body(
    comment_stripped: Sequence[str], code_only: Sequence[str], sig_idx: int, sig_offset: int = 0
) -> Optional[Tuple[int, str, str]]:
    """Return `(end_excl, code_body, comment_stripped_body)` for a block or expression-bodied C# test."""
    opener = _find_cs_body_opener(code_only, sig_idx, sig_offset)
    if opener is None:
        return None
    kind, line_idx, col = opener
    if kind == "expr":
        return _extract_cs_expr_body(comment_stripped, code_only, line_idx, col)
    blk = _cs.extract_brace_block(code_only, line_idx, col)
    if blk is None:
        return None
    return blk[1], "\n".join(blk[2]), "\n".join(comment_stripped[blk[0] : blk[1]])


def _mask_strings_by_hash(text: str) -> str:
    """Replace C# string literals with deterministic value hashes so literal contents cannot false-match."""
    def _repl(match: re.Match[str]) -> str:
        digest = hashlib.sha256(match.group(0).encode("utf-8")).hexdigest()[:8]
        return f"__STR_{digest}__"

    return CS_STRING_LIT_RE.sub(_repl, text)


def _classify_cs_test_body(code_body: str, comment_stripped_body: str, attr_assert: bool) -> Optional[str]:
    real_asserts = len(CS_REAL_ASSERT_RE.findall(code_body))
    mock_verifies = len(CS_MOCK_VERIFY_RE.findall(code_body))
    mocks = len(CS_MOCK_SETUP_RE.findall(code_body))
    tauts = len(CS_TAUTOLOGY_RE.findall(_mask_strings_by_hash(comment_stripped_body)))
    if tauts > 0 and tauts >= real_asserts + mock_verifies:
        return "tautological"
    if real_asserts == 0 and not attr_assert and mocks >= 3:
        return "over_mocked"
    if real_asserts == 0 and mock_verifies == 0 and not attr_assert:
        return "assertion_free"
    return None


def _split_leading_attrs(line: str) -> Tuple[str, str]:
    """Split leading balanced `[...]` attribute lists from trailing code on `line`."""
    i = 0
    n = len(line)
    while i < n:
        while i < n and line[i].isspace():
            i += 1
        if i >= n or line[i] != "[":
            break
        depth = 0
        while i < n:
            if line[i] == "[":
                depth += 1
            elif line[i] == "]":
                depth -= 1
                if depth == 0:
                    i += 1
                    break
            i += 1
        else:
            return "", ""
    return line[:i], line[i:].strip()


def _scan_attrs_upward(code_only: Sequence[str], top_idx: int) -> int:
    up_depth = 0
    while top_idx > 0:
        prev = code_only[top_idx - 1].strip()
        if up_depth > 0:
            up_depth += prev.count("]") - prev.count("[")
            top_idx -= 1
        elif not prev:
            top_idx -= 1
        elif prev.startswith("["):
            if _split_leading_attrs(prev)[1]:
                break
            top_idx -= 1
        elif prev.endswith("]"):
            up_depth = max(0, prev.count("]") - prev.count("["))
            top_idx -= 1
        else:
            break
    return top_idx


def _scan_attrs_downward(code_only: Sequence[str], bot_idx: int) -> Tuple[int, str]:
    n = len(code_only)
    bracket_depth = 0
    while bot_idx < n:
        stripped = code_only[bot_idx].strip()
        if bracket_depth > 0:
            bracket_depth += stripped.count("[") - stripped.count("]")
            if bracket_depth <= 0:
                rbr = code_only[bot_idx].rfind("]")
                extra, tail = _split_leading_attrs(code_only[bot_idx][rbr + 1 :])
                if tail:
                    return bot_idx, code_only[bot_idx][: rbr + 1] + extra
            bot_idx += 1
        elif not stripped:
            bot_idx += 1
        elif stripped.startswith("["):
            attrs, tail = _split_leading_attrs(code_only[bot_idx])
            if tail:
                return bot_idx, attrs
            bracket_depth = max(0, stripped.count("[") - stripped.count("]"))
            bot_idx += 1
        else:
            break
    return bot_idx, ""


def _skip_attr_block_bounds(
    code_only: Sequence[str], list_s: int, list_e: int, list_e_col: int
) -> Tuple[int, int, str]:
    """Return `(top_idx, sig_idx, sig_attrs)` covering all contiguous `[...]` attributes on the method."""
    top_idx = _scan_attrs_upward(code_only, list_s - 1)
    close_idx = list_e - 1
    extra, tail = _split_leading_attrs(code_only[close_idx][list_e_col + 1 :])
    if tail:
        return top_idx, close_idx, code_only[close_idx][: list_e_col + 1] + extra
    sig_idx, sig_attrs = _scan_attrs_downward(code_only, list_e)
    return top_idx, sig_idx, sig_attrs


def find_cs_test_theater(source: str) -> List[Tuple[int, int, str]]:
    """Return [(start_ln, end_ln, kind)] for assertion-free, tautological, or over-mocked C# tests."""
    raw_lines = source.splitlines()
    code_only, _ = _cs.scan_cs_lines(raw_lines)
    comment_stripped = _cs.strip_cs_comments(raw_lines)
    n = len(code_only)
    findings: List[Tuple[int, int, str]] = []
    seen_sigs: Set[int] = set()
    for _, _, attr_code, _, list_s, list_e, list_e_col in _cs.iter_cs_attributes(code_only, comment_stripped):
        if not CS_TEST_ATTR_NAME_RE.match(attr_code):
            continue
        top_idx, sig_idx, sig_attrs = _skip_attr_block_bounds(code_only, list_s, list_e, list_e_col)
        sig_tail = code_only[sig_idx][len(sig_attrs) :] if sig_idx < n else ""
        if sig_idx >= n or sig_idx in seen_sigs or "(" not in sig_tail:
            continue
        seen_sigs.add(sig_idx)
        attr_lines = list(code_only[top_idx:sig_idx]) + ([sig_attrs] if sig_attrs else [])
        extracted = _extract_cs_test_body(comment_stripped, code_only, sig_idx, sig_offset=len(sig_attrs))
        if extracted is None:
            continue
        end_excl, code_body, stripped_body = extracted
        kind = _classify_cs_test_body(code_body, stripped_body, bool(CS_ATTR_ASSERT_RE.search("\n".join(attr_lines))))
        if kind is not None:
            findings.append((sig_idx + 1, end_excl, kind))
    return findings


def _cs_catch_returns_literal(
    body: Sequence[str],
    comment_stripped: Sequence[str],
    open_ln: int,
    close_ln: int,
) -> bool:
    joined_code = " ".join(body)
    if CS_NON_STRING_LITERAL_RETURN_RE.search(joined_code):
        return True
    if not CS_CODE_STRING_RETURN_RE.search(joined_code):
        return False
    # Code-only blanked string literals to `""`; verify the comment-stripped catch span actually returns `""`.
    span_lines = list(comment_stripped[open_ln - 1 : min(close_ln, len(comment_stripped))])
    if span_lines and open_ln == close_ln:
        cpos = span_lines[0].rfind("catch")
        if cpos != -1:
            span_lines[0] = span_lines[0][cpos:]
    return bool(CS_RAW_EMPTY_STRING_RETURN_RE.search(" ".join(span_lines)))


def find_cs_silent_fallbacks(
    source: str, *, is_test: bool, sensitive_env_re: re.Pattern[str]
) -> List[Tuple[int, int, str, Dict[str, Any]]]:
    """Return [(start_ln, end_ln, message_detail, meta)] for C# silent fallbacks."""
    raw_lines = source.splitlines()
    code_only, _ = _cs.scan_cs_lines(raw_lines)
    comment_stripped = _cs.strip_cs_comments(raw_lines)
    hits: List[Tuple[int, int, str, Dict[str, Any]]] = []
    if not is_test:
        for idx, line in enumerate(comment_stripped):
            if "GetEnvironmentVariable" not in code_only[idx]:
                continue
            for em in CS_ENV_FALLBACK_RE.finditer(line):
                if sensitive_env_re.search(em.group(1)) and em.group(2).strip():
                    hits.append((
                        idx + 1, idx + 1,
                        f"supplies a hardcoded fallback string for sensitive env var '{em.group(1)}'.",
                        {"kind": "sensitive_env_default", "env_key": em.group(1)},
                    ))
    for catch_ln, open_ln, _, close_ln, _, body in _cs.find_cs_broad_catches(code_only):
        if not body or len(body) > 2 or CS_LOG_OR_THROW_RE.search(" ".join(body)):
            continue
        if _cs_catch_returns_literal(body, comment_stripped, open_ln, close_ln):
            hits.append((
                catch_ln, close_ln,
                "C# broad catch block silently returns a fallback default without logging or rethrowing.",
                {"kind": "cs_catch_fallback"},
            ))
    return hits


def extract_cs_blocks(rel_path: str, source: str, *, min_lines: int) -> List[Dict[str, Any]]:
    """Extract normalized C# line windows for duplicate-block detection."""
    code_only, _ = _cs.scan_cs_lines(source.splitlines())
    meaningful = [
        (idx, norm)
        for idx, line in enumerate(code_only, start=1)
        for norm in [re.sub(r"\s+", " ", line).strip()]
        if norm and norm not in ("{", "}", "};", ");", "else", "else {", "} else {")
        and not norm.startswith(("using ", "namespace ", "[", "#"))
    ]
    blocks: List[Dict[str, Any]] = []
    for i in range(0, max(0, len(meaningful) - min_lines + 1)):
        win = meaningful[i : i + min_lines]
        joined = "\n".join(txt for _, txt in win)
        if len(re.sub(r"\s+", "", joined)) >= 120:
            blocks.append({
                "file": rel_path, "function": "<block>", "start_line": win[0][0], "end_line": win[-1][0],
                "stmts": min_lines, "is_whole_fn": False,
                "hash": hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16],
            })
    return blocks


def find_cs_methods(code_only: Sequence[str]) -> List[Tuple[str, int, int, int, int]]:
    """Return [(name, start_ln, end_ln, non_blank_lines, branches)] for C# method bodies."""
    n = len(code_only)
    methods: List[Tuple[str, int, int, int, int]] = []
    i = 0
    while i < n:
        line = code_only[i]
        if "(" not in line:
            i += 1
            continue
        m = CS_METHOD_START_RE.match(line)
        if not m or m.group(1) in CS_NON_METHOD_KEYWORDS or CS_TYPE_DECL_RE.search(line[: m.start(1)]):
            i += 1
            continue
        opener = _find_cs_body_opener(code_only, i)
        blk = _cs.extract_brace_block(code_only, opener[1], opener[2]) if opener and opener[0] == "block" else None
        if blk is None:
            i += 1
            continue
        slice_lines = code_only[i : blk[1]]
        non_blank = sum(1 for ln in slice_lines if ln.strip())
        branches = sum(len(CS_BRANCH_RE.findall(ln)) for ln in slice_lines)
        methods.append((m.group(1), i + 1, blk[1], non_blank, branches))
        i = max(blk[1], i + 1)
    return methods


def extract_cs_pure_comment_groups(source: str) -> List[List[Tuple[int, str]]]:
    """Return contiguous pure non-XML-doc comment line groups (`//` or block comments) in C#."""
    code_only, comments = _cs.scan_cs_lines(source.splitlines())
    by_line: Dict[int, str] = {}
    for ln, body in comments:
        if not body.startswith("/") and not code_only[ln - 1].strip():
            by_line.setdefault(ln, body)
    groups: List[List[Tuple[int, str]]] = []
    for ln in sorted(by_line):
        if groups and ln == groups[-1][-1][0] + 1:
            groups[-1].append((ln, by_line[ln]))
        else:
            groups.append([(ln, by_line[ln])])
    return groups


def classify_cs_comment_line(raw_body: str) -> str:
    stripped = raw_body.strip()
    if not stripped:
        return "neutral"
    if CS_COMMENT_STRONG_RE.match(stripped):
        return "strong"
    return "weak" if CS_COMMENT_WEAK_RE.match(stripped) else "prose"


def extract_cs_env_reads(source: str) -> Dict[str, List[int]]:
    """Return {env_key: [lineno, ...]} for Environment.GetEnvironmentVariable reads in C#."""
    raw_lines = source.splitlines()
    code_only, _ = _cs.scan_cs_lines(raw_lines)
    comment_stripped = _cs.strip_cs_comments(raw_lines)
    reads: Dict[str, List[int]] = {}
    for idx, line in enumerate(comment_stripped):
        if "GetEnvironmentVariable" in code_only[idx]:
            for m in CS_ENV_READ_RE.finditer(line):
                if m.group(1).strip():
                    reads.setdefault(m.group(1).strip(), []).append(idx + 1)
    return reads
