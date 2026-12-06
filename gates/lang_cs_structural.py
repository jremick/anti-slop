#!/usr/bin/env python3
"""C# Layer-2 structural and Layer-3 architecture helpers.

Zero third-party dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

_PKG_PARENT = str(Path(__file__).resolve().parents[1])
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from gates import lang_cs as _cs  # noqa: E402


CS_TEST_ATTR_RE = re.compile(
    r"^\s*\[\s*(?:(?:global::)?(?:Xunit(?:\.v3)?|NUnit\.Framework|Microsoft\.VisualStudio\.TestTools\.UnitTesting)\.)?"
    r"(?:Fact|Theory|Test|TestCase|TestCaseSource|TestMethod|DataTestMethod|StaFact|StaTheory|SkippableFact|SkippableTheory)(?:Attribute)?\b"
)
CS_ATTR_ASSERT_RE = re.compile(r"\b(?:ExpectedResult\s*=|ExpectedException(?:Attribute)?\b)")
CS_REAL_ASSERT_RE = re.compile(
    r"\b(?:Assert\s*\.\s*\w+|Assert[A-Z]\w*\s*\(|Should\w*\s*\(|Expect\w*\s*\(|Throws\w*\s*\("
    r"|Check[A-Z]\w*\s*\(|Ensure[A-Z]\w*\s*\(|Require[A-Z]\w*\s*\(|Is\s*\.\s*\w+|Must\w*\s*\(|Fail\s*\()"
)
CS_MOCK_SETUP_RE = re.compile(
    r"\b(?:new\s+Mock\s*<|Mock\s*\.\s*Of\s*<|Substitute\s*\.\s*For\s*<|A\s*\.\s*Fake\s*<)"
)
CS_MOCK_VERIFY_RE = re.compile(
    r"\.\s*(?:Verify(?:Get|Set|All|NoOtherCalls)?\s*\(|Received\s*(?:\([^)]*\))?\s*\.|DidNotReceive\s*\()"
    r"|\bA\s*\.\s*CallTo\s*\([^)]*\)\s*\.\s*MustHaveHappened"
)
CS_TAUTOLOGY_RE = re.compile(
    r"\bAssert\s*\.\s*(?:True\s*\(\s*true\s*\)|False\s*\(\s*false\s*\))"
    r"|\bAssert\s*\.\s*(?:Equal|Same|StrictEqual)\s*\(\s*(true|false|\d+|\"[^\"]*\"|[A-Za-z_]\w*)\s*,\s*\1\s*\)"
)
CS_ENV_FALLBACK_RE = re.compile(
    r'\b(?:(?:global::)?System\.)?Environment\s*\.\s*GetEnvironmentVariable\s*\(\s*"([^"]+)"\s*\)\s*\?\?\s*"([^"]+)"'
)
CS_ENV_READ_RE = re.compile(
    r'\b(?:(?:global::)?System\.)?Environment\s*\.\s*GetEnvironmentVariable\s*\(\s*"([^"]+)"\s*\)'
)
CS_LOG_OR_THROW_RE = re.compile(
    r"\b(?:throw\b|Console\s*\.\s*Error|Debug\s*\.\s*Write|Trace\s*\.\s*Write|\w*[Ll]og(?:ger)?\s*\.\s*\w+)"
)
CS_LITERAL_RETURN_RE = re.compile(
    r"\breturn\s+(?:null|false|true|default(?:\([^)]*\))?|-?\d+(?:\.\d+)?[mMfFdDuUlL]*|\"\"|\[\]|string\.Empty"
    r"|(?:Array|Enumerable)\.Empty<[^>]+>\s*\(\s*\))\s*;"
)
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
CS_COMMENT_STRONG_RE = re.compile(
    r"^(?:using\s+[A-Za-z_][\w.]*\s*;|namespace\s+[A-Za-z_][\w.]*|"
    r"(?:public|private|protected|internal)\s+(?:static\s+|async\s+|readonly\s+|sealed\s+|override\s+)*"
    r"(?:class|struct|record|interface|void|Task|var|[A-Z]\w*)\b|"
    r"(?:var|await|return|throw|foreach|while|switch)\b.*(?:;|\{)\s*$|if\s*\([^)]*\)\s*(?:\{|return\b|throw\b)|"
    r"[A-Za-z_][\w.<>]*(?:\s*\([^)]*\))?\s*=\s*[^=].*;\s*$|[A-Za-z_][\w.]*\s*\([^)]*\)\s*;\s*$)"
)
CS_COMMENT_WEAK_RE = re.compile(r"^(?:\{|\}|\};|\);|else\s*\{?|catch\b|finally\s*\{?)$")


def _next_allman_brace(code_only: Sequence[str], after_idx: int) -> Optional[Tuple[int, int]]:
    nxt = after_idx + 1
    while nxt < len(code_only):
        stripped = code_only[nxt].lstrip()
        if not stripped or stripped.startswith("where "):
            nxt += 1
            continue
        return (nxt, code_only[nxt].find("{")) if stripped.startswith("{") else None
    return None


def _find_cs_sig_body_start(code_only: Sequence[str], sig_idx: int) -> Optional[Tuple[int, int]]:
    """Advance past a C# method signature to its opening `{`, returning `(line_idx, col)`."""
    pdepth = 0
    j = sig_idx
    while j < len(code_only):
        cur = code_only[j]
        pdepth += cur.count("(") - cur.count(")")
        if pdepth <= 0:
            if "{" in cur:
                return j, cur.find("{")
            if "=>" in cur or cur.rstrip().endswith(";"):
                return None
            if ")" in cur:
                break
            if j > sig_idx and cur.strip() and not cur.lstrip().startswith("where "):
                break
        j += 1
    return _next_allman_brace(code_only, j)


def _extract_cs_test_body(
    raw_lines: Sequence[str], code_only: Sequence[str], sig_idx: int
) -> Optional[Tuple[int, str, str]]:
    """Return `(end_excl, code_body, raw_body)` for a block or expression-bodied C# test."""
    loc = _find_cs_sig_body_start(code_only, sig_idx)
    if loc is not None:
        blk = _cs.extract_brace_block(code_only, loc[0], loc[1])
        if blk is None:
            return None
        return blk[1], "\n".join(blk[2]), "\n".join(raw_lines[blk[0] : blk[1]])
    # Check expression-bodied test: `public void Foo() => ...;`
    pdepth = 0
    for j in range(sig_idx, min(len(code_only), sig_idx + 12)):
        cur = code_only[j]
        pdepth += cur.count("(") - cur.count(")")
        if pdepth <= 0 and "=>" in cur:
            arrow = cur.find("=>")
            end = j
            while end < len(code_only) and ";" not in code_only[end]:
                end += 1
            if end >= len(code_only):
                return None
            code_part = "\n".join([cur[arrow + 2 :]] + list(code_only[j + 1 : end + 1]))
            raw_part = "\n".join([raw_lines[j][arrow + 2 :]] + list(raw_lines[j + 1 : end + 1]))
            return end + 1, code_part, raw_part
    return None


def _classify_cs_test_body(code_body: str, raw_body: str, attr_assert: bool) -> Optional[str]:
    real_asserts = len(CS_REAL_ASSERT_RE.findall(code_body))
    mock_verifies = len(CS_MOCK_VERIFY_RE.findall(code_body))
    mocks = len(CS_MOCK_SETUP_RE.findall(code_body))
    tauts = len(CS_TAUTOLOGY_RE.findall(raw_body))
    if tauts > 0 and tauts >= real_asserts + mock_verifies:
        return "tautological"
    if real_asserts == 0 and not attr_assert and mocks >= 3:
        return "over_mocked"
    if real_asserts == 0 and mock_verifies == 0 and not attr_assert:
        return "assertion_free"
    return None


def find_cs_test_theater(source: str) -> List[Tuple[int, int, str]]:
    """Return [(start_ln, end_ln, kind)] for assertion-free, tautological, or over-mocked C# tests."""
    raw_lines = source.splitlines()
    code_only, _ = _cs.scan_cs_lines(raw_lines)
    n = len(code_only)
    findings: List[Tuple[int, int, str]] = []
    i = 0
    while i < n:
        if not CS_TEST_ATTR_RE.match(code_only[i]):
            i += 1
            continue
        attr_start = i
        sig_idx = i + 1
        while sig_idx < n and (not code_only[sig_idx].strip() or code_only[sig_idx].lstrip().startswith("[")):
            sig_idx += 1
        if sig_idx >= n or "(" not in code_only[sig_idx]:
            i = sig_idx + 1
            continue
        attr_text = "\n".join(raw_lines[attr_start:sig_idx])
        extracted = _extract_cs_test_body(raw_lines, code_only, sig_idx)
        if extracted is None:
            i = sig_idx + 1
            continue
        end_excl, code_body, raw_body = extracted
        kind = _classify_cs_test_body(code_body, raw_body, bool(CS_ATTR_ASSERT_RE.search(attr_text)))
        if kind is not None:
            findings.append((sig_idx + 1, end_excl, kind))
        i = max(end_excl, i + 1)
    return findings


def find_cs_silent_fallbacks(
    source: str, *, is_test: bool, sensitive_env_re: re.Pattern[str]
) -> List[Tuple[int, int, str, Dict[str, Any]]]:
    """Return [(start_ln, end_ln, message_detail, meta)] for C# silent fallbacks."""
    raw_lines = source.splitlines()
    code_only, _ = _cs.scan_cs_lines(raw_lines)
    hits: List[Tuple[int, int, str, Dict[str, Any]]] = []
    if not is_test:
        for idx, line in enumerate(raw_lines):
            if "GetEnvironmentVariable" not in code_only[idx]:
                continue
            for em in CS_ENV_FALLBACK_RE.finditer(line):
                if sensitive_env_re.search(em.group(1)) and em.group(2).strip():
                    hits.append((
                        idx + 1, idx + 1,
                        f"supplies a hardcoded fallback string for sensitive env var '{em.group(1)}'.",
                        {"kind": "sensitive_env_default", "env_key": em.group(1)},
                    ))
    for start_ln, end_ln, body in _cs.find_cs_broad_catches(code_only):
        if not body or len(body) > 2 or CS_LOG_OR_THROW_RE.search(" ".join(body)):
            continue
        raw_span = " ".join(
            raw_lines[ln - 1]
            for ln in range(start_ln, min(end_ln, len(raw_lines)) + 1)
            if code_only[ln - 1].strip()
        )
        if CS_LITERAL_RETURN_RE.search(raw_span):
            hits.append((
                start_ln, end_ln,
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
        m = CS_METHOD_START_RE.match(line)
        if not m or m.group(1) in CS_NON_METHOD_KEYWORDS or CS_TYPE_DECL_RE.search(line[: m.start(1)]):
            i += 1
            continue
        loc = _find_cs_sig_body_start(code_only, i)
        blk = _cs.extract_brace_block(code_only, loc[0], loc[1]) if loc else None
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
    """Return contiguous pure non-XML-doc `//` comment line groups in C#."""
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
    reads: Dict[str, List[int]] = {}
    for idx, raw in enumerate(raw_lines):
        if "GetEnvironmentVariable" in code_only[idx]:
            for m in CS_ENV_READ_RE.finditer(raw):
                if m.group(1).strip():
                    reads.setdefault(m.group(1).strip(), []).append(idx + 1)
    return reads
