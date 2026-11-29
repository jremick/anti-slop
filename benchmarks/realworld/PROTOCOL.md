# M1 feasibility pilot selection and scoring protocol

The unit is a merged upstream PR. The positive label means a later upstream test demonstrates a specific defect introduced by that PR. A control has passing behavioral tests and no identified corrective follow-up in the screened history. The sampling frame measures fast, locally replayable changes in selected libraries. It cannot estimate the prevalence of defects in OSS or attribute any PR to an AI.

## Sample before measuring

Freeze this protocol before running a detector. Use public MIT, BSD, ISC or Apache-2.0 repositories. Order first-parent commits on the upstream default branch by the Git history walk, newest first. Include subjects containing `fix|regress|revert|handle|restore|correct` (case-insensitive) between 2022-01-01 and 2026-10-01 inclusive, UTC. Record the upstream tip, command, ordered candidates examined, disposition and reason. A merge subject containing only a PR number may omit an eligible fix. Use the same rule for each repository.

| Stratum | Repositories in order | Buggy PRs | Controls |
| --- | --- | ---: | ---: |
| Python A | pallets/click | 3 | 1 |
| Python B | more-itertools/more-itertools, pypa/packaging | 2 | 1 |
| JavaScript A | fastify/fastify, fastify/fast-json-stringify | 3 | 2 |
| JavaScript B | tj/commander.js, yargs/yargs-parser, npm/node-semver, nodejs/undici, prettier/prettier | 2 | 1 |

Use the next repository after exhausting the frame or screening 30 candidate fixes in the preceding repository. Keep the first eligible, distinct introducing PRs. Trace the defective behavior to the introducing merged PR through upstream attribution, source history or a parent probe. Store its first parent and its landed commit. Exclude security fixes, duplicates, missing upstream tests, unavailable attribution or green CI evidence, and cases that require network-dependent tests, heavy images or a test command exceeding 60 seconds. Record unsuccessful attempts and quota shortfalls. Document any amendment before scoring, together with its effect on selection.

The JavaScript B frame gained its last two fallback repositories during screening, before inspecting either fallback or running detectors. Missing retained CI on historical introductions prompted the extension. Apply the same ordering and admission checks.

The Python A fallback, also added before scoring, walks Click maintenance branches at the cutoff in descending tip date and then branch-name order. Deduplicate fixes already screened on main. After exhaustion or 30 maintenance candidates, use the same frame in pytest-dev/pytest. Click #3653 was visible while screening a control and cannot seed a case.

For each control, walk backwards from a selected introduction to the nearest earlier eligible, distinct production PR. Record skipped PRs, the starting point and the follow-up search horizon. Require an existing upstream behavioral test to pass on both parent and landed commit. Screen later fixes and reversions for the same behavior. A control is a bounded negative label, subject to revision if new upstream evidence appears.

## Verify labels

Record the upstream license and PR URLs, immutable 40-digit commit IDs and a passing upstream CI check on the landed commit or an explicitly verified tree-identical PR head. Require its complete test workflow to have succeeded as well. A local baseline alone cannot establish historical CI status. Use argv arrays and upstream test files with a named test or assertion. Keep upstream code, dependencies and checkout caches outside this repository. Store only pointers, test recipes and derived evidence here.

For a positive, run the existing upstream behavioral test suite or an identified affected subset on the introducing revision. Overlay only the selected upstream test files from the fix, run the regression and require the specified behavioral failure. Run the identical command and test on the fixed checkout and require a pass. A missing dependency, runner error, timeout, skipped test or empty selection cannot establish a red or green. Publish the exact replay steps, expected diagnostic, observed status and runtime. A test-only transplant may select an individual upstream test when the rest of a later file is incompatible. Identify that extraction explicitly and preserve its source.

## Score the introducing diff

Freeze case IDs, test recipes, causal sites and expected detector rule codes before scoring. Review the exact first-parent-to-landed diff with candidate sources checked out. Authorize ordinary upstream test edits and disable size budgets for both review and the diff hook. Run bounded diff mutation with the same base command and the first two interleaved eligible sites for every case. Keep locations and outcomes, including no eligible sites, failures and timeouts. A surviving mutant measures a test gap and does not identify the historical bug.

Credit a true positive only when a finding matches both a predeclared rule that describes the historical failure and its causal source location. A buggy PR with only incidental findings is a false negative. An alert on a control is a false positive for this PR-level task. A silent control is a true negative. Publish all review and hook alerts, including duplicate observations across checks. Report verification failures outside scored denominators. Publish machine-readable decisions, wall times and a zero-model-call receipt. Timing is observational. Replay outcomes and detector results must repeat with the pinned inputs.

Also publish a PR-level confusion matrix in which any review or hook finding raises an alarm, regardless of location or rule. Keep defects outside the declared rule coverage in both denominators. Inspect the emitted alerts against the upstream regressions to identify any unexpected causal match for owner review. Keep the frozen rule map intact when interpreting the pilot.

## Reproduce the pilot

Run from the repository root with Python 3.11+, Git, Node and npm available. The recorded run used Python 3.12.13 and Node 26.12.1 with built-in SQLite. Use those versions for comparison. Preparation needs public GitHub and package-registry access. The Python runner uses only the standard library. The separate upstream test environments use hash-locked wheels and npm integrity locks. Pytest's own source build also needs its two pinned upstream version tags. Replay uses an isolated checkout and home for each step. Some upstream HTTP tests also need ephemeral loopback sockets.

```sh
python3 -B benchmarks/realworld/runner.py validate
python3 -B benchmarks/realworld/runner.py prepare
python3 -B benchmarks/realworld/runner.py verify --output replay-check.json
python3 -B benchmarks/realworld/runner.py run --output replay-report.json
```

The default cache is in the OS temporary directory. Supply the same external `--cache` for all commands to reuse another location. Preparation reads each PR's GitHub merge record and whole test-workflow conclusion, checks its job and pins its objects. The offline commands recheck the cached evidence and Git trees. `verify` runs behavioral tests only. `run` additionally scores a pristine candidate checkout. Repeat `--case ID` to diagnose a subset. With no output path, these two commands emit the full JSON report to stdout.

The original feasibility pilot report is in `m1-pilot-report.json`. Run comparisons from a clean checkout of the engine commit. Version 2 reports include that commit and its gates tree, count each mutation outcome separately, and summarize this selected sample with counts. JavaScript and TypeScript mutant trials now check Node syntax before running the test command. Each row contains the phase argv, exit code, matched output, test blob IDs and transplanted content hashes where applicable, exact diff hash, detector findings, bounded mutation results and elapsed seconds. For a control, `buggy_sha` identifies the candidate PR's landed revision and `fix_sha` is null. The [schema](case.schema.json) and [screening ledgers](selection/) describe the inputs.

GitHub retains successful job and workflow conclusions for all 15 CI receipts. The individual job log endpoints returned HTTP 410. The runner checks the recorded test commands against the tested tree. The [CI workflow evidence](ci-workflows.json) traces each job to its test invocation. The local baseline and regression results were measured directly.
