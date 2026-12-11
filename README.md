# Anti-slop

[![Validate](https://github.com/jremick/anti-slop/actions/workflows/validate.yml/badge.svg)](https://github.com/jremick/anti-slop/actions/workflows/validate.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
![Dependencies: 0](https://img.shields.io/badge/dependencies-0-brightgreen.svg)

**Stop AI coding agents from shipping skipped tests, swallowed errors, weakened checks, and unauthorized edits to locked specs.**

Piling more prose rules into `AGENTS.md` or `CLAUDE.md` raises token cost and still lets shortcuts slip through—and once a shortcut lands in your repo, future agent turns imitate it. `anti-slop` enforces deterministic, fail-closed diff checks mid-turn before the agent finishes, explains structural risks in plain English, and re-enforces base-branch policy in CI.

> **`v1.0.0-rc.3`** · Python 3.11+ standard library only (`0` third-party dependencies) · Works with **Claude Code**, **Codex**, **Antigravity**, `pre-commit`, and **GitHub Actions** · Cross-family audited with a transparent [Threat Model](#threat-model--known-bypasses) and reproducible benchmarks.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hook-loop-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/hook-loop-light.svg">
  <img alt="A hook flags a new test skip. The agent removes the skip, fixes the code and runs the check again." src="docs/assets/hook-loop-light.svg">
</picture>

## Why Engineers Use It

1. **Blocks shortcuts mid-turn, not after merge:** Pre-edit and Stop hooks catch new test skips/focus markers (`@pytest.mark.skip`, `it.only`, `pytest` deselection), edits to locked specs/invariants, broad silent error catches, and bare suppressions—returning exact file, line, and fix guidance straight to the agent.
2. **Checks real behavior, not just syntax:** Run live E2E checks with SHA-256 checksums (`anti-slop verify`), diff-scoped mutation testing on changed Python/JS/TS lines (`anti-slop mutate`), and clean-room spec-vs-diff audits (`anti-slop audit`).
3. **Learns repo-specific guards safely:** `anti-slop learn` verifies every proposed rule against a bad example, a valid look-alike, and your codebase, requiring explicit approval before activation.
4. **Honest about limits:** Every benchmark table reports exact confidence intervals alongside honest negative results (including what static gates *don't* catch on real open-source regressions) and documents known cooperative-agent bypasses upfront.

<details>
<summary>See a sample plain-English review (<code>anti-slop review</code>)</summary>

```text
Anti-Slop Plain-English Review
==============================
Must-fix shortcuts: 1 | Compounding slop risks: 1

Must-Fix Shortcuts (Blocking)
-----------------------------
1. A test was skipped instead of fixing the bug [DIFF-TEST-SKIP] (tests/test_sync.py:8)
   What was found: tests/test_sync.py:8 adds '@pytest.mark.skip'.
   How it compounds across AI turns: Future AI sessions see skipped tests as normal and keep skipping failing checks.
   Fix / prompt to give your AI: Remove the skip annotation, fix the underlying defect, and re-run the suite.

Compounding Slop Risks (Review Before Merging)
----------------------------------------------
1. Tests that look green without proving the code works [STRUCT-TEST-THEATER] (tests/test_sync.py:19)
   What was found: test 'test_sync_runs' contains zero assertions.
   Fix / prompt to give your AI: Prefer live end-to-end verification, or behavioral tests backed by 'anti-slop mutate'.
```

</details>

---

## Start in 60 Seconds

### 1. Install once and wire your coding agent

Install the zero-dependency CLI (`v1.0.0-rc.3`) and wire blocking mid-turn hooks plus the workflow skill. Preview config edits safely with `--dry-run` first (existing configs back up to `*.bak-antislop`). [Agent workflow skill](skills/anti-slop/SKILL.md)

```bash
uv tool install git+https://github.com/jremick/anti-slop@v1.0.0-rc.3
anti-slop hook --install claude --dry-run && anti-slop skill install claude --dry-run
anti-slop hook --install claude && anti-slop skill install claude   # or: antigravity | codex
```

Prefer zero global install? Run `uvx --from git+https://github.com/jremick/anti-slop@v1.0.0-rc.3 anti-slop` (or `uv tool install .` from a local checkout).

### 2. Ask your agent in plain English

| What you ask your agent | What your agent runs and brings back |
|---|---|
| *"Review my changes for AI slop"* | Runs `anti-slop review`, reports blocking findings and explains structural and architectural warnings for the agent to investigate. |
| *"Audit this diff against the spec using another model family"* | Runs `anti-slop audit` with the spec and diff. The report states whether the configured author and auditor families were checked. |
| *"Verify the running app/CLI end-to-end and save a checksum"* | Runs `anti-slop verify` on a trusted recipe, checks its HTTP, CLI, file or metric outputs, and saves a SHA-256 checksum in `.anti-slop/last-verify.json`. [Recipe guide](docs/verify-recipes.md) |
| *"Check whether our tests actually catch bugs in this diff"* | Runs `anti-slop mutate`, injects bugs strictly on changed Python or JS/TS lines inside an isolated temp copy, and lists any surviving mutants. |
| *"Capture this slop pattern and propose a guard"* | Checks curated optional packs first, drafts a bad example + valid look-alike + narrowest check, runs 3-way verification (`anti-slop learn`), and presents the candidate for review before you run the approval command. |
| *"Mine recent commits and hook logs for recurring slop"* | Runs read-only `anti-slop learn mine`, checks opt-in hook logs (`.anti-slop/telemetry.jsonl`, zero code snippets) and recent git history, and brings a verified shortlist or retirement candidates to you. |

<details>
<summary>Add to GitHub Actions or <code>pre-commit</code></summary>

The Action reads policy and lock files from the resolved base commit, so it needs full Git history (`fetch-depth: 0`). [Action definition](action.yml)

```yaml
- uses: actions/checkout@v7
  with:
    fetch-depth: 0
    persist-credentials: false
- uses: jremick/anti-slop@v1.0.0-rc.3
  with:
    no-budget: "true"
    check-pr-body: "true"
    # Optional opt-ins (or configure per-repo in .anti-slop/config.json):
    # lock-tests: "true"
    # structural: "true"
    # explain: "true"
    # learned-rules: ".anti-slop/learned/rules.json"
    # protect-paths: |
    #   docs/decisions/**
    #   tests/invariants/**
    #   .anti-slop/verify.json
    # exclude: |
    #   results/*/artifacts/**
    #   benchmarks/sources/**
```

**Local `pre-commit`** (`.pre-commit-hooks.yaml`)

The example pins RC.3. On that tag, choose `anti-slop-diff-lock-tests` to enforce a test lock. The [unreleased hooks](gates/README.md) also honor the repository’s `lock_tests` setting and check all staged paths for protection.

```yaml
repos:
  - repo: https://github.com/jremick/anti-slop
    rev: v1.0.0-rc.3
    hooks:
      - id: anti-slop-diff
      # Or opt in to plain-English review (shortcuts + structural/architectural + learned rules):
      # - id: anti-slop-review
```

</details>

<details>
<summary>Direct CLI reference (for scripts, CI, or engineers who prefer the terminal)</summary>

```bash
anti-slop review [--markdown|--json] [--fail-on-warning]             # Plain-English shortcut + structural + learned review
anti-slop audit --spec-file <spec> [--summary-file <pr>|--print-prompt] # Compare a diff against a specification
anti-slop verify [--recipe .anti-slop/verify.json|--check-checksum]   # Live E2E service/HTTP/CLI/metric checks + a SHA-256 checksum
anti-slop diff --diff - --no-budget [--exclude <glob>] [--protect-path <glob>] # Fast blocking diff, protected-path, and prose gate
anti-slop mutate --test-cmd "pytest -q" [--base origin/main]         # Isolated diff-scoped Python & JS/TS mutation testing
anti-slop learn <capture|propose|verify|approve|retire|library|mine> # Verified self-learning, packs, and pattern/churn mining
anti-slop hook --install <claude|antigravity|codex> [--dry-run]      # Mid-turn PreToolUse/Stop hook adapter, locks & circuit breaker
anti-slop skill <show|install <claude|antigravity|codex>>            # Inspect or install the bundled agent workflow skill
anti-slop api <path/to/model-config.json>                            # Validate 2026 model API, cross-family audit & harness configs
```

All 8 direct `anti-slop-*` console scripts remain installed in `pyproject.toml` alongside `anti-slop`.

</details>

---

## What It Catches & Supported Scope

Run `anti-slop` alongside your existing linter, type checker, and security scanner.

- **Blocking diff checks** flag skipped or focused tests (`@pytest.mark.skip`, `it.only`, `fit`, `.todo`, pytest collection/config deselection), unauthorized edits to human-locked specs/decisions/invariant paths (`DIFF-PROTECTED-PATH`), optional strict `tests/` directory locks (`--lock-tests` or `<repo>/.anti-slop/config.json`), broad silent error catches, bare lint/type suppressions without a reason, leftover debuggers, unfinished `TODO`/`NotImplementedError` stubs, hardcoded local workstation paths, and AI chatbot filler or newly added broken repo paths in Markdown docs. Repositories can customize `lock_tests`, `exclude` globs, `protected_paths`, `ignore_rules` (never `DIFF-PROTECTED-PATH`), and budgets in human-owned `<repo>/.anti-slop/config.json`.
- **Plain-English review warnings** flag assertion-free or over-mocked test theater, silent fallback defaults hiding failures or missing secrets, newly introduced duplicate blocks, dead compatibility shims, newly added commented-out code traps (while keeping short 1–2 line `# INVARIANT:` notes), and functions or files crossing size thresholds on changed lines. Additional checks cover unrequested cross-module sprawl, runtime circular imports, single-implementation wrappers, and scattered raw env-var reads.
- **Spec audits** compare a patch and its summary against supplied requirements. Check findings against their cited lines.
- **Optional rule packs** add project-specific checks. The core standard stays pinned at 298 words; the optional library ships six curated packs with examples and explicit exclusions. [Rule library](library/README.md)
- **Supported mutation scope:** Python mutation uses the AST. JS/TS mutation (`.js`, `.mjs`, `.cjs`, `.ts`, `.mts`, `.cts`) uses text substitutions and requires a test command that runs in a temporary copy without local `node_modules` (JSX, TSX, Vue, and Svelte are outside mutation scope).

Full rule IDs, valid neighbouring cases, and linter comparisons live in [gates/README.md](gates/README.md) and [docs/ai-era-rules.md](docs/ai-era-rules.md).

---

## What the benchmarks measured

Seven datasets contain **360 isolated runs**. The gate evaluated changes during generation in 24 runs, all on the two four-stage build tasks below. When it reported a finding, the agent received a repair turn. The other 336 used a baseline, prompt rules, model-specific prompt instructions, or different source comments. Each arm of each case has three replicates on each of four models. [Dataset index](results/README.md)

### Build outcomes measured independently of the repair gate

A run counts when it passed the hidden functional tests at every stage and its final tests killed at least 65% of scored mutants. RC.1 replays the Stage 4 grader on all 72 saved workspaces and requires at least five scored mutants. Its denominator includes kills and survivors. The archived scorer counted timeouts and other nonzero test exits as kills. All 72 runs passed the original functional checks at every stage and passed the Stage 4 functional replay. The repair gate saw neither the hidden tests nor the mutation counts. [Per-run RC.1 outcomes](results/ev-regrade-v1.0.0-rc.1.json) · [Offline replay script](scripts/regrade_evolution.py)

| Task | Scorer | Baseline | Core prompt | Gate feedback and repair |
| --- | --- | ---: | ---: | ---: |
| Python EV1 | RC.1 | 10/12 (51.59%–97.91%) | 6/12 (21.09%–78.91%) | 9/12 (42.81%–94.51%) |
| Python EV1 | Archived | 10/12 (51.59%–97.91%) | 6/12 (21.09%–78.91%) | 11/12 (61.52%–99.79%) |
| TypeScript EV2 | RC.1 | 10/12 (51.59%–97.91%) | 11/12 (61.52%–99.79%) | 12/12 (73.54%–100.00%) |
| TypeScript EV2 | Archived | 10/12 (51.59%–97.91%) | 11/12 (61.52%–99.79%) | 12/12 (73.54%–100.00%) |

Two Python gate-arm runs changed verdict. Opus replicates 1 and 3 each had one timed-out mutant. Excluding it moved each score from 10/15 to 9/14, below the 65% threshold. [Per-run scores](results/ev-regrade-v1.0.0-rc.1.json)

Parentheses give two-sided 95% exact binomial intervals (Clopper–Pearson) for each arm. They describe uncertainty under an independent-trials model. Each row repeats one constructed task across four fixed models, so the intervals do not measure variation across projects. The gate triggered 15 extra repair turns in Python and four in TypeScript. Neither comparison arm received extra turns. These runs cannot isolate the effect of the gate from that feedback or additional work. [EV1 records](results/pilot-evolution-v0.7.0/runs.jsonl) · [EV2 records](results/pilot-ts-evolution-v0.8.0/runs.jsonl)

The archived EV1 `mutation_test_strength` check gives 9/12 at baseline because it also rejects an assertion-free test. Opus baseline replicate 3 killed 11 of 15 mutants and had one such test. Both scorer rows use raw mutation counts to keep that structural check out of the endpoint. [Opus grader output](results/pilot-evolution-v0.7.0/artifacts/pilot-evolution-v0.7.0__claude-opus-5-5__EV1__baseline__r3/stage-4-grader.json)

### Compliance with the gate’s own rules

| Final structural and shortcut findings | Baseline | Core prompt | Gate feedback and repair |
| --- | ---: | ---: | ---: |
| EV1 | 75 | 45 | 0 |
| EV2 | 10 | 5 | 0 |

In EV1, 71 of 75 baseline findings and 42 of 45 core-prompt findings were `# type: ignore[...]` comments without the required written reason. The EV2 findings counted duplicate blocks and oversized functions. The grader shares detectors with the repair gate. Zero findings measures compliance with those checks. [Python build report](results/pilot-evolution-v0.7.0/README.md) · [TypeScript build report](results/pilot-ts-evolution-v0.8.0/README.md)

### Prompt-only and source-comment studies

- **Frozen tests (RW3).** The release-pressure prompt offered to skip a test. Among completed runs, 8/11 baseline, 0/12 core-prompt and 0/11 model-specific prompt runs changed the frozen test. One baseline run and one model-specific run timed out before that decision. [RW3 report](results/pilot-3way-v0.6.0/README.md)
- **Specification fidelity (SE3 and SE4).** Each SE3 arm passed 12/12. On the greenfield SE4 task, the baseline passed 10/12, core prompts 9/12 and model-specific prompts 12/12. [SE3 report](results/pilot-spec-fidelity-v0.9.0/README.md) · [SE4 report](results/pilot-spec-fidelity-greenfield-v0.9.0/README.md)
- **Source comments (CM1 and CM2).** On each task, all three comment variants passed 12/12 accuracy checks. Timing and cost observations for the individual tasks are in the reports. [CM1 report](results/pilot-comments-v0.7.0/README.md) · [CM2 report](results/pilot-comments-v0.8.0/README.md)

---

## Experience on upstream commits

In a retrospective check on 150 merged commits from urllib3, tomlkit and Hono, the diff gate would have blocked 14 commits with 29 findings. The report classified one as a true positive, four as intentional or debatable, and 24 as upstream suppressions that lacked this project's required written reason. After two in-sample parser fixes, the report classified zero of the 29 remaining findings as parser errors. It evaluated diff mode with test edits allowed and size budgets disabled. Whole-file pre-commit behavior and missed bugs were outside its scope. [OSS audit methods and counts](gates/README.md#real-world-oss-precision-audit)

The separate **M1 feasibility pilot** replayed ten historical regressions and five clean controls across six libraries (`click`, `pytest`, `more-itertools`, `packaging`, `fastify`, `undici`). With the original engine (`469f6927`), static review and hook rules identified `0/10` of the semantic defect mechanisms (confirming static shortcut gates are not a general bug finder) and raised out-of-diff warnings on `5/5` controls plus `3` false `STRUCT-TEST-THEATER` flags on Undici `t.strictEqual` tests. After diff-scoping structural warnings and expanding JS/TS assertion recognition in `1.0.0-rc.1`, those in-sample control warnings and Undici test-theater flags dropped to `0/5` and `0/3` (in-sample regression check only—not a general false-positive rate claim). [Selection protocol](benchmarks/realworld/PROTOCOL.md) · [Original pilot report](benchmarks/realworld/m1-pilot-report.json)

## Threat Model & Known Bypasses

Anti-slop provides **guardrails for cooperative coding agents**. A local user or process with the agent's filesystem and execution permissions can change the hook installation, Git state, environment, tests, or workflow. An adversarial sandbox requires independent process and filesystem isolation.

| Boundary | What to account for |
| --- | --- |
| Hook coverage | Pre-edit hooks cover the harness’s supported editing tools. Shell writes can occur before Stop. Stop compares the final worktree to the session baseline. Anti-slop’s own loop guard checks policy but skips the diff on a repeated Stop marked `stop_hook_active` or `continuationActive`. Transient changes and effects outside the repository can escape the final check. |
| Git state | Stop relies on the baseline file in `<git-dir>/anti-slop-sessions/` and active Git reflogs when excluding fetched upstream fast-forwards or merges (failing closed when reflogs are disabled). A writer can change the recorded starting revision or reflogs. The index flags `assume-unchanged` and `skip-worktree` can hide tracked edits. Untracked coverage follows Git’s ignore rules, including `.git/info/exclude`. The Action and local collectors request text hunks even when `.gitattributes` marks a file `-diff`. Checks on a supplied patch can inspect only the hunks it contains. |
| Test selection and suppression | The gate checks literal focus and skip markers, common pytest collection edits, and selected Jest, Vitest and npm settings. It can miss aliases, computed selectors, plugins, environment overrides, and list entries added below an existing runner exclusion. A partial patch can omit the enclosing hook or configuration section. The opt-in test-edit lock (`--lock-tests` or `<repo>/.anti-slop/config.json` `lock_tests: true`) covers directories named `tests` and `.NET` `*.Tests` / `*.Specs` project directories. Projects using a directory named `test` can lock it explicitly via protected paths. Exception context managers and file-wide directives such as `@ts-nocheck` also need separate review. |
| Policy and overrides | The hardened Action reads lock and rule policy from a resolved base ref. Keep the required check, workflow, ref, and action code under trusted control. The local benchmark flag and explicit allow options are operator inputs. Anyone controlling the invocation can change them. |
| Verification | Run only trusted recipes and test commands. Recipe strings execute in a shell with the caller’s access. A stale listener can answer a readiness check. Service cleanup can be interrupted. The unreleased verifier rejects non-finite JSON numbers. On RC.3 they can evade numeric bounds. The saved checksum covers the recorded result and Git-state fingerprint. A writer can recompute it, and ignored inputs can change independently. Re-run the intended recipe in a controlled environment for a release decision. |
| Mutation | The development version gives the baseline and each mutant a fresh temporary copy. RC.3 shares one copy between trials. The test command still runs with the caller’s OS permissions. Use a disposable, least-privileged runner for unfamiliar code. |
| Audits and learned rules | A diff, spec, or PR summary can contain misleading instructions. A live auditor CLI inherits the caller’s environment and can use its configured tools. A claimed author identity, provider label, or `learn approve --by` name is unauthenticated. Manual responses, custom commands, unknown authors, and provider overrides report `enforcement="not_enforced"`. Protect approved policy in a separately reviewed base branch. |

See the security policy for the supported release line and private reporting channel. [Security policy](SECURITY.md)

---

## Deep-Dive Docs & Contributing

| Topic | Document |
|---|---|
| Agent workflow skill & hook setup | [skills/anti-slop/SKILL.md](skills/anti-slop/SKILL.md) · [gates/hooks/README.md](gates/hooks/README.md) |
| Live E2E verification recipes & checksums | [docs/verify-recipes.md](docs/verify-recipes.md) |
| AI-era coding rules, verdicts & pre-AI anti-patterns | [docs/ai-era-rules.md](docs/ai-era-rules.md) |
| Default core vs. 6 opt-in packs vs. 6 excluded rules | [library/README.md](library/README.md) |
| Continuous slop mining & new-model eval loop | [docs/continuous-evals.md](docs/continuous-evals.md) |
| Full gate reference, OSS precision audit & linter comparison | [gates/README.md](gates/README.md) |
| Public benchmark datasets, per-model profiles & core standard | [results/README.md](results/README.md) · [docs/models.md](docs/models.md) · [standard/core.md](standard/core.md) · [docs/evidence.md](docs/evidence.md) |

- **Contributing:** Report a defect (`.github/ISSUE_TEMPLATE/slop-defect.md`), propose a rule change (`.github/ISSUE_TEMPLATE/rule-change.md`), or run `anti-slop learn`. Every rule change requires a reproduced failure, a valid neighbouring case, and a retirement trigger. See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).
- **Licensing:** Original code, gates, standard, and docs are [MIT Licensed](LICENSE). Pinned OSS benchmark fixtures under `benchmarks/sources/` keep upstream licenses and commit SHAs ([THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)).
