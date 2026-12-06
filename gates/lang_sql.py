#!/usr/bin/env python3
"""SQL / PL/pgSQL / T-SQL / MySQL / Oracle lexical scanning and diff/structural helpers.

Zero third-party dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


SQL_EXTENSIONS = frozenset({".sql"})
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
SQL_LOG_OR_RAISE_RE = re.compile(
    r"\b(?:RAISE\b|THROW\b|RAISERROR\b|SIGNAL\b|PERFORM\b|INSERT\s+INTO\b|CALL\b|EXEC(?:UTE)?\b)",
    re.IGNORECASE,
)
SQL_NON_STRING_LITERAL_RETURN_RE = re.compile(
    r"\bRETURN\s+(?:NULL|FALSE|TRUE|-?\d+(?:\.\d+)?)(?:\s*;|\s*(?:$|\bEND\b))",
    re.IGNORECASE | re.MULTILINE,
)
SQL_CODE_STRING_RETURN_RE = re.compile(r"\bRETURN\s+''(?:::\w+)?(?:\s*;|\s*(?:$|\bEND\b))", re.IGNORECASE | re.MULTILINE)
SQL_LITERAL_RETURN_RE = re.compile(
    r"\bRETURN\s+(?:NULL|FALSE|TRUE|-?\d+(?:\.\d+)?|''|'\{\}'(?:::\w+)?|'\[\]'(?:::\w+)?)(?:\s*;|\s*(?:$|\bEND\b))",
    re.IGNORECASE | re.MULTILINE,
)
SQL_ROUTINE_START_RE = re.compile(
    r"^\s*(?:CREATE\s+(?:OR\s+(?:REPLACE|ALTER)\s+)?|ALTER\s+)"
    r"(?:FUNCTION|PROCEDURE|PROC|TRIGGER|PACKAGE\s+BODY)\s+"
    r"((?:[A-Za-z_][\w$]*|\"[^\"]+\"|`[^`]+`|\[[^\]]+\])(?:\.(?:[A-Za-z_][\w$]*|\"[^\"]+\"|`[^`]+`|\[[^\]]+\]))*)",
    re.IGNORECASE,
)
SQL_ROUTINE_BLOCK_TOKEN_RE = re.compile(
    r"\b(?:BEGIN\s+(?:TRY|CATCH|TRAN|TRANSACTION)|BEGIN|CASE|END\s+(?:IF|LOOP|CASE|TRY|CATCH)|END)\b",
    re.IGNORECASE,
)
SQL_GO_LINE_RE = re.compile(r"^\s*GO\s*$", re.IGNORECASE)
SQL_BRANCH_RE = re.compile(r"\b(?:IF|ELSIF|ELSEIF|CASE|WHEN|LOOP|WHILE|FOR)\b", re.IGNORECASE)
SQL_COMMENT_STRONG_RE = re.compile(
    r"^(?:(?:SELECT|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|CREATE\s+(?:OR\s+(?:REPLACE|ALTER)\s+)?(?:TABLE|FUNCTION|PROCEDURE|PROC|VIEW|INDEX|TRIGGER)|"
    r"ALTER\s+(?:TABLE|PROCEDURE|PROC|FUNCTION)|DROP\s+(?:TABLE|FUNCTION|PROCEDURE|VIEW|INDEX)|PERFORM|RETURN|RAISE|DECLARE)\b.*|"
    r"(?:IF|ELSIF|ELSEIF)\s+.+\s+THEN\b.*|[A-Za-z_][\w.]*\s*:=\s*.+;\s*$)",
    re.IGNORECASE,
)
SQL_COMMENT_WEAK_RE = re.compile(
    r"^(?:BEGIN|END(?:\s+IF|\s+LOOP|\s+CASE)?\s*;?|ELSE|EXCEPTION|THEN|FROM\s+\w+|WHERE\s+\w+|AND\s+\w+|OR\s+\w+)\s*;?$",
    re.IGNORECASE,
)
SQL_BOILERPLATE_PREFIXES = (
    "begin;", "commit;", "set ", "grant ", "revoke ", "comment on ",
    "create index", "create unique index", "end;", "end$$;",
)
SQL_HANDLER_DELIM_RE = re.compile(r"^(?:END\s+(?:IF|LOOP|CASE)|ELSE|BEGIN|END)$", re.IGNORECASE)


def is_sql_path(path: str) -> bool:
    return path.lower().endswith(".sql")


def _consume_sql_quote_char(
    line: str, i: int, state: Dict[str, Any], chars: List[str], preserve_strings: bool
) -> int:
    q = state["quote"]
    is_ident = q in ('"', "`")
    emit = is_ident or preserve_strings
    if line[i : i + 2] == q + q:
        if emit:
            chars.append(q + q)
        return i + 2
    if q == "'" and line[i] == "\\" and i + 1 < len(line):
        nxt_ch = line[i + 1]
        is_escaped_quote = (
            state["backslash_escape"]
            or (nxt_ch == "'" and i + 2 < len(line) and (line[i + 2].isalnum() or line[i + 2] == "_"))
        )
        if is_escaped_quote:
            if emit:
                chars.append(line[i : i + 2])
            return i + 2
    if line[i] == q:
        state["quote"] = ""
        state["backslash_escape"] = False
        chars.append(q)
        return i + 1
    if emit:
        chars.append(line[i])
    return i + 1


def _consume_sql_multiline_state(
    line: str, i: int, lineno: int, state: Dict[str, Any],
    chars: List[str], block_buf: List[str], comments: List[Tuple[int, str]],
    preserve_strings: bool,
) -> int:
    """Advance one step inside an open SQL block comment, dollar data literal, or quoted span."""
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
            if preserve_strings:
                chars.append(line[i:])
            return len(line)
        if preserve_strings:
            chars.append(line[i : end_pos + len(dtag)])
        else:
            chars.append("'")
        state["dollar_data_tag"] = ""
        return end_pos + len(dtag)
    return _consume_sql_quote_char(line, i, state, chars, preserve_strings)


def _is_routine_dollar_open(chars: Sequence[str], prev_tail: str) -> bool:
    prefix = (prev_tail + " " + "".join(chars)).strip()
    return bool(SQL_BODY_BEFORE_DOLLAR_RE.search(prefix))


def _consume_sql_open(
    line: str, i: int, lineno: int, state: Dict[str, Any],
    chars: List[str], block_buf: List[str], comments: List[Tuple[int, str]],
    preserve_strings: bool, prev_tail: str,
) -> int:
    """Handle SQL comment/string/identifier openers at `i`; return next index or -1 if normal code."""
    if line[i : i + 2] == "--":
        comments.append((lineno, line[i + 2 :]))
        return len(line)
    if line[i] == "#" and not line[:i].strip() and line[i : i + 2] != "#!":
        comments.append((lineno, line[i + 1 :]))
        return len(line)
    if line[i : i + 2] == "/*":
        state["block_depth"] = 1
        block_buf.clear()
        chars.append(" ")
        return i + 2
    if line[i] == "[":
        close_b = line.find("]", i + 1)
        if close_b != -1 and ";" not in line[i + 1 : close_b] and "(" not in line[i + 1 : close_b]:
            chars.append(line[i : close_b + 1])
            return close_b + 1
    if line[i] in ("'", '"', "`"):
        state["quote"] = line[i]
        state["backslash_escape"] = (
            line[i] == "'"
            and i > 0
            and line[i - 1] in ("E", "e")
            and (i == 1 or not (line[i - 2].isalnum() or line[i - 2] == "_"))
        )
        chars.append(line[i])
        return i + 1
    if line[i] == "$":
        dm = SQL_DOLLAR_TAG_RE.match(line, i)
        if dm:
            tag = dm.group(0)
            if state["dollar_body_tag"] == tag:
                state["dollar_body_tag"] = ""
                chars.append(tag)
                return dm.end()
            if not state["dollar_body_tag"] and _is_routine_dollar_open(chars, prev_tail):
                state["dollar_body_tag"] = tag
                chars.append(tag)
                return dm.end()
            # Data dollar-quoted string literal (single- or multi-line).
            state["dollar_data_tag"] = tag
            chars.append(tag if preserve_strings else "'")
            return dm.end()
    return -1


def _scan_sql_single_line(
    line: str, lineno: int, state: Dict[str, Any], comments: List[Tuple[int, str]],
    *, preserve_strings: bool, prev_tail: str,
) -> str:
    chars: List[str] = []
    block_buf: List[str] = []
    i = 0
    n = len(line)
    while i < n:
        if state["block_depth"] > 0 or state["quote"] or state["dollar_data_tag"]:
            i = _consume_sql_multiline_state(
                line, i, lineno, state, chars, block_buf, comments, preserve_strings
            )
            continue
        nxt = _consume_sql_open(
            line, i, lineno, state, chars, block_buf, comments, preserve_strings, prev_tail
        )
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


def find_sql_not_implemented(raw_lines: Sequence[str], code_only: Sequence[str]) -> List[Tuple[int, str]]:
    """Detect explicit not-implemented RAISE/THROW/RAISERROR/SIGNAL stubs (single- or multi-line)."""
    comment_stripped = strip_sql_comments(raw_lines)
    hits: List[Tuple[int, str]] = []
    n = len(code_only)
    for idx, code_line in enumerate(code_only):
        m = SQL_NOT_IMPL_CALL_RE.search(code_line)
        if not m:
            continue
        parts: List[str] = []
        for j in range(idx, min(n, idx + 5)):
            seg = comment_stripped[j]
            if j == idx:
                pos = seg.lower().find(m.group(0).split()[0].lower())
                if pos != -1:
                    seg = seg[pos:]
            semi = seg.find(";")
            if semi != -1:
                parts.append(seg[: semi + 1])
                break
            parts.append(seg)
        if SQL_NOT_IMPL_TEXT_RE.search(" ".join(parts)):
            hits.append((idx + 1, "not-implemented SQL placeholder"))
    return hits


def find_sql_debug_leftovers(code_only: Sequence[str]) -> List[Tuple[int, str]]:
    return [
        (idx + 1, m.group(0).strip())
        for idx, line in enumerate(code_only)
        for m in [SQL_DEBUG_RE.search(line)]
        if m
    ]


def _when_others_end_offset(joined: str, start_pos: int) -> int:
    """Find the closing offset of a PL/pgSQL or Oracle WHEN OTHERS handler respecting nested blocks."""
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
    """Token-walk nested T-SQL `BEGIN CATCH ... END CATCH` blocks in O(N) time."""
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
    ws_len = len(tail) - len(tail.lstrip())
    pos = after_for_pos + ws_len
    if re.match(r"BEGIN\b", joined[pos:], re.IGNORECASE):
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
            elif tok in ("END IF", "END LOOP"):
                continue
            elif tok == "END":
                if case_depth > 0:
                    case_depth -= 1
                else:
                    depth -= 1
                    if depth == 0:
                        return body_start, tm.start()
        return None
    semi = joined.find(";", pos)
    return (pos, semi) if semi != -1 else None


def _iter_sql_broad_handlers(code_only: Sequence[str]) -> List[Tuple[int, int, str, str]]:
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
    for start_ln, end_ln, _, body in _iter_sql_broad_handlers(code_only):
        compact = re.sub(r"\s+", " ", body).strip().rstrip(";").strip()
        if not compact or compact.upper() == "NULL":
            hits.append((start_ln, end_ln))
    return hits


def _sql_handler_returns_literal(
    code_body: str,
    comment_stripped: Sequence[str],
    start_ln: int,
    end_ln: int,
    dialect: str,
) -> bool:
    if SQL_NON_STRING_LITERAL_RETURN_RE.search(code_body):
        return True
    if not SQL_CODE_STRING_RETURN_RE.search(code_body):
        return False
    # `code_body` blanked strings to `''`; verify the comment-stripped handler span actually returns `''`/`'{}'`/`'[]'`.
    span_lines = list(comment_stripped[start_ln - 1 : min(end_ln, len(comment_stripped))])
    joined = "\n".join(span_lines)
    marker = SQL_WHEN_OTHERS_RE if dialect == "WHEN OTHERS" else (
        SQL_TSQL_CATCH_TOKEN_RE if dialect == "BEGIN CATCH" else SQL_MYSQL_HANDLER_START_RE
    )
    mm = marker.search(joined)
    if mm:
        joined = joined[mm.end() :]
    return bool(SQL_LITERAL_RETURN_RE.search(joined))


def find_sql_silent_fallbacks(
    raw_lines: Sequence[str], code_only: Sequence[str]
) -> List[Tuple[int, int, str]]:
    """Detect broad SQL catch handlers silently returning a literal fallback; returns [(start, end, dialect)]."""
    comment_stripped = strip_sql_comments(raw_lines)
    hits: List[Tuple[int, int, str]] = []
    for start_ln, end_ln, dialect, body in _iter_sql_broad_handlers(code_only):
        stmts = [
            s.strip()
            for s in re.split(r"[;\n]+", body)
            if s.strip() and not SQL_HANDLER_DELIM_RE.match(s.strip())
        ]
        if not stmts or len(stmts) > 3 or SQL_LOG_OR_RAISE_RE.search(body):
            continue
        if _sql_handler_returns_literal(body, comment_stripped, start_ln, end_ln, dialect):
            hits.append((start_ln, end_ln, dialect))
    return hits


def _find_dollar_routine_end(code_only: Sequence[str], start_idx: int) -> Optional[int]:
    n = len(code_only)
    for j in range(start_idx, min(n, start_idx + 12)):
        line = code_only[j]
        if j > start_idx and SQL_ROUTINE_START_RE.match(line):
            return None
        for dm in SQL_DOLLAR_TAG_RE.finditer(line):
            cand = dm.group(0)
            if line.find(cand, dm.end()) != -1:
                return j + 1
            for k in range(j + 1, n):
                if cand in code_only[k]:
                    return k + 1
            return None
        if ";" in line:
            return None
    return None


def _find_sql_routine_end(code_only: Sequence[str], start_idx: int) -> Optional[int]:
    """Find exclusive end index of a SQL routine body (dollar-quoted, BEGIN..END, or T-SQL GO batch)."""
    dollar_end = _find_dollar_routine_end(code_only, start_idx)
    if dollar_end is not None:
        return dollar_end
    begin_depth = 0
    case_depth = 0
    started = False
    is_alter = bool(re.match(r"^\s*ALTER\b", code_only[start_idx], re.IGNORECASE))
    for j in range(start_idx, len(code_only)):
        line = code_only[j]
        if j > start_idx and SQL_GO_LINE_RE.match(line):
            return j
        if j > start_idx and not started and SQL_ROUTINE_START_RE.match(line):
            return None
        for tm in SQL_ROUTINE_BLOCK_TOKEN_RE.finditer(line):
            tok = re.sub(r"\s+", " ", tm.group(0).upper())
            if tok == "BEGIN":
                begin_depth += 1
                started = True
            elif tok == "CASE":
                case_depth += 1
            elif tok == "END CASE":
                case_depth = max(0, case_depth - 1)
            elif tok == "END":
                if case_depth > 0:
                    case_depth -= 1
                elif started:
                    begin_depth -= 1
                    if begin_depth <= 0:
                        return j + 1
        if is_alter and not started and ";" in line:
            return None
    return None


def _normalize_sql_routine_name(raw_name: str) -> str:
    return ".".join(seg.strip('"`[]') for seg in raw_name.split("."))


def find_sql_routines(raw_lines: Sequence[str], code_only: Sequence[str]) -> List[Tuple[str, int, int, int, int]]:
    """Return [(name, start_ln, end_ln, non_blank_lines, branches)] for SQL functions/procedures/triggers."""
    del raw_lines  # Preserved in signature for caller compatibility; `code_only` holds comment-stripped SQL.
    n = len(code_only)
    routines: List[Tuple[str, int, int, int, int]] = []
    i = 0
    while i < n:
        m = SQL_ROUTINE_START_RE.match(code_only[i])
        if not m:
            i += 1
            continue
        end_excl = _find_sql_routine_end(code_only, i)
        if end_excl is None:
            i += 1
            continue
        slice_lines = code_only[i:end_excl]
        non_blank = sum(1 for ln in slice_lines if ln.strip())
        branches = sum(len(SQL_BRANCH_RE.findall(ln)) for ln in slice_lines)
        routines.append((_normalize_sql_routine_name(m.group(1)), i + 1, end_excl, non_blank, branches))
        i = max(end_excl, i + 1)
    return routines


def extract_sql_blocks(rel_path: str, source: str, *, min_lines: int) -> List[Dict[str, Any]]:
    """Extract normalized logic windows from SQL routine bodies for duplicate-block checks."""
    raw_lines = source.splitlines()
    code_only, _ = scan_sql_lines(raw_lines)
    blocks: List[Dict[str, Any]] = []
    for name, start_ln, end_ln, _, _ in find_sql_routines(raw_lines, code_only):
        meaningful: List[Tuple[int, str]] = []
        for idx in range(start_ln - 1, end_ln):
            norm = re.sub(r"\s+", " ", code_only[idx]).strip()
            low = norm.lower()
            if not norm or low in ("begin", "end", "end;", "declare") or low.startswith(SQL_BOILERPLATE_PREFIXES):
                continue
            meaningful.append((idx + 1, low))
        for i in range(0, max(0, len(meaningful) - min_lines + 1)):
            win = meaningful[i : i + min_lines]
            joined = "\n".join(txt for _, txt in win)
            if len(re.sub(r"\s+", "", joined)) >= 120:
                blocks.append({
                    "file": rel_path, "function": name, "start_line": win[0][0], "end_line": win[-1][0],
                    "stmts": min_lines, "is_whole_fn": False,
                    "hash": hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16],
                })
    return blocks


def extract_sql_pure_comment_groups(source: str) -> List[List[Tuple[int, str]]]:
    """Return contiguous pure comment line groups (`--`, leading `#`, or block comments) in SQL."""
    code_only, comments = scan_sql_lines(source.splitlines())
    by_line: Dict[int, str] = {}
    for ln, body in comments:
        if not code_only[ln - 1].strip():
            by_line.setdefault(ln, body)
    groups: List[List[Tuple[int, str]]] = []
    for ln in sorted(by_line):
        if groups and ln == groups[-1][-1][0] + 1:
            groups[-1].append((ln, by_line[ln]))
        else:
            groups.append([(ln, by_line[ln])])
    return groups


def classify_sql_comment_line(raw_body: str) -> str:
    stripped = raw_body.strip()
    if not stripped:
        return "neutral"
    if SQL_COMMENT_STRONG_RE.match(stripped):
        return "strong"
    return "weak" if SQL_COMMENT_WEAK_RE.match(stripped) else "prose"
