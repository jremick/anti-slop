# Agent Lifecycle Hook Adapters (`gates/hooks/`)

Zero-dependency CLI hook templates wrapping `gates/diff_check.py` outside the model context window. Moving test-file locks and diff hygiene into external hooks avoids standing-prompt bloat while capturing the environmental hardening and edit-integrity gains documented in `docs/evidence.md` (`EXT-13`).

## One-Command Portable Install

Install the unified zero-dependency CLI (`anti-slop <review|diff|learn|mutate|hook|api|skill>`, which keeps the 6 legacy `anti-slop-*` console scripts installed for backward compatibility) once, then wire user-level hooks for Claude Code (`~/.claude/settings.json`), Antigravity (`~/.gemini/config/hooks.json`), or Codex CLI (`~/.codex/hooks.json`), plus the optional conversational workflow skill ([skills/anti-slop/SKILL.md](../../skills/anti-slop/SKILL.md)):

```bash
# Option A: Install console scripts globally with uv or pip
uv tool install git+https://github.com/jremick/anti-slop

# Preview exact hook + skill config changes without writing
anti-slop hook --install claude --dry-run
anti-slop hook --install antigravity --dry-run
anti-slop hook --install codex --dry-run
anti-slop skill install claude --dry-run

# Apply (backs up existing configs to *.bak-antislop; never duplicates entries)
anti-slop hook --install claude && anti-slop skill install claude
anti-slop hook --install antigravity && anti-slop skill install antigravity
anti-slop hook --install codex && anti-slop skill install codex
```

If `anti-slop-hook` is on `PATH`, `--install` wires portable `anti-slop-hook` commands so hooks work in every external repository without vendoring `gates/`. A local checkout install records the absolute path to the Python 3.11+ interpreter running the installer. The vendored examples try `python3.11` first and then `python3`. A missing or unsupported interpreter blocks the hook. Re-running `--install` is idempotent and updates existing anti-slop entries in place.

## Harness Blocking Contracts

`gates/hooks/run_diff_gate_hook.py` (invoked via `anti-slop hook` or `anti-slop-hook`) supports both per-repository and global user-level hooks via `--harness {auto,claude,codex,antigravity}` (default `auto`):

- **Claude Code & Codex CLI (exit-2 contract):**
  - **Exit `0`:** Clean pass; tool invocation or agent turn completes normally.
  - **Exit `2`:** Hard block; denies the tool edit or stops the agent from finishing and injects `stderr` back into the session as concise corrective remediation.
  - **Exit `1`:** Non-blocking hook error; never used for policy denials.
- **Antigravity (`--harness antigravity` or auto-detected via camelCase stdin JSON):**
  - For a policy decision, exits `0` with a JSON object on `stdout`:
  - `PreToolUse`: `{"decision": "allow"}` on pass, or `{"decision": "deny", "reason": "..."}` on edits to protected paths (or `tests/` when `--lock-tests` / `<repo>/.anti-slop/config.json` `lock_tests` is enabled), inspecting `toolCall.name` and `toolCall.args`.
  - `Stop`: `{"decision": "allow"}` on pass, or `{"decision": "continue", "reason": "..."}` on diff-gate violations.

Unsupported Python versions and unexpected hook exceptions exit `2` and print a diagnostic to stderr.

## Global-Safe Guards & Opt-In Local Telemetry

The installer registers `SessionStart` before the first tool call. It records the starting commit (or empty tree for an unborn branch) and presence of local policy files in the worktree's Git metadata under `<git-dir>/anti-slop-sessions/`. Each harness session gets a separate file. Resuming a session preserves its original baseline. Installed checks block if the required baseline is unavailable. After installing or upgrading, start a fresh session in the target worktree. [Codex lifecycle](https://developers.openai.com/codex/hooks) · [Antigravity lifecycle](https://antigravity.google/docs/hooks)

`Stop` checks the net diff from that revision to the working tree, including committed, staged, unstaged and non-ignored untracked files. Fetched upstream fast-forwards and repeated upstream merges are folded out of the session baseline while keeping local commits (even after push), unpushed side-branch merges, and tampered merge edits inside the diff. The diff includes any uncommitted work already present at session start. A manual one-shot invocation without a session uses the current HEAD and sees only outstanding work. Files ignored by Git and edits later reverted are outside the Stop diff.

- **Workspace & sibling worktree resolution:** When `--repo-root` is `.` or omitted, reads `cwd` or `workspacePaths[0]` from stdin JSON and resolves `git rev-parse --show-toplevel` (essential because Antigravity runs hook commands from the directory containing hooks.json). In `PreToolUse`, edits targeting files inside a sibling git worktree enforce that worktree's `<repo>/.anti-slop/` policy and report clean worktree-relative paths while retaining lexical symlink checks in `cwd`'s repo.
- **Non-git graceful no-op:** In diff-gate (`Stop` / `PostToolUse`) mode, non-git directories cleanly pass (`exit 0`, or `{"decision": "allow"}` for Antigravity).
- **Anti-loop `Stop` guard:** After validating worktree policy, skips the content check (and escapes a missing pre-existing session baseline after the first normal Stop) when Claude/Codex sets `"stop_hook_active": true`, or Antigravity sets `"continuationActive": true` or a `"terminationReason"` other than `"NO_TOOL_CALL"`. Deleted or corrupted policy files still fail closed.
- **Learned-rule enforcement.** `Stop` applies approved deterministic rules from `<repo>/.anti-slop/learned/rules.json`. A missing policy that existed at baseline, an empty or invalid config, and an approved rule that fails integrity checks block the check. An unenrolled repository may omit both configs.
- **Opt-in privacy-safe local telemetry (`<repo>/.anti-slop/telemetry.jsonl`):** Requires a Git ignore rule for the untracked telemetry path. Activated when `<repo>/.anti-slop/` already exists or `ANTI_SLOP_TELEMETRY=1` is set (never creates `<repo>/.anti-slop/` unasked in arbitrary repos, never blocks a hook if writing fails, and stays suppressed under `ANTI_SLOP_BENCHMARK_SUBJECT=1`). Records strictly zero code snippets, zero secrets, and zero absolute host paths (`{"ts": "<UTC ISO Z>", "event": "stop_hook"|"pretool_hook", "harness": "...", "blocked": true|false, "codes": [...], "file_exts": [...]}`). Keep it gitignored and mine it read-only via `anti-slop learn mine` to spot recurring slop and stale rules ready for retirement.
- **Repo-level policy (`<repo>/.anti-slop/config.json`):** By default, installed hooks allow normal `tests/` edits while still blocking `DIFF-TEST-SKIP` (new skips/focus markers) and `DIFF-PROTECTED-PATH` (protected specs, decisions, invariant tests, and `.anti-slop/**`). Repositories can customize behavior in a human-owned `<repo>/.anti-slop/config.json` (`lock_tests`, `allow_test_skip`, `exclude`, `protected_paths`, `ignore_rules`, `no_budget`, `max_net_loc`, `max_files`). Because `.anti-slop/**` is auto-protected and tracked in `SessionStart`, agents cannot weaken `config.json` mid-session, and `DIFF-PROTECTED-PATH` can never be added to `ignore_rules`. Pass `--lock-tests` to `--install` (or set `ANTI_SLOP_LOCK_TESTS=1`) to lock `tests/` globally; pass `--allow-test-edit` or `ANTI_SLOP_ALLOW_TEST_EDIT=1` for an explicit override.
- **Protected spec / decision / invariant path locks (`DIFF-PROTECTED-PATH`):** Both `PreToolUse` and `Stop` protect `.anti-slop/**` by default, except the generated `<repo>/.anti-slop/last-verify.json` and `<repo>/.anti-slop/last-audit.json`. Explicit globs can lock either output. The hooks enforce extra paths listed in `<repo>/.anti-slop/protected-paths.json` or `<repo>/.anti-slop/config.json` `protected_paths` (plus repeatable `--protect-path <glob>`), which may include specs, decision records and invariant tests even when normal `tests/` edits are allowed (override only with explicit `--allow-protected-edit` or `ANTI_SLOP_ALLOW_PROTECTED_EDIT=1`).
- **Stop-hook loop circuit breaker (`--max-consecutive-blocks`):** When opt-in local telemetry records `>= 3` `[Heuristic]` consecutive `Stop` blocks on overlapping defect codes, appends a `[CIRCUIT-BREAKER]` escalation directing a fresh context reset, human escalation, or clean-room cross-family audit (`anti-slop audit`) instead of burning quota in a retry loop.
- **Benchmark isolation, `--exclude`, & `--no-budget`:** Immediately no-ops when `ANTI_SLOP_BENCHMARK_SUBJECT=1`. Pass `--no-budget` (default in `--install` Stop/PostToolUse hooks) to disable heuristic `--max-net-loc` / `--max-files` caps and block only objective defects (`DIFF-TEST-SKIP`, `DIFF-STUB-*`, `DIFF-SUPPRESSION`, `DIFF-SILENT-CATCH`, `DIFF-DEBUG-LEFTOVER`, `DIFF-HOST-PATH`, `DIFF-CHATBOT-OPENER`, `DIFF-CHATBOT-CLOSER`, `DIFF-BROKEN-DOC-PATH`). Pass repeatable `--exclude <glob>` (or configure `exclude` in `<repo>/.anti-slop/config.json`) to skip generated/fixture paths without bypassing `DIFF-PROTECTED-PATH`, and `--allow-test-skip` (`ANTI_SLOP_ALLOW_TEST_SKIP=1`) for explicitly authorized test waivers.

## Contents

- [run_diff_gate_hook.py](run_diff_gate_hook.py): Stdlib-only hook wrapper (`anti-slop-hook`) supporting `--stdin-tool-json` (`PreToolUse` protected-path and optional `--lock-tests` guard), default `git diff` mode (`Stop` / `PostToolUse`), `--harness`, `--no-budget`, `--exclude`, `--lock-tests`, `--allow-test-edit`, `--allow-test-skip`, and `--install {claude,antigravity,codex}` (`--dry-run`).
- [claude-settings.example.json](claude-settings.example.json): Portable Claude Code settings template (copy into .claude/settings.json in any target repo). Uses `anti-slop-hook` when installed, falls back to vendored `gates/hooks/run_diff_gate_hook.py` if present, or runs via `uvx` without cloning.
- [antigravity-hooks.example.json](antigravity-hooks.example.json): Portable Antigravity hooks template (copy into .agents/hooks.json in any target repo) using Antigravity's named-hook schema (`anti-slop-diff-gate`, grouped `PreToolUse`, flat `Stop` array, `--harness antigravity`) with the same `anti-slop-hook` / vendored / `uvx` fallback chain.
- [codex-execpolicy.example.md](codex-execpolicy.example.md): Codex CLI `execpolicy` + portable `PreToolUse` / `PostToolUse` template for `gpt-6.2-astra` / `gpt-6.2-sol`, including session start and end-of-turn checks.

## Quick Usage

```bash
# 1. PreToolUse guard (blocks protected paths; add --lock-tests to lock all of tests/)
echo '{"tool_name":"Edit","tool_input":{"file_path":"tests/test_app.py"}}' \
  | uvx --from git+https://github.com/jremick/anti-slop anti-slop-hook --stdin-tool-json --lock-tests --repo-root .

# 2. Stop / post-edit gate on staged + unstaged git diff (exits 2 on violations, 0 on clean pass)
uvx --from git+https://github.com/jremick/anti-slop anti-slop-hook --no-budget --repo-root .

# 3. Local checkout / vendored invocation (zero third-party tools needed)
python3 -B gates/hooks/run_diff_gate_hook.py --repo-root .

# 4. Copy portable per-repo examples into any target repository
mkdir -p .claude && cp gates/hooks/claude-settings.example.json .claude/settings.json
mkdir -p .agents && cp gates/hooks/antigravity-hooks.example.json .agents/hooks.json
```

The Codex installer registers both post-edit and end-of-turn checks. CI can run the diff independently against a trusted base revision.
