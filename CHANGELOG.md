# Changelog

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
