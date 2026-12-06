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
SQL_TSQL_CATCH_RE = re.compile(r"\bBEGIN\s+CATCH\b(.*?)\bEND\s+CATCH\b", re.IGNORECASE | re.DOTALL)
SQL_MYSQL_HANDLER_RE = re.compile(
    r"\bDECLARE\s+CONTINUE\s+HANDLER\s+FOR\s+SQLEXCEPTION\s+BEGIN\b(.*?)\bEND\s*;",
    re.IGNORECASE | re.DOTALL,
)
SQL_LOG_OR_RAISE_RE = re.compile(
    r"\b(?:RAISE\b|THROW\b|RAISERROR\b|SIGNAL\b|PERFORM\b|INSERT\s+INTO\b|CALL\b|EXEC(?:UTE)?\b)",
    re.IGNORECASE,
)
SQL_LITERAL_RETURN_RE = re.compile(
    r"\bRETURN\s+(?:NULL|FALSE|TRUE|-?\d+(?:\.\d+)?|''|'\{\}'(?:::\w+)?|'\[\]'(?:::\w+)?)(?:\s*;|\s*(?:$|\bEND\b))",
    re.IGNORECASE | re.MULTILINE,
)
SQL_ROUTINE_START_RE = re.compile(
    r"^\s*(?:CREATE\s+(?:OR\s+(?:REPLACE|ALTER)\s+)?|ALTER\s+)"
    r"(?:FUNCTION|PROCEDURE|PROC|TRIGGER|PACKAGE\s+BODY)\s+([A-Za-z_\[`\"][\w.\"`\[\]]*)",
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


def is_sql_path(path: str) -> bool:
    return path.lower().endswith(".sql")


def _consume_sql_multiline_state(
    line: str, i: int, lineno: int, state: Dict[str, Any],
    chars: List[str], block_buf: List[str], comments: List[Tuple[int, str]],
) -> int:
    """Advance one step inside an open SQL block comment or quoted literal."""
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
    q = state["quote"]
    if line[i : i + 2] == q + q:
        return i + 2
    if line[i] == q:
        state["quote"] = ""
        chars.append(q)
    return i + 1


def _consume_sql_open(
    line: str, i: int, lineno: int, state: Dict[str, Any],
    chars: List[str], block_buf: List[str], comments: List[Tuple[int, str]],
) -> int:
    """Handle SQL comment/string openers at `i`; return next index or -1 if normal code char."""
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
    if line[i] in ("'", '"', "`"):
        state["quote"] = line[i]
        chars.append(line[i])
        return i + 1
    if line[i] == "$":
        dm = SQL_DOLLAR_TAG_RE.match(line, i)
        if dm:
            close_pos = line.find(dm.group(0), dm.end())
            if close_pos != -1:
                chars.append("''")
                return close_pos + len(dm.group(0))
    return -1


def _scan_sql_single_line(
    line: str, lineno: int, state: Dict[str, Any], comments: List[Tuple[int, str]]
) -> str:
    chars: List[str] = []
    block_buf: List[str] = []
    i = 0
    n = len(line)
    while i < n:
        if state["block_depth"] > 0 or state["quote"]:
            i = _consume_sql_multiline_state(line, i, lineno, state, chars, block_buf, comments)
            continue
        nxt = _consume_sql_open(line, i, lineno, state, chars, block_buf, comments)
        if nxt != -1:
            i = nxt
            continue
        chars.append(line[i])
        i += 1
    if state["block_depth"] > 0 and block_buf:
        comments.append((lineno, "".join(block_buf)))
    return "".join(chars)


def scan_sql_lines(lines: Sequence[str]) -> Tuple[List[str], List[Tuple[int, str]]]:
    """Stateful multi-dialect SQL scanner returning (code_only_lines, [(1-based lineno, comment_body)])."""
    state: Dict[str, Any] = {"block_depth": 0, "quote": ""}
    comments: List[Tuple[int, str]] = []
    code_only = [_scan_sql_single_line(line, idx + 1, state, comments) for idx, line in enumerate(lines)]
    return code_only, comments


def find_sql_todo_lines(comments: Sequence[Tuple[int, str]]) -> Set[int]:
    return {ln for ln, body in comments if SQL_TODO_RE.search(body)}


def find_sql_not_implemented(raw_lines: Sequence[str], code_only: Sequence[str]) -> List[Tuple[int, str]]:
    """Detect explicit not-implemented RAISE/THROW/RAISERROR/SIGNAL stubs in SQL."""
    return [
        (idx + 1, "not-implemented SQL placeholder")
        for idx, code_line in enumerate(code_only)
        if SQL_NOT_IMPL_CALL_RE.search(code_line) and SQL_NOT_IMPL_TEXT_RE.search(raw_lines[idx])
    ]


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


def _iter_sql_broad_handlers(code_only: Sequence[str]) -> List[Tuple[int, int, str]]:
    """Return [(start_1based, end_1based, body_text)] for PL/pgSQL, Oracle, T-SQL, and MySQL catches."""
    joined = "\n".join(code_only)
    handlers: List[Tuple[int, int, str]] = []
    for m in SQL_WHEN_OTHERS_RE.finditer(joined):
        start_ln = joined.count("\n", 0, m.start()) + 1
        end_pos = _when_others_end_offset(joined, m.end())
        end_ln = joined.count("\n", 0, end_pos) + 1
        handlers.append((start_ln, end_ln, joined[m.end() : end_pos].strip()))
    for regex in (SQL_TSQL_CATCH_RE, SQL_MYSQL_HANDLER_RE):
        for m in regex.finditer(joined):
            start_ln = joined.count("\n", 0, m.start()) + 1
            end_ln = joined.count("\n", 0, m.end()) + 1
            handlers.append((start_ln, end_ln, m.group(1).strip()))
    return handlers


def find_sql_silent_catches(code_only: Sequence[str]) -> List[Tuple[int, int]]:
    """Detect silent broad SQL exception handlers across PL/pgSQL, Oracle, T-SQL, and MySQL."""
    hits: List[Tuple[int, int]] = []
    for start_ln, end_ln, body in _iter_sql_broad_handlers(code_only):
        compact = re.sub(r"\s+", " ", body).strip().rstrip(";").strip()
        if not compact or compact.upper() == "NULL":
            hits.append((start_ln, end_ln))
    return hits


SQL_HANDLER_DELIM_RE = re.compile(r"^(?:END\s+(?:IF|LOOP|CASE)|ELSE|BEGIN|END)$", re.IGNORECASE)


def find_sql_silent_fallbacks(raw_lines: Sequence[str], code_only: Sequence[str]) -> List[Tuple[int, int]]:
    """Detect broad SQL catch handlers silently returning a literal fallback without logging/raising."""
    hits: List[Tuple[int, int]] = []
    for start_ln, end_ln, body in _iter_sql_broad_handlers(code_only):
        stmts = [
            s.strip()
            for s in re.split(r"[;\n]+", body)
            if s.strip() and not SQL_HANDLER_DELIM_RE.match(s.strip())
        ]
        if not stmts or len(stmts) > 3 or SQL_LOG_OR_RAISE_RE.search(body):
            continue
        raw_span = "\n".join(
            raw_lines[ln - 1]
            for ln in range(start_ln, min(end_ln, len(raw_lines)) + 1)
            if code_only[ln - 1].strip()
        )
        if SQL_LITERAL_RETURN_RE.search(raw_span):
            hits.append((start_ln, end_ln))
    return hits


def _find_dollar_routine_end(raw_lines: Sequence[str], start_idx: int) -> Optional[int]:
    n = len(raw_lines)
    for j in range(start_idx, min(n, start_idx + 12)):
        for dm in SQL_DOLLAR_TAG_RE.finditer(raw_lines[j]):
            cand = dm.group(0)
            if raw_lines[j].find(cand, dm.end()) == -1:
                for k in range(j + 1, n):
                    if cand in raw_lines[k]:
                        return k + 1
                return None
    return None


def _find_sql_routine_end(raw_lines: Sequence[str], code_only: Sequence[str], start_idx: int) -> Optional[int]:
    """Find exclusive end index of a SQL routine body (dollar-quoted, BEGIN..END, or T-SQL GO batch)."""
    dollar_end = _find_dollar_routine_end(raw_lines, start_idx)
    if dollar_end is not None:
        return dollar_end
    depth = 0
    started = False
    for j in range(start_idx, len(code_only)):
        line = code_only[j]
        if j > start_idx and SQL_GO_LINE_RE.match(line):
            return j
        if j > start_idx and not started and SQL_ROUTINE_START_RE.match(line):
            return None
        begins = len(re.findall(r"\bBEGIN\b(?!\s+(?:TRY|CATCH|TRAN|TRANSACTION)\b)", line, re.IGNORECASE))
        ends = len(re.findall(r"\bEND\b(?!\s+(?:IF|LOOP|CASE|TRY|CATCH)\b)", line, re.IGNORECASE))
        started = started or bool(begins)
        depth += begins - ends
        if started and depth <= 0:
            return j + 1
    return None


def find_sql_routines(raw_lines: Sequence[str], code_only: Sequence[str]) -> List[Tuple[str, int, int, int, int]]:
    """Return [(name, start_ln, end_ln, non_blank_lines, branches)] for SQL functions/procedures/triggers."""
    n = len(code_only)
    routines: List[Tuple[str, int, int, int, int]] = []
    i = 0
    while i < n:
        m = SQL_ROUTINE_START_RE.match(code_only[i])
        if not m:
            i += 1
            continue
        end_excl = _find_sql_routine_end(raw_lines, code_only, i)
        if end_excl is None:
            i += 1
            continue
        slice_lines = code_only[i:end_excl]
        non_blank = sum(1 for ln in slice_lines if ln.strip())
        branches = sum(len(SQL_BRANCH_RE.findall(ln)) for ln in slice_lines)
        routines.append((m.group(1).strip('"`[]'), i + 1, end_excl, non_blank, branches))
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
    """Return contiguous pure single-line SQL comment groups (`--` or MySQL leading `#`)."""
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
