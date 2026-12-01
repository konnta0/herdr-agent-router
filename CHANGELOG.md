# Changelog

## Unreleased

### Documentation

- Added a short demo to the README: a screen-recorded GIF (with a static PNG fallback) of task entry in a real Herdr session, ending before the prompt is submitted.

### Development

- Added a GitHub Actions test workflow (`.github/workflows/tests.yml`): push to `main`, pull requests, and manual dispatch run the unittest suite with Python 3.9 on ubuntu-24.04 (pinned because Python 3.9 builds are not published for the Ubuntu 26.04 image behind ubuntu-latest) and Python 3.13 on ubuntu-latest and macos-latest. Actions are pinned to commit SHAs, and the job needs no secrets, services, or agent CLIs.

## v0.2.0

### Features

- Routing now covers four agents: Cursor, Codex, Claude, and Devin. New bundled policies keep the existing Cursor/Codex order and append Claude and Devin as later fallbacks. `--agent`, the home menu, and the candidates display accept all four.
- Routing orders are arbitrary ordered subsets of the four agents, editable in settings with strict validation. Older v1 configs that only mention cursor/codex load unchanged: missing claude/devin agent entries are normalized in memory, existing routing order and quota settings are preserved, and the file is never rewritten at load time.
- Claude quota is fetched through quota-cli's `claude` provider (same external command, no new authentication code). quota-cli 0.4.0 does not support Devin quota, so Devin is always `unknown` with an explicit unsupported reason; `unknownPolicy` applies consistently.
- The approval-wait monitor covers Claude through Herdr's structured state (no new screen-matching fallback).

## v0.1.0

Initial release.

### Features

- Task routing to Cursor CLI / Codex CLI by task type, launched interactively in a regular Herdr pane. Explicit agent selection, dry-run, and per-type priorities configurable.
- Home menu inside Herdr: start tasks, edit and validate settings, install the `prefix+alt+a` keybinding, view quota status and selection candidates.
- Optional quota integration: exclude exhausted agents using `quota-cli` ([pinkpixel-dev/quota](https://github.com/pinkpixel-dev/quota)) and an optional built-in provider that reads Cursor CLI's existing macOS Keychain credential in memory only. Disabled by default; routing works without it.
- Optional approval-wait monitor: per-workspace watch pane distinguishing Herdr's structured input-wait state, a narrow Devin approval-candidate fallback, and undetectable/unknown states. Paginated rows, focus-on-selection, and strictly classified title-only notifications (off by default).

### Major constraints

- Requires Herdr 0.7.5+, Python 3.9+, macOS or Linux. No on-hardware Linux verification yet.
- Task bodies are single-line and appear in the launch command / process information.
- The initial prompt is passed only as a launch argument; the router never injects approval responses, follow-up input, or keystrokes into any CLI. Approvals stay in each CLI's own UI.
- Quota `exhausted` follows the providers' windows (for Cursor, the in-plan allowance) and is not necessarily the service's exact rejection state.
- The approval-wait monitor depends on Herdr's detection rules and screen rendering, so misses and false positives are possible.

See [README.md](README.md) for installation and details.
