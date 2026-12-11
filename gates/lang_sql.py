#!/usr/bin/env python3
"""SQL / PL/pgSQL / T-SQL / MySQL / Oracle lexical scanner and Layer-1 diff helpers.

Zero third-party dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


SQL_EXTENSIONS = frozenset({".sql"})
SQL_SIMPLE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$.-]*$")
SQL_QUOTED_IDENT_TOK_RE = re.compile(r'"([A-Za-z_][A-Za-z0-9_$.-]*)"(?!")')
SQL_BACKTICK_IDENT_TOK_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_$.-]*)`(?!`)")
SQL_RESERVED_IDENT_WORDS = frozenset({
    "BEGIN", "END", "CASE", "WHEN", "IF", "ELSIF", "ELSEIF", "LOOP",
    "WHILE", "FOR", "RETURN", "RAISE", "THROW", "RAISERROR", "SIGNAL", "DECLARE",
})
SQL_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
SQL_BODY_BEFORE_DOLLAR_RE = re.compile(r"(?:\b(?:AS|DO)\b|\bLANGUAGE\s+[A-Za-z_]\w*)\s*$", re.IGNORECASE)
SQL_TODO_RE = re.compile(r"(?:^\s*\*?\s*(?:TODO|FIXME)\b|\b(?:TODO|FIXME)\s*[:(\[])")
SQL_NOT_IMPL_CALL_RE = re.compile(
    r"\b(?:RAISE\s+EXCEPTION|THROW\s+\d+\s*,|RAISERROR\s*\(|SIGNAL\s+SQLSTATE\b)",
    re.IGNORECASE,
)
SQL_NOT_IMPL_TEXT_RE = re.compile(
    r"(?:not\s+implemented|unimplemented|todo\s*:\s*implement)",
    re.IGNORECASE,
)
SQL_DEBUG_RE = re.compile(r"\bRAISE\s+DEBUG\b", re.IGNORECASE)
SQL_WHEN_OTHERS_RE = re.compile(r"\bWHEN\s+OTHERS\s+THEN\b", re.IGNORECASE)
SQL_HANDLER_TOKEN_RE = re.compile(
    r"\b(?:BEGIN|CASE|END\s+(?:IF|LOOP|CASE)|END|WHEN\s+[A-Za-z_])\b",
    re.IGNORECASE,
)
SQL_TSQL_CATCH_TOKEN_RE = re.compile(r"\b(?:BEGIN|END)\s+CATCH\b", re.IGNORECASE)
SQL_MYSQL_HANDLER_START_RE = re.compile(
    r"\bDECLARE\s+(?:CONTINUE|EXIT)\s+HANDLER\s+FOR\s+SQLEXCEPTION\b",
    re.IGNORECASE,
)
SQL_MYSQL_BLOCK_TOKEN_RE = re.compile(
    r"\b(?:BEGIN|CASE|END\s+(?:IF|LOOP|CASE)|END)\b",
    re.IGNORECASE,
)


def is_sql_path(path: str) -> bool:
    return path.lower().endswith(".sql")


def _is_sql_backslash_escape(line: str, i: int, state: Dict[str, Any]) -> bool:
    if state["quote"] not in ("'", '"') or line[i] != "\\" or i + 1 >= len(line):
        return False
    if state["backslash_escape"]:
        return True
    return line[i + 1] == "'" and i + 2 < len(line) and (line[i + 2].isalnum() or line[i + 2] == "_")


def _consume_sql_quote_char(
    line: str, i: int, state: Dict[str, Any], chars: List[str], preserve_strings: bool
) -> int:
    q = state["quote"]
    if line[i : i + 2] == q + q:
        chars.append(q + q if preserve_strings else "  ")
        return i + 2
    if _is_sql_backslash_escape(line, i, state):
        chars.append(line[i : i + 2] if preserve_strings else "  ")
        return i + 2
    if line[i] == q:
        state["quote"] = ""
        state["backslash_escape"] = False
        chars.append(q)
        return i + 1
    chars.append(line[i] if preserve_strings else " ")
    return i + 1


def _consume_sql_multiline_state(
    line: str, i: int, lineno: int, state: Dict[str, Any],
    chars: List[str], block_buf: List[str], comments: List[Tuple[int, str]],
    preserve_strings: bool,
) -> int:
    if state["block_depth"] > 0:
        if line[i : i + 2] == "/*":
            state["block_depth"] += 1
            block_buf.append("/*")
            return i + 2
        if line[i : i + 2] == "*/":
            state["block_depth"] -= 1
            if state["block_depth"] == 0:
                comments.append((lineno, "".join(block_buf)))
                block_buf.clear()
                chars.append(" ")
            else:
                block_buf.append("*/")
            return i + 2
        block_buf.append(line[i])
        return i + 1
    dtag = state["dollar_data_tag"]
    if dtag:
        end_pos = line.find(dtag, i)
        if end_pos == -1:
            chars.append(line[i:] if preserve_strings else " " * (len(line) - i))
            return len(line)
        token = line[i : end_pos + len(dtag)]
        chars.append(token if preserve_strings else "'".rjust(len(token)))
        state["dollar_data_tag"] = ""
        return end_pos + len(dtag)
    return _consume_sql_quote_char(line, i, state, chars, preserve_strings)


def _open_sql_dollar(
    line: str, i: int, state: Dict[str, Any], chars: List[str],
    preserve_strings: bool, prev_tail: str,
) -> int:
    dm = SQL_DOLLAR_TAG_RE.match(line, i)
    if not dm:
        return -1
    tag = dm.group(0)
    if state["dollar_body_tag"] == tag:
        state["dollar_body_tag"] = ""
        chars.append(tag)
        return dm.end()
    prefix = (prev_tail + " " + "".join(chars)).strip()
    if not state["dollar_body_tag"] and SQL_BODY_BEFORE_DOLLAR_RE.search(prefix):
        state["dollar_body_tag"] = tag
        chars.append(tag)
        return dm.end()
    state["dollar_data_tag"] = tag
    chars.append(tag if preserve_strings else "'".ljust(len(tag)))
    return dm.end()


def _open_sql_ident_quote(
    line: str, i: int, ch: str, state: Dict[str, Any], chars: List[str]
) -> int:
    pat = SQL_QUOTED_IDENT_TOK_RE if ch == '"' else SQL_BACKTICK_IDENT_TOK_RE
    m_ident = pat.match(line, i)
    if m_ident and m_ident.group(1).upper() not in SQL_RESERVED_IDENT_WORDS:
        chars.append(m_ident.group(0))
        return m_ident.end()
    state["quote"] = ch
    state["backslash_escape"] = ch == '"'
    chars.append(ch)
    return i + 1


def _open_sql_bracket(line: str, i: int, chars: List[str], preserve_strings: bool) -> int:
    close_b = line.find("]", i + 1)
    if close_b == -1 or ";" in line[i + 1 : close_b] or "(" in line[i + 1 : close_b]:
        return -1
    inner = line[i + 1 : close_b]
    keep = preserve_strings or (
        bool(SQL_SIMPLE_IDENT_RE.match(inner)) and inner.upper() not in SQL_RESERVED_IDENT_WORDS
    )
    chars.append(line[i : close_b + 1] if keep else "[" + " " * len(inner) + "]")
    return close_b + 1


def _open_sql_quote_or_bracket(
    line: str, i: int, state: Dict[str, Any], chars: List[str], preserve_strings: bool
) -> int:
    ch = line[i]
    if ch == "[":
        return _open_sql_bracket(line, i, chars, preserve_strings)
    if ch in ('"', "`"):
        return _open_sql_ident_quote(line, i, ch, state, chars)
    if ch == "'":
        state["quote"] = "'"
        is_pg_escape = i > 0 and line[i - 1] in ("E", "e")
        state["backslash_escape"] = is_pg_escape and (i == 1 or not (line[i - 2].isalnum() or line[i - 2] == "_"))
        chars.append("'")
        return i + 1
    return -1


def _consume_sql_open(
    line: str, i: int, lineno: int, state: Dict[str, Any],
    chars: List[str], block_buf: List[str], comments: List[Tuple[int, str]],
    preserve_strings: bool, prev_tail: str,
) -> int:
    if line[i : i + 2] == "--":
        comments.append((lineno, line[i + 2 :]))
        return len(line)
    if line[i] == "#" and line[i : i + 2] != "#!":
        before = line[:i].rstrip()
        if not before or before.endswith(";"):
            comments.append((lineno, line[i + 1 :]))
            return len(line)
    if line[i : i + 2] == "/*":
        state["block_depth"] = 1
        block_buf.clear()
        chars.append(" ")
        return i + 2
    if line[i] == "$":
        return _open_sql_dollar(line, i, state, chars, preserve_strings, prev_tail)
    return _open_sql_quote_or_bracket(line, i, state, chars, preserve_strings)


def _scan_sql_single_line(
    line: str, lineno: int, state: Dict[str, Any], comments: List[Tuple[int, str]],
    *, preserve_strings: bool, prev_tail: str,
) -> str:
    chars: List[str] = []
    block_buf: List[str] = []
    i = 0
    while i < len(line):
        if state["block_depth"] > 0 or state["quote"] or state["dollar_data_tag"]:
            i = _consume_sql_multiline_state(line, i, lineno, state, chars, block_buf, comments, preserve_strings)
            continue
        nxt = _consume_sql_open(line, i, lineno, state, chars, block_buf, comments, preserve_strings, prev_tail)
        if nxt != -1:
            i = nxt
            continue
        chars.append(line[i])
        i += 1
    if state["block_depth"] > 0 and block_buf:
        comments.append((lineno, "".join(block_buf)))
    return "".join(chars)


def scan_sql_lines(
    lines: Sequence[str], *, preserve_strings: bool = False
) -> Tuple[List[str], List[Tuple[int, str]]]:
    """Stateful multi-dialect SQL scanner returning (code_only_lines, [(1-based lineno, comment_body)])."""
    state: Dict[str, Any] = {
        "block_depth": 0, "quote": "", "backslash_escape": False,
        "dollar_body_tag": "", "dollar_data_tag": "",
    }
    comments: List[Tuple[int, str]] = []
    out: List[str] = []
    prev_tail = ""
    for idx, line in enumerate(lines, start=1):
        scanned = _scan_sql_single_line(
            line, idx, state, comments, preserve_strings=preserve_strings, prev_tail=prev_tail
        )
        out.append(scanned)
        if scanned.strip():
            prev_tail = scanned.strip()[-64:]
    return out, comments


def strip_sql_comments(lines: Sequence[str]) -> List[str]:
    """Return SQL lines with comments stripped while preserving string literal contents."""
    cleaned, _ = scan_sql_lines(lines, preserve_strings=True)
    return cleaned


def find_sql_todo_lines(comments: Sequence[Tuple[int, str]]) -> Set[int]:
    return {ln for ln, body in comments if SQL_TODO_RE.search(body)}


def find_sql_not_implemented(raw_lines: Sequence[str], code_only: Sequence[str]) -> List[Tuple[int, int]]:
    """Inclusive line spans from each error call through its placeholder message."""
    # String masking preserves width, so only real calls and statement separators
    # in code determine which part of the literal-preserving text to inspect.
    code = "\n".join(code_only)
    calls = list(SQL_NOT_IMPL_CALL_RE.finditer(code))
    if not calls:
        return []
    text = "\n".join(strip_sql_comments(raw_lines))
    hits: List[Tuple[int, int]] = []
    for i, call in enumerate(calls):
        stop = calls[i + 1].start() if i + 1 < len(calls) else len(code)
        semi = code.find(";", call.end(), stop)
        if semi != -1:
            stop = semi
        else:
            # Bound lookahead for unterminated statements and partial patches.
            limit = re.match(r"(?:[^\n]*\n){5}", code[call.end():stop])
            if limit:
                stop = call.end() + limit.end()
        message = SQL_NOT_IMPL_TEXT_RE.search(text, call.end(), stop)
        if message:
            hits.append((code.count("\n", 0, call.start()) + 1, code.count("\n", 0, message.end()) + 1))
    return hits


def find_sql_debug_leftovers(code_only: Sequence[str]) -> List[Tuple[int, str]]:
    return [
        (idx + 1, m.group(0).strip())
        for idx, line in enumerate(code_only)
        for m in [SQL_DEBUG_RE.search(line)]
        if m
    ]


def _when_others_end_offset(joined: str, start_pos: int) -> int:
    case_depth = 0
    begin_depth = 0
    for tm in SQL_HANDLER_TOKEN_RE.finditer(joined, start_pos):
        tok = re.sub(r"\s+", " ", tm.group(0).upper())
        if tok == "BEGIN":
            begin_depth += 1
        elif tok == "CASE":
            case_depth += 1
        elif tok == "END CASE":
            case_depth = max(0, case_depth - 1)
        elif tok in ("END IF", "END LOOP"):
            continue
        elif tok == "END":
            if case_depth > 0:
                case_depth -= 1
            elif begin_depth > 0:
                begin_depth -= 1
            else:
                return tm.start()
        elif tok.startswith("WHEN ") and case_depth == 0 and begin_depth == 0:
            return tm.start()
    return len(joined)


def _find_tsql_catch_handlers(joined: str) -> List[Tuple[int, int, str]]:
    stack: List[Tuple[int, int]] = []
    spans: List[Tuple[int, int, str]] = []
    for tm in SQL_TSQL_CATCH_TOKEN_RE.finditer(joined):
        tok = tm.group(0).upper().split()[0]
        if tok == "BEGIN":
            stack.append((tm.start(), tm.end()))
        elif stack:
            open_s, body_s = stack.pop()
            spans.append((open_s, tm.end(), joined[body_s : tm.start()].strip()))
    return spans


def _find_mysql_handler_end(joined: str, after_for_pos: int) -> Optional[Tuple[int, int]]:
    tail = joined[after_for_pos:]
    pos = after_for_pos + (len(tail) - len(tail.lstrip()))
    if not re.match(r"BEGIN\b", joined[pos:], re.IGNORECASE):
        semi = joined.find(";", pos)
        return (pos, semi) if semi != -1 else None
    body_start = pos + 5
    depth = 1
    case_depth = 0
    for tm in SQL_MYSQL_BLOCK_TOKEN_RE.finditer(joined, body_start):
        tok = re.sub(r"\s+", " ", tm.group(0).upper())
        if tok == "BEGIN":
            depth += 1
        elif tok == "CASE":
            case_depth += 1
        elif tok == "END CASE":
            case_depth = max(0, case_depth - 1)
        elif tok == "END":
            if case_depth > 0:
                case_depth -= 1
            else:
                depth -= 1
                if depth == 0:
                    return body_start, tm.start()
    return None


def iter_sql_broad_handlers(code_only: Sequence[str]) -> List[Tuple[int, int, str, str]]:
    """Return [(start_1based, end_1based, dialect_label, code_body)] across PG/Oracle/T-SQL/MySQL."""
    joined = "\n".join(code_only)
    handlers: List[Tuple[int, int, str, str]] = []
    for m in SQL_WHEN_OTHERS_RE.finditer(joined):
        start_ln = joined.count("\n", 0, m.start()) + 1
        end_pos = _when_others_end_offset(joined, m.end())
        end_ln = joined.count("\n", 0, end_pos) + 1
        handlers.append((start_ln, end_ln, "WHEN OTHERS", joined[m.end() : end_pos].strip()))
    for open_s, close_e, body in _find_tsql_catch_handlers(joined):
        start_ln = joined.count("\n", 0, open_s) + 1
        end_ln = joined.count("\n", 0, close_e) + 1
        handlers.append((start_ln, end_ln, "BEGIN CATCH", body))
    for m in SQL_MYSQL_HANDLER_START_RE.finditer(joined):
        span = _find_mysql_handler_end(joined, m.end())
        if span is None:
            continue
        body_s, body_e = span
        start_ln = joined.count("\n", 0, m.start()) + 1
        end_ln = joined.count("\n", 0, body_e) + 1
        handlers.append((start_ln, end_ln, "HANDLER FOR SQLEXCEPTION", joined[body_s:body_e].strip()))
    return handlers


def find_sql_silent_catches(code_only: Sequence[str]) -> List[Tuple[int, int]]:
    """Detect silent broad SQL exception handlers across PL/pgSQL, Oracle, T-SQL, and MySQL."""
    hits: List[Tuple[int, int]] = []
    for start_ln, end_ln, _, body in iter_sql_broad_handlers(code_only):
        compact = re.sub(r"\s+", " ", body).strip().rstrip(";").strip()
        if not compact or compact.upper() == "NULL":
            hits.append((start_ln, end_ln))
    return hits
