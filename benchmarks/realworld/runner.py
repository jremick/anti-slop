#!/usr/bin/env python3
"""Fetch pinned public inputs, then replay and score them in disposable checkouts."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
from benchmarks.realworld.detectors import green_match, invoke_test, measure
from benchmarks.realworld.environments import configure_checkout, prepare_environment, test_environment, upstream_tags
from benchmarks.realworld.schema import validate_case


class ReplayError(ValueError):
    """A portable diagnostic safe to include in a result."""


def external_cache(path):
    cache = Path(path).resolve()
    if cache == ROOT or cache.is_relative_to(ROOT):
        raise ValueError("Choose a cache outside the anti-slop checkout")
    return cache


def cases_from(directory):
    cases, seen = [], set()
    for path in sorted(directory.glob("*.json")):
        case = json.loads(path.read_text())
        validate_case(case)
        if case["id"] != path.stem or any(k in seen for k in (
                case["id"], case["pr_or_issue_url"], (case["repo_url"], case["buggy_sha"]))):
            raise ValueError(f"{path.name}: duplicate PR, revision or mismatched filename")
        seen.update((case["id"], case["pr_or_issue_url"], (case["repo_url"], case["buggy_sha"])))
        cases.append(case)
    if not cases:
        raise ValueError("No case manifests found")
    return cases


def git(*args, cwd):
    env = {"PATH": os.defpath, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    proc = subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, *args], cwd=cwd,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=240)
    if proc.returncode:
        raise ReplayError(f"Git {args[0]} failed (exit {proc.returncode})")
    return proc.stdout


def scored_revision(root):
    inputs = ("VERSION", "gates", "benchmarks/__init__.py", ":(glob)benchmarks/realworld/*.py",
              "benchmarks/realworld/cases", "benchmarks/realworld/environments",
              "benchmarks/realworld/ci-workflows.json")
    if git("status", "--porcelain", "--untracked-files=all", "--", *inputs, cwd=root):
        raise ReplayError("Cannot pin a replay with uncommitted changes to its engine or inputs")
    return git("rev-parse", "HEAD", cwd=root).decode().strip()


def mirror_path(cache, case):
    owner, name = case["repo_url"].split("/")[-2:]
    return cache / "git" / owner / (name + ".git")


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".m1-report-", delete=False) as out:
        temp = Path(out.name)
        try:
            json.dump(value, out, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
            out.write("\n")
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    temp.replace(path)


def ci_path(cache, case):
    key = hashlib.sha256(case["ci"]["url"].encode()).hexdigest()
    return cache / "ci" / (key + ".json")


def github_json(endpoint):
    req = Request("https://api.github.com/repos/" + endpoint,
                  headers={"Accept":"application/vnd.github+json","User-Agent":"anti-slop-m1-replay"})
    with urlopen(req, timeout=30) as response:
        return json.load(response)


def pr_proofs(case, cache, *, fetch=False):
    proofs = []
    for url, sha in [(case["pr_or_issue_url"], case["buggy_sha"]), (case["fix_url"], case["fix_sha"])]:
        if not url:
            continue
        slug = "/".join(case["repo_url"].split("/")[-2:])
        number = url.split("/")[-1]
        path = cache / "pulls" / slug / (number + ".json")
        proof = json.loads(path.read_text()) if path.is_file() else {}
        alternate = sha == case["buggy_sha"] and case["ci"]["sha"] != sha
        if fetch and (not proof or (alternate and "head_sha" not in proof)):
            pr = github_json(f"{slug}/pulls/{number}")
            proof = {key: pr[key] for key in ("html_url", "merged_at", "merge_commit_sha")}
            if alternate:
                proof["head_sha"] = pr["head"]["sha"]
        if not proof.get("merged_at") or proof.get("html_url") != url or proof.get("merge_commit_sha") != sha:
            raise ReplayError("Candidate or fix revision does not match its upstream merged PR")
        if alternate and proof.get("head_sha") != case["ci"]["sha"]:
            raise ReplayError("Alternate CI SHA must be the introducing PR's exact head")
        if fetch:
            save_json(path, proof)
        proofs.append(proof)
    return proofs


def check_ci(case, proof):
    if (proof.get("conclusion") != "success" or proof.get("head_sha") != case["ci"]["sha"]
            or proof.get("html_url") != case["ci"]["url"] or proof.get("name") != case["ci"]["name"]
            or proof.get("workflow_url") != case["ci"]["url"].partition("/job/")[0]
            or proof.get("workflow_conclusion") != "success"
            or proof.get("workflow_head_sha") != case["ci"]["sha"]):
        raise ReplayError("Historical CI result, URL or SHA does not match the case")
    return proof


def fetch_ci(case, cache):
    path = ci_path(cache, case)
    if path.is_file():
        check_ci(case, json.loads(path.read_text()))
        return
    url = case["ci"]["url"]
    slug = "/".join(case["repo_url"].split("/")[-2:])
    match = re.fullmatch(re.escape(case["repo_url"]) + r"/actions/runs/(\d+)(?:/job/(\d+))?", url)
    if not match:
        raise ReplayError("Unsupported public CI receipt URL")
    run, job = match.groups()
    workflow = github_json(f"{slug}/actions/runs/{run}")
    data = github_json(f"{slug}/actions/jobs/{job}") if job else workflow
    fields = ("id", "name", "head_sha", "html_url", "conclusion")
    proof = {key: data[key] for key in fields}
    proof.update(workflow_url=workflow["html_url"], workflow_head_sha=workflow["head_sha"],
                 workflow_conclusion=workflow["conclusion"])
    save_json(path, check_ci(case, proof))


def prepare(cases, cache):
    cache.mkdir(parents=True, exist_ok=True)
    for case in cases:
        mirror = mirror_path(cache, case)
        if not mirror.is_dir():
            mirror.parent.mkdir(parents=True, exist_ok=True)
            git("init", "--bare", "-q", str(mirror), cwd=cache)
        pins = {case["parent_sha"], case["buggy_sha"], case["ci"]["sha"]}
        if case["fix_sha"]:
            pins.add(case["fix_sha"])
        for sha in sorted(pins):
            try:
                git("cat-file", "-e", sha + "^{commit}", cwd=mirror)
            except ReplayError:
                git("fetch", "--no-tags", case["repo_url"], sha, cwd=mirror)
            git("update-ref", "refs/corpus/" + sha, sha, cwd=mirror)
        for tag, expected in upstream_tags(case["environment"]).items():
            ref = "refs/tags/" + tag
            try:
                actual = git("rev-parse", "--verify", ref, cwd=mirror).decode().strip()
            except ReplayError:
                git("fetch", "--no-tags", case["repo_url"], ref, cwd=mirror)
                actual = git("rev-parse", "FETCH_HEAD", cwd=mirror).decode().strip()
            if actual != expected:
                raise ReplayError("Upstream build tag differs from the pinned Git object")
            git("update-ref", ref, expected, cwd=mirror)
        fetch_ci(case, cache)
        pr_proofs(case, cache, fetch=True)
    for name in sorted({c["environment"] for c in cases}):
        prepare_environment(name, cache)


@contextmanager
def checkout(mirror, sha, cache, profile):
    with tempfile.TemporaryDirectory(dir=cache, prefix="m1-replay-") as folder:
        work = Path(folder).resolve()
        source = work / "source"
        git("clone", "--quiet", "--shared", "--no-tags", "--no-checkout", str(mirror), str(source), cwd=work)
        for tag, expected in upstream_tags(profile).items():
            ref = "refs/tags/" + tag
            if git("rev-parse", "--verify", ref, cwd=mirror).decode().strip() != expected:
                raise ReplayError("Missing or changed upstream version tag")
            git("update-ref", ref, expected, cwd=source)
        git("checkout", "--quiet", "--detach", sha, cwd=source)
        home = work / "home"
        home.mkdir()
        env = test_environment(profile, cache, home)
        if "NODE_PATH" in env:
            modules = source / "node_modules"
            if modules.exists() or modules.is_symlink():
                raise ReplayError("Upstream checkout already contains node_modules")
            modules.symlink_to(Path(env["NODE_PATH"]), target_is_directory=True)
        configure_checkout(profile, source, env)
        yield source, env


def test_blobs(case, mirror):
    blobs = {}
    for path in case["test_paths"]:
        item = git("ls-tree", case["fix_sha"], "--", path, cwd=mirror).decode().rstrip("\n")
        fields, _, name = item.partition("\t")
        mode, kind, blob = fields.split() if len(fields.split()) == 3 else ("", "", "")
        if name != path or mode not in {"100644", "100755"} or kind != "blob":
            raise ReplayError("Overlay requires a regular upstream test file")
        blobs[path] = blob
    return blobs


def transplant(source, mirror, blobs, slices, *, fixed=False):
    subsets = {s["source"]: s for s in slices}
    hashes = {}
    for path, blob in blobs.items():
        spec = subsets.get(path)
        dest = source / (spec["destination"] if spec else path)
        if dest.resolve() != dest or not dest.is_relative_to(source):
            raise ReplayError("Test overlay would follow a symlink or leave the checkout")
        data = git("cat-file", "blob", blob, cwd=mirror)
        if spec:
            if dest.exists():
                raise ReplayError("Extracted test would overwrite a pre-existing file")
            lines = data.splitlines(keepends=True)
            if spec["ranges"][-1][1] > len(lines):
                raise ReplayError("Test slice extends beyond the fixed upstream blob")
            data = b"".join(line for first,last in spec["ranges"] for line in lines[first-1:last])
        if fixed and spec is None:
            if dest.read_bytes() != data:
                raise ReplayError("Native fixed test differs from the pinned test blob")
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        hashes[str(dest.relative_to(source))] = hashlib.sha256(data).hexdigest()
    return hashes


def summary_lines(output):
    """Preserve test counts and secondary errors without stack paths or timing noise."""
    pattern = (r"^(?:# (?:tests|pass|fail|cancelled|skipped|todo) \d+$|"
               r"(?:OK|FAILED)(?: \([\w=, ]+\))?$|Ran \d+ tests?(?= in )|"
               r"Assertions:\s+\d+ (?:failed|passed), \d+ total$|"
               r"\d+ (?:passed|failed|skipped|errors?|warnings?|xfailed|xpassed)"
               r"(?:, \d+ [a-z]+)*(?= in [\d.]+s))")
    return [m.group(0).strip() for m in re.finditer(pattern, output, re.MULTILINE)]


def test_step(phase, source, argv, env, pattern, expect):
    start = time.monotonic()
    code, output = invoke_test(source, argv, env)
    output = re.sub(r"\x1b\[[0-9;]*m", "", output)
    match = green_match(output, pattern) if expect == 0 else re.search(pattern, output, re.MULTILINE)
    # A process-start, collection or loader failure cannot supply a behavioral red.
    infra = re.search(r"(?m)^ERROR collecting |^E\s+ModuleNotFoundError:|^Error: Cannot find module |"
                      r"^Error \[ERR_MODULE_NOT_FOUND\]", output)
    ok = code == expect and match is not None and not (expect == 1 and infra)
    if not ok:
        # Show a local diagnostic on failure. The portable report keeps only
        # the matched signature and never persists arbitrary upstream output.
        print(f"{phase}: exit {code}, signature match {bool(match)}\n{output[-2000:]}", file=sys.stderr)
    evidence = []
    if match:
        lines = match.group().strip().splitlines()
        # Capture both anchors of a multi-line TAP/pytest signature, omitting
        # intervening stack frames, workstation paths and test-framework timing.
        evidence = list(dict.fromkeys((lines[0].strip(), lines[-1].strip()))) if lines else []
        if any(len(line) > 600 or re.search(r"(/Users/|/home/|/private/|[A-Z]:\\)", line)
               for line in evidence):
            raise ReplayError("Observed diagnostic is not a portable short test receipt")
    return {"phase": phase, "argv": argv, "expected_exit": expect, "exit_code": code,
            "matched_output": evidence, "test_summary": summary_lines(output),
            "ok": bool(ok), "runtime_s": round(time.monotonic()-start, 3)}


def classify(case, findings):
    if case["kind"] == "control":
        return ("FP" if findings else "TN"), []
    causal = [hit for hit in findings if any(
        hit["code"] in site["codes"] and hit["path"] == site["path"] and hit["line"] is not None
        and site["start"] <= hit["line"] <= site["end"] for site in case["causal_sites"])]
    return ("TP" if causal else "FN"), causal


def verify_workflow(case, mirror, evidence):
    ci = case["ci"]
    if ((ci["sha"], ci["name"], ci["url"]) !=
            (evidence["ci_sha"], evidence["job_name"], evidence["job_url"])):
        raise ReplayError("Test workflow evidence belongs to another job")
    chain = evidence["command_chain"]
    if not chain or chain[0]["path"] != evidence["workflow"]:
        raise ReplayError("Test command chain must begin at the pinned CI workflow")
    for pointer in chain:
        lines = git("show", "--end-of-options", ci["sha"] + ":" + pointer["path"], "--", cwd=mirror).decode().splitlines()
        line = pointer["line"]
        if not 1 <= line <= len(lines) or not pointer["literal"] or pointer["literal"] not in lines[line-1]:
            raise ReplayError("Pinned workflow does not contain the identified test command")
    return {"path": evidence["workflow"], "job": evidence["job_key"],
            "checked_command_lines": len(chain)}


def revisions(case, mirror, cache, row, workflow):
    parent, head = case["parent_sha"], case["buggy_sha"]
    if git("rev-parse", head+"^1", cwd=mirror).decode().strip() != parent:
        raise ReplayError("Supplied parent is not the landed commit's first parent")
    row["upstream_prs"] = pr_proofs(case, cache)
    row["historical_ci"] = check_ci(case, json.loads(ci_path(cache, case).read_text()))
    for field, sha in (("candidate_tree", head), ("ci_tree", case["ci"]["sha"])):
        row[field] = git("rev-parse", sha+"^{tree}", cwd=mirror).decode().strip()
    if row["candidate_tree"] != row["ci_tree"]:
        raise ReplayError("Historical CI ran on a different source tree")
    if workflow is not None:
        row["ci_test_definition"] = verify_workflow(case, mirror, workflow)
    if case["fix_sha"]:
        git("merge-base", "--is-ancestor", head, case["fix_sha"], cwd=mirror)
    diff = git("diff", "--binary", "--text", "--no-ext-diff", "--no-textconv", "--end-of-options", parent, head, "--", cwd=mirror)
    row["diff_sha256"] = hashlib.sha256(diff).hexdigest()
    return diff.decode("utf-8", errors="replace")


def phases(case):
    base = case["base_test_cmd"], case["base_pass"], 0
    if case["kind"] == "control":
        return [("control_parent", case["parent_sha"], *base), ("control_head", case["buggy_sha"], *base)]
    cmd = case["regression_test_cmd"]
    return [("buggy_base", case["buggy_sha"], *base),
            ("buggy_regression", case["buggy_sha"], cmd, case["regression_fail"], 1),
            ("fixed_regression", case["fix_sha"], cmd, case["regression_pass"], 0)]


def run_case(case, cache, *, score, workflow=None):
    start = time.monotonic()
    row = {key: case[key] for key in ("id","kind","language","failure_class","parent_sha","buggy_sha","fix_sha")}
    row.update(status="unverified", classification=None, steps=[],
               manifest_sha256=hashlib.sha256(json.dumps(case, sort_keys=True, separators=(",", ":"))
                                              .encode()).hexdigest())
    mirror = mirror_path(cache, case)
    try:
        diff = revisions(case, mirror, cache, row, workflow)
        row["test_blobs"] = test_blobs(case, mirror)
        for phase, sha, cmd, expected, code in phases(case):
            with checkout(mirror, sha, cache, case["environment"]) as (source, env):
                if phase in {"buggy_regression", "fixed_regression"}:
                    hashes = transplant(source, mirror, row["test_blobs"], case.get("test_slices", ()),
                                        fixed=phase == "fixed_regression")
                    if row.setdefault("test_sha256", hashes) != hashes:
                        raise ReplayError("Different test bytes used on buggy and fixed revisions")
                step = test_step(phase, source, cmd, env, expected, code)
                row["steps"].append(step)
                if not step["ok"]:
                    raise ReplayError(f"{phase} did not produce the required exit and behavioral evidence")
        if score:
            with checkout(mirror, case["buggy_sha"], cache, case["environment"]) as (source, env):
                result = measure(source, diff, case["base_test_cmd"], env, base_pass=case["base_pass"])
                row["detectors"] = result
                if result["mutation"]["status"].startswith("baseline_"):
                    raise ReplayError("Mutation baseline failed or timed out")
                row["classification"], row["causal_findings"] = classify(case, result["findings"])
        row["status"] = "verified"
    except ReplayError as exc:
        row["reason"] = str(exc)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        # Exceptions from tools can contain private cache or host paths.
        row["reason"] = f"{type(exc).__name__} while replaying prepared inputs"
        print(f"{case['id']}: {exc}", file=sys.stderr)
    row["runtime_s"] = round(time.monotonic() - start, 3)
    return row


def summarize(rows):
    counts = Counter(r["classification"] for r in rows if r["classification"])
    summary = {k: counts[k] for k in ("TP","FN","FP","TN")}
    summary["unverified"] = sum(r["status"] != "verified" for r in rows)
    summary["buggy_prs_with_any_alert"] = sum(
        bool(r["detectors"]["findings"]) for r in rows if r["classification"] in {"TP","FN"}
        and "detectors" in r)
    alarm = summary["buggy_prs_with_any_alert"]
    summary["any_alert_confusion"] = {"TP": alarm, "FN": counts["TP"] + counts["FN"] - alarm,
                                     "FP": counts["FP"], "TN": counts["TN"]}
    outcomes = Counter({k: 0 for k in ("killed", "survived", "timeout", "runtime_error", "invalid", "inconclusive")})
    for row in rows:
        if row["status"] == "verified" and "detectors" in row:
            outcomes.update(m["status"] for m in row["detectors"]["mutation"]["mutants"])
    summary["mutation_outcomes"] = dict(outcomes)
    return summary


def quota_met(cases):
    counts = Counter((c["kind"], "py" if c["language"] == "Python" else "js") for c in cases)
    return (len(cases) == 15 and counts["buggy","py"] == counts["buggy","js"] == 5
            and counts["control","py"] == 2 and counts["control","js"] == 3
            and len({c["failure_class"] for c in cases if c["kind"] == "buggy"}) >= 4)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["validate","prepare","verify","run"])
    parser.add_argument("--cache", type=Path, default=Path(tempfile.gettempdir())/"anti-slop-realworld-m1")
    parser.add_argument("--case", dest="ids", action="append", help="Select a case for diagnosis")
    parser.add_argument("--output", type=Path, help="Machine-readable result for verify or run")
    args = parser.parse_args()
    cache = external_cache(args.cache)
    cases = cases_from(HERE/"cases")
    workflows = json.loads((HERE/"ci-workflows.json").read_text())
    if set(workflows) != {case["id"] for case in cases}:
        raise ReplayError("Every case needs its own upstream CI workflow record")
    if args.ids:
        cases = [c for c in cases if c["id"] in args.ids]
        if len(cases) != len(set(args.ids)):
            parser.error("Unknown case ID")
    full = quota_met(cases)
    if args.action == "validate":
        print(f"{len(cases)} valid manifests; M1 quotas {'met' if full else 'incomplete'}")
        return 0 if full or args.ids else 1
    if args.action == "prepare":
        prepare(cases, cache)
        print(f"Prepared upstream inputs for {len(cases)} cases")
        return 0
    revision = scored_revision(ROOT)
    score = args.action == "run"
    rows = []
    for case in cases:
        row = run_case(case, cache, score=score, workflow=workflows[case["id"]])
        print(case["id"], row["status"], row["classification"] or "", row.get("reason",""),
              file=sys.stderr, flush=True)
        rows.append(row)
    if scored_revision(ROOT) != revision:
        raise ReplayError("The engine revision changed during replay")
    report = {"schema_version":2, "study":"feasibility pilot", "mode":args.action, "quota_met":full, "cases":rows,
              "anti_slop":{"version":(ROOT/"VERSION").read_text().strip(),
                           "commit":revision,
                           "gates_git_tree":git("rev-parse",revision + ":gates",cwd=ROOT).decode().strip()},
              "summary":summarize(rows), "runtime":{"python":platform.python_version(),
              "node":subprocess.check_output(["node","--version"], text=True).strip() if shutil.which("node") else None,
              "git":git("--version", cwd=ROOT).decode().strip()},
              "cost_receipt":{"llm_calls":0,"paid_llm_usd":0,"method":"local upstream tests and deterministic gates"}}
    if args.output:
        save_json(args.output, report)
        print(json.dumps(report["summary"], sort_keys=True))
    else:
        print(json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False))
    return int(report["summary"]["unverified"] != 0 or (not full and not args.ids))


if __name__ == "__main__":
    raise SystemExit(main())
