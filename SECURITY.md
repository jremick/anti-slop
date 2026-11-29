# Security policy

## Supported versions

Report security defects affecting `main` or the current `0.9.x` release line. Earlier development releases are unsupported. The v1 hardening changes described on this development branch are unreleased.

## Report a vulnerability

Send the affected version or commit, entry point, observed behavior and impact through GitHub’s private reporting channel. Include a minimal sanitized example if available. Keep credentials and private source out of the report. Expect an initial acknowledgment within 72 hours and a triage update within seven days. [Report privately](https://github.com/jremick/anti-slop/security/advisories/new)

## Security boundaries

Anti-slop checks repository changes made by cooperative agents. The host OS, Git base ref, required CI workflow, installed Action and hook configuration are trust decisions for the operator. Local checks run with the caller's permissions. Command-line overrides, an approval name, and a model provider label cannot authenticate a person. See the README for the enforcement model and known bypasses. [Threat Model & Known Bypasses](README.md#threat-model--known-bypasses)

- Run trusted verification recipes, mutation tests, and auditor commands. These can execute code with access to the runner's files, environment and network. Use an isolated runner with narrowly scoped permissions for external contributions.
- Verification produces an unkeyed SHA-256 checksum. A writer can recompute it. A previously running listener can answer a service check, a terminated run may leave children running, and ignored files can change independently of the Git fingerprint. Inspect service identity and re-run the approved recipe when these distinctions matter.
- Treat spec text, diffs, PR summaries and model output as untrusted. A valid response format and a checked provider-family pair cannot establish the correctness of an audit finding. The auditor CLI may load repository instructions or use external tools.
- Protect the workflow and selected base independently of the proposed change. Review changes to the lock configuration and learned rules as policy changes. The recorded approval name and rule hash do not establish who authorized the change.

## Scope for reports

Report failures of documented protections in the CLI, GitHub Action, hook adapters, mutation workspace, audit parser, verification tools or benchmark isolation. Examples include an out-of-tree write by the mutation engine, command injection in argument handling, unintended disclosure of local data, an accepted malformed audit, or use of untrusted policy when CI is configured to read from its base. Report prompt-injection defects in anti-slop's own audit integration here. Report defects confined to an upstream model or CLI to its vendor.

The historical source fixtures under `benchmarks/sources/` retain their upstream licenses and revisions. Direct vulnerabilities confined to those sources to the upstream project. Ordinary false positives and missed style findings can use the repository’s defect template. [Defect template](.github/ISSUE_TEMPLATE/slop-defect.md)
