# Herdr Local Agent Router

An independent Herdr plugin that picks Cursor CLI, Codex CLI, Claude Code, or Devin CLI by task type and launches it in interactive mode in a regular Herdr pane. Execution, approvals, follow-up input, and session management are left to Herdr and each CLI.

No external classification API, no worktree creation, no automatic handoff. An optional quota integration can automatically exclude exhausted agents. It is disabled by default; without it, selection follows only the per-task-type priorities.

## Demo

![Task entry in a fresh Herdr session: choose a task type, an agent, and enter a prompt.](assets/demo/router-demo.gif)

Task entry in a fresh Herdr session: choosing a task type and an agent, then typing a prompt. The clip ends before the prompt is submitted — no agent launch or response is shown. ([static image](assets/demo/task-entry.png))

## Requirements

- macOS / Linux, Herdr 0.7.5 or later
- Python 3.9 or later (standard library only)
- Git (used to fetch the repository at install time)
- At least one authenticated agent CLI. The canonical executables expected by Herdr 0.7.5 are `cursor-agent`, `codex`, `claude`, and `devin` (Cursor's `agent` alias alone is not enough).
- The CLIs must be visible on the PATH of both the plugin and the Herdr server
- (Optional) quota-cli, if you want the quota integration. See "Quota integration"

## Installation

Install from GitHub. `--ref` pins the version.

```sh
herdr plugin install konnta0/herdr-agent-router --ref v0.2.0
```

If the repository is private, installation requires read access to the repository and Git HTTPS authentication for github.com (separate from GitHub CLI authentication, which does not configure Git's credential helper). If you are already authenticated with GitHub CLI, the following configures Git's credential helper:

```sh
gh auth setup-git --hostname github.com
```

After installation, invoke the actions:

```sh
herdr plugin action invoke local.agent-router.run      # route a task
herdr plugin action invoke local.agent-router.watch    # optional: approval-wait monitor
```

A keybinding (`prefix+alt+a` to launch) can be installed from the home menu's `k` key (see below).

If you already registered `local.agent-router` with `herdr plugin link`, run `herdr plugin unlink local.agent-router` first and then install from GitHub. Unlinking does not remove the user config or state; they carry over.

For future versions, install again with a different `--ref`. Installation alone does not change existing Herdr settings or quota-cli configuration. The quota integration is an optional add-on; standard routing works without it.

## Using from Herdr

`herdr plugin action invoke local.agent-router.run` (or the keybinding you installed) opens an input overlay that acts as a home menu:

| Key | Function |
| --- | --- |
| `t` | Start a task. Enter type, agent (auto / cursor / codex / claude / devin), and the task body, then launch |
| `w` | Open the approval-wait monitor in a right split and close the home menu |
| `q` | Show quota status and selection candidates. `r` refreshes manually |
| `s` | Edit and save settings |
| `k` | Install the keybinding |
| `x` / Enter | Exit |

The task body is a single line. Herdr 0.7.5 rejects control characters in `agent start` arguments, so a body containing control characters fails before any pane is created. The body is passed as each CLI's initial prompt argument, and the CLI starts in a regular pane on the right. The input overlay closes and you interact with the CLI directly afterwards. Ctrl+C cancels the input.

An earlier design passed the initial prompt later via `agent prompt`; it was abandoned because Herdr 0.7.5 also considers Cursor's Workspace Trust screen ready for input. As a launch argument, the CLI itself can handle trust confirmation and authentication before processing the body. The router never sends approval keys. All four CLIs treat `--` as end-of-options and accept the initial prompt as a positional operand in interactive mode (devin requires the separator; for claude it also prevents subcommand capture), so the same argv shape is used for every agent. Non-interactive print modes are never used.

The keybinding can be installed from the menu's `k` (or `python3 scripts/router.py setup-keys` in a source checkout). It appends the following block to the existing `config.toml`; instead of rewriting the original file directly, it first validates a candidate file with `herdr config check` pointed at it via `HERDR_CONFIG_PATH`. If the TOML is invalid or the key conflicts, nothing is saved. Only on success does it back up the original, atomically replace it, and run `herdr server reload-config` (if only activation fails, it reports that the file was saved). Commented-out lines are not mistaken for existing bindings. If the original file changes during installation, the process aborts as a conflict.

```toml
[[keys.command]]
key = "prefix+alt+a"
type = "plugin_action"
command = "local.agent-router.run"
description = "Route a task"
```

To add it manually, write the same block into `config.toml` and run `herdr server reload-config`.

Plugin actions run in the directory registered at install/link time. The router captures the calling pane's ID and its foreground CWD (falling back to the pane CWD) and passes them explicitly to the new pane. It does not depend on focus changes or the `terminal.new_cwd` setting.

## Approval-wait monitor (optional)

An optional watch view, independent from launch-target selection. Open it with the home menu's `w` or the plugin action `local.agent-router.watch` (`herdr plugin action invoke local.agent-router.watch`); it opens as a split pane to the right of the calling pane. The watched workspace is pinned to whichever workspace the calling pane belonged to when the monitor was opened. It polls every 2 seconds and stops when you close the pane or press `x` (no resident process).

The monitor UI currently uses Japanese labels; the categories below are described by their English meanings.

| Category (English meaning) | What it means |
| --- | --- |
| Input wait (Herdr) | Herdr's structured `agent_status` is `blocked`. This is Herdr's input-wait verdict, not an assertion that an approval is pending |
| Approval candidate (inferred) | Devin-only fallback. Herdr reports idle/unknown, but the bottom detection lines show Devin's permission picker (an Allow row, a Deny row, and the "↑↓ select … confirm … esc cancel" footer at the very bottom) |
| Unknown | The list or screen could not be read, or a pane has not been re-read after a state change or expiry. A prior wait is not treated as cleared |
| Undetectable | Herdr reports `unknown` and no fallback applies |

- Rows are shown 20 per page with total count, visible range, and page number. `>` / `next` and `<` / `prev` move between pages; row numbers refer to the visible page. If the list shrinks and the page becomes invalid, it is corrected to a valid page. The `--once` JSON output is not paginated and returns every row.
- Entering a row number moves focus to that pane (`agent focus`). Nothing else is ever sent: no keys, no prompts, no approvals, no Bypass. Approvals happen in each CLI's own screen.
- `n` toggles notifications (default OFF; `--notify` on the CLI). When a new wait starts, it emits a single `herdr notification show` whose title contains only the category, pane ID, and agent kind — never the body or screen text. Within the same wait there is no re-notification even if the seq changes; a new wait after a clear notifies again. Notifications cover every new wait, not just the visible page.
- The notification result is strictly validated from the response's `shown` / `reason` and shown as a fixed classification. "Notification shown (Herdr)" means Herdr reported accepting the toast; it does not guarantee OS delivery. "Suppressed" means Herdr reported not showing it, with reason `disabled` (notifications disabled), `rate_limited` (frequency limited), `no_foreground_client` (no foreground client to display in), or `busy` (display target unresponsive). "Failed" covers execution failure, malformed responses, inconsistent `shown`/`reason`, and responses carrying an error — cases neither success nor suppression can be asserted. Raw output and error messages are never displayed. There is no automatic retry on failure.
- "Gone" is reported only when a complete list no longer contains the pane. Read errors or malformed lists never mark panes gone or cleared.
- Screen text is matched in memory and discarded immediately; it is never kept in the display, notifications, errors, or files. Credentials and task bodies are never handled. Pane IDs and similar values received from Herdr are displayed only with allow-listed characters; anything containing control characters is rejected as malformed.
- `herdr agent list` is capped at 10 seconds / 4MB, screen reads at 5 seconds / 64KB, and diagnostics are fixed classifications (such as `timeout`) only.

From a source checkout, the monitor can also run as a plain CLI:

```sh
sh scripts/route.sh watch                          # watch the current pane's workspace (needs a terminal)
sh scripts/route.sh watch --workspace wR --once    # judge once and print JSON
```

Limitations:

- Duplicate-notification suppression is per monitor process. Opening several watch panes means each one notifies.
- Detection depends on Herdr's rules and screen rendering, so misses and false positives are possible. In particular, if the screen stays unchanged while the agent moves on to its next approval request, or a wait is shorter than the 2-second interval, it may not be detected or notified as a new wait.
- The approval candidate is a narrow match against Devin's current UI. If the rendering changes, detection stops working. Cursor / Codex / Claude use only Herdr's structured state.

## CLI usage

The `sh scripts/route.sh …` and `python3 scripts/router.py …` examples in this README are written for execution inside a source checkout (a `git clone`d directory). When using only the GitHub installation, the action invocations and home menu cover the same features.

```sh
sh scripts/route.sh run implement "implement the auth API"
sh scripts/route.sh run review "review this change"
sh scripts/route.sh run --agent codex "investigate the DB design"
sh scripts/route.sh run --task investigation "investigate the root cause"
sh scripts/route.sh run --dry-run review "show the selection only"
sh scripts/route.sh quota            # show quota status
sh scripts/route.sh quota --refresh  # bypass the cache and re-fetch
```

When running outside Herdr, pass `--source-pane w1:p1`; otherwise the current pane reported by Herdr is fetched once. `--cwd /absolute/path` sets the working directory. `--dry-run` does not contact Herdr and only checks CLI presence and policy (plus quota state, if enabled). If the body starts with `-`, precede it with `--`.

When `--task` is given explicitly, a leading task-type word in the body is not reinterpreted as the task type. Without `--task`, a leading task-type word is interpreted as the type.

## Selection and configuration

| Type | Candidate order |
| --- | --- |
| implement / bugfix / refactor / general | Cursor → Codex → Claude → Devin |
| architecture / review / investigation | Codex → Cursor → Claude → Devin |

Routing orders are arbitrary ordered subsets of the four agents: the settings menu accepts space/comma separated orders for the default and per-task policies with strict validation, and older v1 configs that only mention cursor/codex keep their exact order (missing claude/devin agent entries are normalized in memory to the bundled default; the file is never rewritten at load time).

An explicit agent selection targets only that agent; if it is disabled, not installed, or exhausted, the command exits with the reason. It never silently switches to another agent. Automatic selection skips disabled, missing, or quota-exhausted candidates with reasons and moves to the next one. The task body is never sent anywhere for classification.

Configuration precedence: `--config PATH` → `HERDR_PLUGIN_CONFIG_DIR/config.json` → `~/.config/herdr/plugins/config/local.agent-router/config.json` (`XDG_CONFIG_HOME` honored) → the bundled [config.json](config.json). JSON was chosen over the YAML of the original design so it loads with no extra dependencies. Unknown configuration keys are errors.

The menu's `s` (or `python3 scripts/router.py settings` in a source checkout) edits agent enablement (`1`/`2` cursor/codex, `10`/`11` claude/devin), the default routing order (`7`) and per-type priorities (`8`) as arbitrary ordered subsets, and quota's enabled flag, `unknownPolicy`, command, and TTL (`3`-`6`, `9`), all inside Herdr. Saving writes `config.json` in the user config directory; if the existing file changed or was deleted since it was read, the save is refused, and a corrupt file refuses editing entirely. Content passes strict validation, then a timestamped backup (numbered within the same second) is taken and the file is atomically replaced via a temporary file.

```sh
herdr plugin config-dir local.agent-router
# copy config.json into the printed directory and edit it (manual editing works too)
```

## Quota integration

Quota fetching is isolated behind a provider boundary and is disabled by default. The standard source is an external command: `quota-cli` (written in Rust) from Pink Pixel's [quota](https://github.com/pinkpixel-dev/quota) project. quota-cli uses the credentials each CLI has already saved, read-only; the router itself never touches credentials. Its `claude` provider reads the locally stored Claude Code token the same way, so Claude quota works through the same external command with no additional authentication code in the router. quota-cli 0.4.0 does not support Devin quota, so Devin is always `unknown` with an explicit unsupported reason; `unknownPolicy` applies to it consistently. Additionally, an optional built-in provider reads Cursor CLI's existing authentication from the macOS Keychain (`cursorKeychain`, disabled by default). On this path, a child process of the router reads the existing credential and uses it in memory only. It never collects, displays, stores, or refreshes credentials.

```sh
cargo install quota-cli --version 0.4.0 --locked   # prebuilt binaries are Linux/Windows; macOS builds via cargo
```

The `quota` section of config.json (all keys except `cursorKeychain` are required):

```json
"quota": {
  "enabled": true,
  "command": "quota-cli",
  "ttlSeconds": 300,
  "unknownPolicy": "allow",
  "cursorKeychain": false
}
```

| Key | Meaning |
| --- | --- |
| `enabled` | Enables the quota integration. When false, selection is policy-only |
| `command` | Quota command (run as `usage --json` via argv, capped at 25 seconds with an output-size limit) |
| `ttlSeconds` | Cache TTL in seconds. When a 0% window's reset passes, a refresh happens even within the TTL |
| `unknownPolicy` | `allow` (default): keep candidates whose state is unknown. `deny`: exclude them |
| `cursorKeychain` | Optional, default false. When true, Cursor's quota is read from the existing credential in the macOS Keychain (see below). Existing configs that omit it keep working |

States are `available` / `exhausted` / `unknown`. If any reported window has 0% left, the agent is treated as exhausted and excluded. Note that 0% is quota-cli's integer rounding and can include up to 0.5% remaining, so it is not necessarily the service's exact rejection state (a fail-safe choice to avoid boundary misses). Missing command, missing authentication, timeouts, malformed output, and unreported providers are all `unknown`; exhaustion is never guessed. Remaining percentages are not compared across services.

The cache is written atomically to `quota-cache.json` under `HERDR_PLUGIN_STATE_DIR` / `HERDR_PLUGIN_CONFIG_DIR` (or `~/.cache/herdr-agent-router` when unset). It records the sources (command and extra providers), fetch time, normalized quota data, and per-provider failure reasons — never credentials. A cache whose source configuration changed, a corrupt cache, or one dated in the future automatically triggers a re-fetch; fetch failures are unknown. Refresh manually via menu `q` → `r` or `route.sh quota --refresh`.

### Cursor (macOS Keychain)

Cursor's macOS `cursor-agent` stores its authentication in the Keychain and does not create the `~/.config/cursor/auth.json` that quota-cli reads, so quota-cli alone reports Cursor as `unknown`. Setting `cursorKeychain: true` (menu `s` → `9`) makes the router fetch Cursor's quota as follows. Codex is still fetched via quota-cli (`~/.codex/auth.json`).

- The whole fetch runs in a dedicated child process (`scripts/quota.py cursor-worker`). If the fetch does not finish within 25 seconds of starting, the router force-kills the child and reports Cursor as unknown; a fetch that completes in time is unaffected. The child returns only a normalized quota record or a classified error; the token never leaves the child (argv, output, and the router itself never see it).
- The child reads exactly one item with `/usr/bin/security find-generic-password -s cursor-access-token -a cursor-user -w` — the one Cursor CLI saved. It does not enumerate the Keychain. This read is capped at 10 seconds / 16KB.
- The token is used in memory for a single request, never displayed, logged, cached, or written to a file. It is never refreshed or rotated. If expired, no request is made and the state is unknown.
- The request target is pinned to the same `https://cursor.com/api/usage-summary` quota-cli uses. Non-HTTPS, other hosts, and other ports are refused, and redirects are not followed (so the authentication cookie cannot leak to another host). The HTTP 10 seconds is a per-socket-operation cap (connect, each read), not a whole-request cap; the whole-request cap including slow DNS or trickling bodies is the 25 seconds above. The response body is capped at 1MB.
- Normalization matches quota-cli: `individualUsage.plan.totalPercentUsed` is converted to a single `Plan` window's remaining percentage, and reset is `billingCycleEnd`.
- A missing Keychain item, lock, or denial; HTTP 401/403 (re-sign-in required); other HTTP failures; and malformed responses are all `unknown`. Diagnostics show only the HTTP status and a classification, never response bodies or headers.
- When enabled, Cursor is judged only via the Keychain path; quota-cli's Cursor result is not used.

Caveat: Cursor's `Plan` window is the in-plan allowance of the billing cycle. In practice, after the in-plan allowance is used up and `totalPercentUsed` reaches 100, a separate bonus allowance continues to be consumed. So `exhausted` means "the in-plan allowance is used up", not necessarily that Cursor rejects requests. If you want a Cursor that used up its in-plan allowance to remain a candidate, disable `cursorKeychain`.

When startup fails, the pane already created is left in place and its ID is reported. Even on timeout the agent may already be running, so there is no automatic retry and no fallback to the next candidate. The single exception is `agent_pane_busy` during new-shell initialization, which Herdr returns before anything starts; the same candidate and pane are retried for up to 10 seconds. If a CLI trust-confirmation or login screen appears, handle it in that pane. A failure only in focus movement is treated as a successful launch and the pane ID is returned. If you cancel with Ctrl+C while waiting for startup, the created pane ID is shown (or the source pane ID and working directory if the split itself was interrupted and the ID is unknown) and the command exits with code 130. Because the task may already be running, there is no retry, no agent switch, and no pane termination.

## Development (source checkout)

For development, register the checked-out directory directly:

```sh
herdr plugin link .
herdr plugin action invoke local.agent-router.run
```

`herdr plugin unlink local.agent-router` removes the registration (user config and state are kept).

Run the tests (the same command CI uses; no dependencies beyond the standard library):

```sh
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

The fixtures cover policy, explicit selection, candidate exclusion, config validation, working-directory inheritance, prompt preservation, duplicate-launch prevention on startup failure, and the quota exhaustion/unknown/cache/timeout paths. They do not depend on external services or real contracts.

GitHub Actions (`.github/workflows/tests.yml`) runs this suite on pushes to `main`, pull requests, and manual dispatch, across Python 3.9 (minimum supported) on ubuntu-24.04 — pinned because Python 3.9 builds are not published for Ubuntu 26.04, the current ubuntu-latest — and Python 3.13 on ubuntu-latest and macos-latest. No secrets, services, or agent CLIs are involved.

## Known limitations

- The task body is passed as a CLI argument, so it appears in the launch command and process information.
- The task body is a single line. Because Herdr 0.7.5 rejects control characters in `agent start` arguments before launch, bodies with newlines or tabs fail in the router before any pane is created (no whitespace conversion, no later input via `agent prompt`).
- Providers quota-cli cannot fetch (unauthenticated, etc.) are unknown; the distinction from exhausted is visible in the status display.
- No on-hardware Linux verification has been done.
- Launched panes are not monitored by the router itself. Approval-wait visibility exists only while the optional approval-wait monitor is open.

References: [Herdr plugin specification](https://herdr.dev/tui/docs/plugins/), [CLI reference](https://herdr.dev/tui/docs/cli/). The implementation prefers the local Herdr 0.7.5 help and bundled API schema.
