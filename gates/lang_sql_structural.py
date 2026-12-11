#!/usr/bin/env python3
"""SQL Layer-2 structural helpers (silent fallbacks, routines, duplicate blocks, commented code).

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

from gates import lang_sql as _sql  # noqa: E402


SQL_LOG_OR_RAISE_RE = re.compile(
    r"\b(?:RAISE\b|THROW\b|RAISERROR\b|SIGNAL\b|PERFORM\b|INSERT\s+INTO\b|CALL\b|EXEC(?:UTE)?\b)",
    re.IGNORECASE,
)
SQL_NON_STRING_LITERAL_RETURN_RE = re.compile(
    r"\bRETURN\s+(?:NULL|FALSE|TRUE|-?\d+(?:\.\d+)?)(?:\s*;|\s*(?:$|\bEND\b))",
    re.IGNORECASE | re.MULTILINE,
)
SQL_CODE_STRING_RETURN_RE = re.compile(
    r"\bRETURN\s+'[ ]*'(?:::\w+)?(?:\s*;|\s*(?:$|\bEND\b))", re.IGNORECASE | re.MULTILINE
)
SQL_LITERAL_RETURN_RE = re.compile(
    r"\bRETURN\s+(?:NULL|FALSE|TRUE|-?\d+(?:\.\d+)?|''|'\{\}'(?:::\w+)?|'\[\]'(?:::\w+)?)(?:\s*;|\s*(?:$|\bEND\b))",
    re.IGNORECASE | re.MULTILINE,
)
SQL_ROUTINE_START_RE = re.compile(
    r"^\s*(?:CREATE\s+(?:OR\s+(?:REPLACE|ALTER)\s+)?|ALTER\s+)"
    r"(?:FUNCTION|PROCEDURE|PROC|TRIGGER|PACKAGE\s+BODY)\s+"
    r"((?:[A-Za-z_][\w$]*|\"[^\"]*\"|`[^`]*`|\[[^\]]*\])(?:\.(?:[A-Za-z_][\w$]*|\"[^\"]*\"|`[^`]*`|\[[^\]]*\]))*)",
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
    span_lines = list(comment_stripped[start_ln - 1 : min(end_ln, len(comment_stripped))])
    joined = "\n".join(span_lines)
    marker = _sql.SQL_WHEN_OTHERS_RE if dialect == "WHEN OTHERS" else (
        _sql.SQL_TSQL_CATCH_TOKEN_RE if dialect == "BEGIN CATCH" else _sql.SQL_MYSQL_HANDLER_START_RE
    )
    mm = marker.search(joined)
    if mm:
        joined = joined[mm.end() :]
    return bool(SQL_LITERAL_RETURN_RE.search(joined))


def find_sql_silent_fallbacks(
    raw_lines: Sequence[str], code_only: Sequence[str]
) -> List[Tuple[int, int, str]]:
    """Detect broad SQL catch handlers silently returning a literal fallback; returns [(start, end, dialect)]."""
    comment_stripped = _sql.strip_sql_comments(raw_lines)
    hits: List[Tuple[int, int, str]] = []
    for start_ln, end_ln, dialect, body in _sql.iter_sql_broad_handlers(code_only):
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
        for dm in _sql.SQL_DOLLAR_TAG_RE.finditer(line):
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


def _step_routine_line_tokens(line: str, state: Dict[str, int | bool]) -> bool:
    """Update begin/case depths for one line; return True if routine closed on this line."""
    for tm in SQL_ROUTINE_BLOCK_TOKEN_RE.finditer(line):
        tok = re.sub(r"\s+", " ", tm.group(0).upper())
        if tok == "BEGIN":
            state["begin"] = int(state["begin"]) + 1
            state["started"] = True
        elif tok == "CASE":
            state["case"] = int(state["case"]) + 1
        elif tok == "END CASE":
            state["case"] = max(0, int(state["case"]) - 1)
        elif tok == "END":
            if int(state["case"]) > 0:
                state["case"] = int(state["case"]) - 1
            elif state["started"]:
                state["begin"] = int(state["begin"]) - 1
                if int(state["begin"]) <= 0:
                    return True
    return False


def _find_sql_routine_end(code_only: Sequence[str], start_idx: int) -> Optional[int]:
    """Find exclusive end index of a SQL routine body (dollar-quoted, BEGIN..END, or T-SQL GO batch)."""
    dollar_end = _find_dollar_routine_end(code_only, start_idx)
    if dollar_end is not None:
        return dollar_end
    state: Dict[str, int | bool] = {"begin": 0, "case": 0, "started": False}
    is_alter = bool(re.match(r"^\s*ALTER\b", code_only[start_idx], re.IGNORECASE))
    for j in range(start_idx, len(code_only)):
        line = code_only[j]
        if j > start_idx and SQL_GO_LINE_RE.match(line):
            return j
        if j > start_idx and not state["started"] and SQL_ROUTINE_START_RE.match(line):
            return None
        if _step_routine_line_tokens(line, state):
            return j + 1
        if is_alter and not state["started"] and ";" in line:
            return None
    return None


def _normalize_sql_routine_name(raw_name: str) -> str:
    return ".".join(seg.strip('"`[]') for seg in raw_name.split("."))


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
        end_excl = _find_sql_routine_end(code_only, i)
        if end_excl is None:
            i += 1
            continue
        raw_m = SQL_ROUTINE_START_RE.match(raw_lines[i]) if i < len(raw_lines) else None
        raw_name = raw_m.group(1) if raw_m else m.group(1)
        slice_lines = code_only[i:end_excl]
        non_blank = sum(1 for ln in slice_lines if ln.strip())
        branches = sum(len(SQL_BRANCH_RE.findall(ln)) for ln in slice_lines)
        routines.append((_normalize_sql_routine_name(raw_name), i + 1, end_excl, non_blank, branches))
        i = max(end_excl, i + 1)
    return routines


def extract_sql_blocks(rel_path: str, source: str, *, min_lines: int) -> List[Dict[str, Any]]:
    """Extract normalized logic windows from SQL routine bodies for duplicate-block checks."""
    raw_lines = source.splitlines()
    code_only, _ = _sql.scan_sql_lines(raw_lines)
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
    code_only, comments = _sql.scan_sql_lines(source.splitlines())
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
