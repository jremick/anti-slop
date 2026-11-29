# Codex CLI `execpolicy` & Lifecycle Hook Template

Opt-in harness template for `gpt-6.2-astra` and `gpt-6.2-sol` in Codex CLI. Combines OS-sandboxed command rules (`execpolicy`), `PreToolUse` test-file edit blocking, and `PostToolUse` exit-code checks outside the model context window.

## 1. `execpolicy` Command Guardrails

Place restrictive rules in your Codex policy file (for example under .codex/rules/ in a target workspace) to block silent test bypasses, hook disabling, and destructive resets:

```python
# Example Codex execpolicy rules (adapt to your repo's test runner)
prefix_rule(
    pattern=["git", "commit", "--no-verify"],
    decision="forbidden",
    justification="Never bypass repository pre-commit or diff gates.",
)

prefix_rule(
    pattern=["git", "push", "--force"],
    decision="prompt",
    justification="Require explicit human approval before force-pushing.",
)

prefix_rule(
    pattern=["rm", "-rf", "tests"],
    decision="forbidden",
    justification="Do not delete test suites to bypass failing checks.",
)
```

Run Codex inside the workspace sandbox so repository git hooks and policy files stay read-only to the agent.

## 2. Portable `PreToolUse` and `PostToolUse` Hook Wiring

The fastest way to wire user-level Codex hooks (`~/.codex/hooks.json`, with automatic backup to `*.bak-antislop` and zero duplicate entries) is the one-command installer:

```bash
# Preview changes without writing
uvx --from git+https://github.com/jremick/anti-slop anti-slop-hook --install codex --dry-run

# Or install directly after `uv tool install git+https://github.com/jremick/anti-slop`
anti-slop-hook --install codex
```

For per-repository Codex hooks that work in any external repo (without assuming `gates/` is vendored inside the target repo), wire `anti-slop-hook` (or fall back to `uvx`):

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "if command -v anti-slop-hook >/dev/null 2>&1; then anti-slop-hook --harness codex --session-start; else uvx --from git+https://github.com/jremick/anti-slop anti-slop-hook --harness codex --session-start; fi || exit 2"
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "if command -v anti-slop-hook >/dev/null 2>&1; then anti-slop-hook --harness codex --no-budget --require-session; else uvx --from git+https://github.com/jremick/anti-slop anti-slop-hook --harness codex --no-budget --require-session; fi || exit 2"
          }
        ]
      }
    ],
    "PreToolUse": [
      {
        "matcher": "apply_patch|edit_file|write_file|Edit|Write",
        "hooks": [
          {
            "type": "command",
            "command": "if command -v anti-slop-hook >/dev/null 2>&1; then anti-slop-hook --harness codex --stdin-tool-json --require-session; else uvx --from git+https://github.com/jremick/anti-slop anti-slop-hook --harness codex --stdin-tool-json --require-session; fi || exit 2"
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "apply_patch|edit_file|write_file|Edit|Write",
        "hooks": [
          {
            "type": "command",
            "command": "if command -v anti-slop-hook >/dev/null 2>&1; then anti-slop-hook --harness codex --no-budget --require-session; else uvx --from git+https://github.com/jremick/anti-slop anti-slop-hook --harness codex --no-budget --require-session; fi || exit 2"
          }
        ]
      }
    ]
  }
}
```

Pair `PostToolUse` with deterministic tool exit-code logging rather than trusting narrative summaries (raw API GPT-6.2 calls lack Codex's blocker-deception prompt mitigation; see `docs/evidence.md` `OAI-01` and `EXT-13`).

## 3. End-of-turn verification

The installer registers a `Stop` handler so changes committed between edit-tool calls are inspected before the turn ends. Codex can ask for another turn on exit 2. The hook permits a subsequent Stop marked `stop_hook_active` to avoid retry loops. Protect the final check with CI when a merge requires independent enforcement. [Codex hook contracts](https://developers.openai.com/codex/hooks)
