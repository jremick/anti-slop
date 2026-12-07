#!/usr/bin/env python3
"""C# lexical scanner, attribute iterator, and brace-span helpers.

Zero third-party dependencies (Python 3.11+ stdlib only).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple


_ATTR_OPEN_PREV_CHARS = frozenset({"", "]", "{", "}", ";", "(", ","})


def _count_char(line: str, pos: int, ch: str) -> int:
    end = pos
    while end < len(line) and line[end] == ch:
        end += 1
    return end - pos


def _emit(chars: List[str], text: str, preserve_strings: bool) -> None:
    if preserve_strings:
        chars.append(text)


def _step_inner_quote(line: str, i: int, state: Dict[str, Any], chars: List[str], preserve_strings: bool) -> int:
    if state["inner_verbatim"]:
        if line[i : i + 2] == '""':
            _emit(chars, '""', preserve_strings)
            return i + 2
        if line[i] == '"':
            state["inner_q"] = ""
            state["inner_verbatim"] = False
            chars.append('"')
            return i + 1
    else:
        if line[i] == "\\" and i + 1 < len(line):
            _emit(chars, line[i : i + 2], preserve_strings)
            return i + 2
        if line[i] == state["inner_q"]:
            q = state["inner_q"]
            state["inner_q"] = ""
            chars.append(q)
            return i + 1
    _emit(chars, line[i], preserve_strings)
    return i + 1


def _step_interp_fmt(line: str, i: int, state: Dict[str, Any], chars: List[str], preserve_strings: bool) -> int:
    if line[i : i + 2] == "}}":
        _emit(chars, "}}", preserve_strings)
        return i + 2
    if not state["in_verbatim"] and line[i] == "\\" and i + 1 < len(line):
        _emit(chars, line[i : i + 2], preserve_strings)
        return i + 2
    if line[i] == "}":
        state["in_interp_fmt"] = False
        state["interp_braces"] = 0
        state["interp_parens"] = 0
        chars.append("}" if preserve_strings else ' "')
        return i + 1
    _emit(chars, line[i], preserve_strings)
    return i + 1


def _is_interp_format_colon(line: str, i: int, state: Dict[str, Any]) -> bool:
    if line[i] != ":" or state["interp_braces"] != 1 or state["interp_parens"] != 0:
        return False
    return line[i : i + 2] != "::" and (i == 0 or line[i - 1] != ":")


def _step_interp_delim(line: str, i: int, state: Dict[str, Any], chars: List[str], preserve_strings: bool) -> int:
    ch = line[i]
    if ch in "([":
        state["interp_parens"] += 1
    elif ch in ")]" and state["interp_parens"] > 0:
        state["interp_parens"] -= 1
    elif ch == "{":
        state["interp_braces"] += 1
    elif ch == "}":
        state["interp_braces"] -= 1
        if state["interp_braces"] == 0:
            state["interp_parens"] = 0
            chars.append("}" if preserve_strings else ' "')
            return i + 1
    elif _is_interp_format_colon(line, i, state):
        state["in_interp_fmt"] = True
        _emit(chars, ":", preserve_strings)
        return i + 1
    chars.append(ch)
    return i + 1


def _step_interp_expr(
    line: str, i: int, lineno: int, state: Dict[str, Any], chars: List[str],
    block_buf: List[str], comments: List[Tuple[int, str]], preserve_strings: bool,
) -> int:
    """Advance inside a `{...}` interpolation hole (preserving executable code while masking strings/formats)."""
    if state["in_interp_fmt"]:
        return _step_interp_fmt(line, i, state, chars, preserve_strings)
    if state["inner_q"]:
        return _step_inner_quote(line, i, state, chars, preserve_strings)
    if line[i : i + 2] == "//":
        comments.append((lineno, line[i + 2 :]))
        return len(line)
    if line[i : i + 2] == "/*":
        state["in_block"] = True
        block_buf.clear()
        chars.append(" ")
        return i + 2
    if line[i : i + 2] == '@"':
        state["inner_q"] = '"'
        state["inner_verbatim"] = True
        chars.append('@"' if preserve_strings else '"')
        return i + 2
    if line[i] in ('"', "'"):
        state["inner_q"] = line[i]
        state["inner_verbatim"] = False
        chars.append(line[i])
        return i + 1
    return _step_interp_delim(line, i, state, chars, preserve_strings)


def _step_interp_string(
    line: str, i: int, lineno: int, state: Dict[str, Any], chars: List[str],
    block_buf: List[str], comments: List[Tuple[int, str]],
    preserve_strings: bool, *, is_verbatim: bool,
) -> int:
    is_interp = state["verbatim_interp"] if is_verbatim else True
    if is_interp:
        if state["interp_braces"] > 0:
            return _step_interp_expr(line, i, lineno, state, chars, block_buf, comments, preserve_strings)
        if line[i : i + 2] in ("{{", "}}"):
            _emit(chars, line[i : i + 2], preserve_strings)
            return i + 2
        if line[i] == "{":
            state["interp_braces"] = 1
            chars.append("{" if preserve_strings else '" ')
            return i + 1
    return _step_string_body(line, i, state, chars, preserve_strings, is_verbatim=is_verbatim)


def _step_string_body(
    line: str, i: int, state: Dict[str, Any], chars: List[str],
    preserve_strings: bool, *, is_verbatim: bool,
) -> int:
    if is_verbatim and line[i : i + 2] == '""':
        _emit(chars, '""', preserve_strings)
        return i + 2
    if not is_verbatim and line[i] == "\\" and i + 1 < len(line):
        _emit(chars, line[i : i + 2], preserve_strings)
        return i + 2
    if line[i] == '"':
        if is_verbatim:
            state["in_verbatim"] = False
            state["verbatim_interp"] = False
        else:
            state["in_interp_str"] = False
        chars.append('"')
        return i + 1
    _emit(chars, line[i], preserve_strings)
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
            if preserve_strings or not (state["in_verbatim"] or state["in_interp_str"]):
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
        _emit(chars, line[i : i + step], preserve_strings)
        return i + step
    return _step_interp_string(
        line, i, lineno, state, chars, block_buf, comments,
        preserve_strings, is_verbatim=not state["in_interp_str"],
    )


def _open_cs_dollar_string(
    line: str, i: int, state: Dict[str, Any], chars: List[str], preserve_strings: bool
) -> Tuple[int, str]:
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


def _open_cs_string_token(
    line: str, i: int, state: Dict[str, Any], chars: List[str], preserve_strings: bool
) -> Tuple[int, str]:
    if line[i : i + 2] == '@"' or line[i : i + 3] in ('$@"', '@$"'):
        is_vi = line[i : i + 3] in ('$@"', '@$"')
        state["in_verbatim"] = True
        state["verbatim_interp"] = is_vi
        tok = line[i : i + (3 if is_vi else 2)]
        chars.append(tok if preserve_strings else '"')
        return i + len(tok), ""
    if line[i] == "$":
        return _open_cs_dollar_string(line, i, state, chars, preserve_strings)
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


def _open_cs_token(
    line: str, i: int, lineno: int, state: Dict[str, Any],
    chars: List[str], block_buf: List[str], comments: List[Tuple[int, str]],
    preserve_strings: bool,
) -> Tuple[int, str]:
    if line[i : i + 2] == "//":
        comments.append((lineno, line[i + 2 :]))
        return len(line), ""
    if line[i : i + 2] == "/*":
        state["in_block"] = True
        block_buf.clear()
        chars.append(" ")
        return i + 2, ""
    return _open_cs_string_token(line, i, state, chars, preserve_strings)


def _step_simple_quote(
    line: str, i: int, quote_char: str, chars: List[str], preserve_strings: bool
) -> Tuple[int, str]:
    if line[i] == "\\" and i + 1 < len(line):
        _emit(chars, line[i : i + 2], preserve_strings)
        return i + 2, quote_char
    if line[i] == quote_char:
        chars.append(quote_char)
        return i + 1, ""
    _emit(chars, line[i], preserve_strings)
    return i + 1, quote_char


def _finish_cs_line(
    lineno: int, state: Dict[str, Any], block_buf: List[str], comments: List[Tuple[int, str]]
) -> None:
    if state["in_block"] and block_buf:
        comments.append((lineno, "".join(block_buf)))
    if state["inner_q"] and not state["inner_verbatim"]:
        state["inner_q"] = ""
    if state["in_interp_str"] and state["interp_braces"] == 0:
        state["in_interp_str"] = False
        state["inner_q"] = ""
        state["inner_verbatim"] = False
        state["interp_parens"] = 0
        state["in_interp_fmt"] = False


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
    _finish_cs_line(lineno, state, block_buf, comments)
    return "".join(chars)


def scan_cs_lines(
    lines: Sequence[str], *, preserve_strings: bool = False
) -> Tuple[List[str], List[Tuple[int, str]]]:
    """Stateful C# scanner returning (code_only_lines, [(1-based lineno, comment_body)])."""
    state: Dict[str, Any] = {
        "in_block": False, "in_verbatim": False, "verbatim_interp": False,
        "in_interp_str": False, "raw_quotes": 0, "interp_braces": 0,
        "interp_parens": 0, "in_interp_fmt": False,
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
) -> List[Tuple[int, int, str, str, int, int, int]]:
    """Return [(start_ln, end_ln, attr_code, attr_raw, list_s, list_e, list_e_col)] for C# `[...]` attributes."""
    code_joined = "\n".join(code_only)
    raw_joined = "\n".join(comment_stripped)
    if len(code_only) != len(comment_stripped):
        return []
    line_starts_raw: List[int] = [0]
    for ln in comment_stripped:
        line_starts_raw.append(line_starts_raw[-1] + len(ln) + 1)

    attrs: List[Tuple[int, int, str, str, int, int, int]] = []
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
            list_s = code_joined.count("\n", 0, i) + 1
            list_e = code_joined.count("\n", 0, end_pos) + 1
            list_e_col = end_pos - code_joined.rfind("\n", 0, end_pos) - 1
            raw_list = raw_joined[line_starts_raw[list_s - 1] : line_starts_raw[list_e] - 1]
            for seg_s, seg_e in _split_top_level_commas(inner_code):
                piece = inner_code[seg_s:seg_e].strip()
                if not piece:
                    continue
                abs_s = i + 1 + seg_s + (len(inner_code[seg_s:seg_e]) - len(inner_code[seg_s:seg_e].lstrip()))
                abs_e = i + 1 + seg_e - (len(inner_code[seg_s:seg_e]) - len(inner_code[seg_s:seg_e].rstrip()))
                s_ln = code_joined.count("\n", 0, abs_s) + 1
                e_ln = code_joined.count("\n", 0, max(abs_s, abs_e - 1)) + 1
                raw_piece = raw_joined[line_starts_raw[s_ln - 1] : line_starts_raw[e_ln] - 1]
                attrs.append((s_ln, e_ln, piece, raw_piece if s_ln == e_ln else raw_list, list_s, list_e, list_e_col))
            prev_non_ws = "]"
            i = end_pos + 1
            continue
        if not ch.isspace():
            prev_non_ws = ch
        i += 1
    return attrs


def _find_open_brace(code_only: Sequence[str], start_idx: int, start_col: int) -> Optional[Tuple[int, int]]:
    brace_pos = code_only[start_idx].find("{", start_col)
    if brace_pos != -1:
        return None if code_only[start_idx][start_col:brace_pos].strip() else (start_idx, brace_pos)
    for open_idx in range(start_idx + 1, len(code_only)):
        brace_pos = code_only[open_idx].find("{")
        if brace_pos != -1:
            return None if code_only[open_idx][:brace_pos].strip() else (open_idx, brace_pos)
        if code_only[open_idx].strip():
            return None
    return None


def extract_brace_span(
    code_only: Sequence[str], start_idx: int, start_col: int = 0
) -> Optional[Tuple[int, int, int, int, List[str]]]:
    """Find `{ ... }` at/after `(start_idx, start_col)`; return `(open_idx, open_col, close_idx, close_col, body_lines)`."""
    opened = _find_open_brace(code_only, start_idx, start_col)
    if opened is None:
        return None
    open_idx, brace_pos = opened
    depth = 1
    body: List[str] = []
    for j in range(open_idx, len(code_only)):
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
    return None if span is None else (span[0], span[2] + 1, span[4])
