"""Validate M1 metadata using the bundled schema and its cross-field invariants."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit


CASE_SCHEMA = json.loads(Path(__file__).with_name("case.schema.json").read_text(encoding="utf-8"))
JSON_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "null": type(None)}
TEST_DIRS = {"test", "tests", "testing", "__tests__", "spec", "specs"}
TEST_FILENAME = re.compile(r"(?:^test[_.-]|[_.-](?:test|spec)\.|^(?:test|spec)\.)", re.I)
PRIVATE_TEXT = re.compile(
    r"(?:/(?:Users|home)/[^/\s]+/|/private/(?:tmp|var)/|[A-Za-z]:\\Users\\|"
    r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b|[\x00-\x1f\x7f]|"
    r"\b(?:gh[opusr]_|github_pat_|sk-)[A-Za-z0-9_-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)


def _matches(value: Any, rule: dict, field: str) -> bool:
    try:
        _check(value, rule, field)
    except ValueError:
        return False
    return True


def _check(value: Any, rule: dict, field: str) -> None:
    """The JSON Schema keywords used by case.schema.json; follow local references only."""
    if "$ref" in rule:
        definition = rule["$ref"].removeprefix("#/$defs/")
        _check(value, CASE_SCHEMA["$defs"][definition], field)
    if "type" in rule and type(value) is not JSON_TYPES[rule["type"]]:
        raise ValueError(f"{field}: expected {rule['type']}")
    if ("const" in rule and value != rule["const"]) or ("enum" in rule and value not in rule["enum"]):
        raise ValueError(f"{field}: value outside schema")
    if "not" in rule and _matches(value, rule["not"], field):
        raise ValueError(f"{field}: incompatible value for case kind")
    if "pattern" in rule and re.search(rule["pattern"], value, flags=re.ASCII) is None:
        raise ValueError(f"{field}: invalid format")
    if "minimum" in rule and value < rule["minimum"]:
        raise ValueError(f"{field}: below minimum")
    if "minItems" in rule and len(value) < rule["minItems"]:
        raise ValueError(f"{field}: too few entries")
    if "maxItems" in rule and len(value) > rule["maxItems"]:
        raise ValueError(f"{field}: too many entries")
    if rule.get("uniqueItems") and any(entry in value[:i] for i, entry in enumerate(value)):
        raise ValueError(f"{field}: duplicate entries")
    if "items" in rule:
        prefix = rule.get("prefixItems", [])
        for i, entry in enumerate(value):
            item_rule = prefix[i] if i < len(prefix) else rule["items"]
            _check(entry, item_rule, f"{field}[{i}]")
    if "properties" in rule:
        missing = set(rule.get("required", ())) - value.keys()
        if missing:
            raise ValueError(f"{field}: missing {', '.join(sorted(missing))}")
        properties = rule["properties"]
        if rule.get("additionalProperties") is False and value.keys() - properties.keys():
            raise ValueError(f"{field}: unknown field")
        for name, field_rule in properties.items():
            if name in value:
                _check(value[name], field_rule, f"{field}.{name}")
    if "if" in rule:
        branch = "then" if _matches(value, rule["if"], field) else "else"
        _check(value, rule[branch], field)
    if isinstance(value, str) and PRIVATE_TEXT.search(value):
        raise ValueError(f"{field}: contains private or non-printable text")


def _test_path(path: str) -> bool:
    parts = path.split("/")
    return any(part in TEST_DIRS for part in parts[:-1]) or bool(TEST_FILENAME.search(parts[-1]))


def _portable_command(argv: list[str], language: str) -> None:
    executable, *args = argv
    if (language == "Python") != (executable == "python"):
        raise ValueError("test command interpreter must match language")
    for arg in args:
        if re.search(r"(?:^|[= ])(?:[/\\]|~[/\\]|[A-Za-z]:[/\\])|(?:^|[/\\= ])\.\.(?:[/\\]|$)", arg):
            raise ValueError("test command contains an absolute or escaping path")
        if arg in {"|", "||", "&&", ";"} or "://" in arg:
            raise ValueError("test command must use local argv")
    if executable == "python":
        if args[:1] == ["-B"]:
            args = args[1:]
        if args[:2] in (["-m", "unittest"], ["-m", "pytest"], ["-m", "doctest"]):
            return
        if args and _test_path(args[0]) and args[0].endswith(".py"):
            return
        raise ValueError("expected upstream Python test command")
    if any(arg.startswith(("-p", "-e", "--eval", "--print")) for arg in args):
        raise ValueError("inline Node commands are ineligible")
    if "--test" not in args and not any(_test_path(arg) for arg in args if not arg.startswith("-")):
        raise ValueError("expected upstream Node test command")


def _check_overlay(case: dict) -> None:
    paths = case["test_paths"]
    occupied = {path.casefold() for path in paths}
    if len(occupied) != len(paths) or not all(_test_path(path) for path in paths):
        raise ValueError("overlay requires distinct upstream test paths")
    extracted = set()
    for part in case.get("test_slices", []):
        source, dest = part["source"], part["destination"]
        if source not in paths or source in extracted:
            raise ValueError("each slice source must uniquely identify a listed test path")
        if dest.casefold() in occupied or not _test_path(dest):
            raise ValueError("slice destination must be a distinct test path")
        extracted.add(source)
        occupied.add(dest.casefold())
        previous_end = 0
        for start, end in part["ranges"]:
            if start <= previous_end or end < start:
                raise ValueError("slice ranges must be ascending and disjoint")
            previous_end = end


def validate_case(case: dict) -> None:
    """Raise ValueError before acting on an incomplete or inconsistent manifest."""
    _check(case, CASE_SCHEMA, "case")
    repo = case["repo_url"]
    if repo.rsplit("/", 1)[1] in {".", ".."} or repo.endswith(".git"):
        raise ValueError("repo_url must identify the canonical upstream repository")
    if not case["pr_or_issue_url"].startswith(repo + "/pull/"):
        raise ValueError("introducing PR must belong to repo_url")
    ci = urlsplit(case["ci"]["url"])
    if ci.username or ci.password or not ci.hostname:
        raise ValueError("CI receipt must be a public check URL")
    if ci.hostname == "github.com" and not ci.path.startswith(urlsplit(repo).path + "/"):
        raise ValueError("GitHub CI receipt must belong to repo_url")
    if case["parent_sha"] == case["buggy_sha"]:
        raise ValueError("parent and landed revision must differ")
    _portable_command(case["base_test_cmd"], case["language"])
    if case["kind"] == "buggy":
        if not case["fix_url"].startswith(repo + "/pull/") or case["fix_url"] == case["pr_or_issue_url"]:
            raise ValueError("fix PR must be distinct and belong to repo_url")
        if case["fix_sha"] in {case["parent_sha"], case["buggy_sha"]}:
            raise ValueError("fix revision must be distinct")
        _check_overlay(case)
        if any(site["start"] > site["end"] for site in case["causal_sites"]):
            raise ValueError("causal source line range is inverted")
        _portable_command(case["regression_test_cmd"], case["language"])
        if case["regression_pass"] == case["regression_fail"]:
            raise ValueError("red and green signatures must differ")
    for key in ("base_pass", "regression_pass", "regression_fail"):
        if case[key] is None:
            continue
        try:
            pattern = re.compile(case[key])
        except re.error as exc:
            raise ValueError(f"{key}: invalid regular expression") from exc
        if pattern.search(""):
            raise ValueError(f"{key}: signature matches empty output")
