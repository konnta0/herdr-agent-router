#!/usr/bin/env python3
"""Select an agent locally; Herdr owns its terminal and lifecycle. Python 3.9+."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid

import monitor
import quota

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ID = "local.agent-router"
# Match Herdr 0.7.5's canonical executable names, not CLI marketing aliases.
AGENTS = {"cursor": "cursor-agent", "codex": "codex", "claude": "claude", "devin": "devin"}
TASKS = ("implement", "bugfix", "refactor", "architecture", "review", "investigation", "general")


class RouterError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def validate_config(config):
    """Strictly validate a parsed config dict; returns it normalized."""
    if not isinstance(config, dict) or config.get("version") != 1:
        raise ValueError("version must be 1")
    if set(config) - {"version", "agents", "routing", "quota"} or not {"version", "agents", "routing"} <= set(config):
        raise ValueError("expected version, agents and routing, with optional quota")
    if (not isinstance(config["agents"], dict) or set(config["agents"]) - set(AGENTS)
            or not {"cursor", "codex"} <= set(config["agents"])):
        raise ValueError("agents must contain cursor and codex, and only known agent names: "
                         + ", ".join(sorted(AGENTS)))
    # Agents missing from an older config (claude/devin in a v1 two-agent
    # file) are normalized in memory to the bundled default; explicit enabled
    # values and routing orders are never rewritten, and the file is untouched.
    for agent in AGENTS:
        settings = config["agents"].get(agent, {"enabled": True})
        if not isinstance(settings, dict) or set(settings) != {"enabled"} or type(settings["enabled"]) is not bool:
            raise ValueError("agents.*.enabled must be a boolean")
        config["agents"][agent] = settings
    routing = config["routing"]
    if not isinstance(routing, dict) or set(routing) != {"default", "policies"}:
        raise ValueError("routing must contain default and policies")
    policies = routing["policies"]
    if not isinstance(policies, dict) or set(policies) - set(TASKS):
        raise ValueError("unknown task policy")
    for order in [routing["default"], *policies.values()]:
        if not isinstance(order, list) or not order or any(not isinstance(a, str) or a not in AGENTS for a in order) or len(set(order)) != len(order):
            raise ValueError("each policy must be a nonempty list of unique agent names")
    quota_section = config.get("quota")
    required = {"enabled", "command", "ttlSeconds", "unknownPolicy"}
    if quota_section is None:
        config["quota"] = {
            "enabled": False,
            "command": quota.DEFAULT_COMMAND,
            "ttlSeconds": quota.DEFAULT_TTL_SECONDS,
            "unknownPolicy": quota.DEFAULT_UNKNOWN_POLICY,
        }
    else:
        if (not isinstance(quota_section, dict) or not required <= set(quota_section)
                or set(quota_section) - required - {"cursorKeychain"}):
            raise ValueError("quota must contain enabled, command, ttlSeconds and unknownPolicy, with optional cursorKeychain")
        if type(quota_section.get("cursorKeychain", False)) is not bool:
            raise ValueError("quota.cursorKeychain must be a boolean")
        if type(quota_section["enabled"]) is not bool:
            raise ValueError("quota.enabled must be a boolean")
        if not isinstance(quota_section["command"], str) or not quota_section["command"].strip():
            raise ValueError("quota.command must be a nonempty string")
        if type(quota_section["ttlSeconds"]) is not int or quota_section["ttlSeconds"] <= 0:
            raise ValueError("quota.ttlSeconds must be a positive integer")
        if quota_section["unknownPolicy"] not in quota.UNKNOWN_POLICIES:
            raise ValueError("quota.unknownPolicy must be allow or deny")
    return config


def load_config(explicit=None):
    path = Path(explicit) if explicit else user_config_path()
    if not explicit and not path.exists():
        path = ROOT / "config.json"
    try:
        return validate_config(json.loads(path.read_text()))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise RouterError("Invalid config {}: {}".format(path, exc)) from exc


def user_config_path(explicit=None):
    """Where the in-Herdr settings editor writes. Never the bundled file."""
    if explicit:
        return Path(explicit)
    directory = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
    if directory:
        return Path(directory) / "config.json"
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "herdr" / "plugins" / "config" / PLUGIN_ID / "config.json"


def _fingerprint(raw):
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


def load_editable_config(path):
    """Return (config dict, fingerprint). Missing file seeds from defaults;
    an invalid existing file is never edited or overwritten."""
    path = Path(path)
    if path.exists():
        raw = path.read_bytes()
        try:
            config = validate_config(json.loads(raw))
        except (ValueError, TypeError, KeyError) as exc:
            raise RouterError("Existing config is invalid; refusing to edit or overwrite {}: {}".format(path, exc))
        return config, _fingerprint(raw)
    config = load_config(ROOT / "config.json")
    return config, None


def _atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(handle, "w") as stream:
            stream.write(data)
        os.replace(temporary, str(path))
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _unique_backup(path):
    stamp = time.strftime("%Y%m%d%H%M%S")
    backup = path.with_name("{}.bak.{}".format(path.name, stamp))
    counter = 1
    while backup.exists():
        backup = path.with_name("{}.bak.{}.{}".format(path.name, stamp, counter))
        counter += 1
    return backup


def save_config(path, config, original_fingerprint):
    """Conflict-checked, backed-up, atomic save. Refuses when the file on
    disk no longer matches what was loaded (changed or deleted)."""
    path = Path(path)
    current = _fingerprint(path.read_bytes()) if path.exists() else None
    if current != original_fingerprint:
        raise RouterError("Config changed since it was loaded; refusing to overwrite " + str(path))
    rendered = json.dumps(config, indent=2, ensure_ascii=False) + "\n"
    try:
        validate_config(json.loads(rendered))
    except (ValueError, TypeError, KeyError) as exc:
        raise RouterError("Refusing to save invalid config: " + str(exc))
    backup = None
    if path.exists():
        backup = _unique_backup(path)
        shutil.copy2(str(path), str(backup))
    _atomic_write(path, rendered)
    return backup


def choose(config, task, override=None, quota_reports=None):
    order = [override] if override else config["routing"]["policies"].get(task, config["routing"]["default"])
    skipped = []
    for agent in order:
        reason = None
        if not config["agents"][agent]["enabled"]:
            reason = "disabled"
        elif not shutil.which(AGENTS[agent]):
            reason = "executable missing (" + AGENTS[agent] + ")"
        elif quota_reports is not None:
            verdict = quota.gate(quota_reports[agent], config["quota"]["unknownPolicy"])
            if verdict != "allow":
                reason = verdict
        if reason is None:
            return agent, skipped
        skipped.append(agent + ": " + reason)
    raise RouterError("No available agent: " + "; ".join(skipped))


def herdr(*args):
    command = [os.environ.get("HERDR_BIN_PATH", "herdr"), *args]
    try:
        proc = subprocess.run(command, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=45)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RouterError("Herdr {}: {}".format(" ".join(args[:2]), exc)) from exc
    try:
        # Herdr 0.7.5 writes API errors to stderr and successes to stdout.
        response = json.loads(proc.stdout or proc.stderr)
    except ValueError:
        raise RouterError("Herdr {} failed: {}".format(" ".join(args[:2]), proc.stderr.strip() or "invalid JSON response"))
    if not isinstance(response, dict):
        raise RouterError("Herdr {} failed: unexpected response shape".format(" ".join(args[:2])))
    error = response.get("error")
    if error is not None and not isinstance(error, dict):
        raise RouterError("Herdr {} failed: malformed error object".format(" ".join(args[:2])))
    if proc.returncode or error:
        error = error or {}
        raise RouterError("Herdr {} failed: {}".format(" ".join(args[:2]), error.get("message") or proc.stderr.strip() or str(error)), error.get("code"))
    result = response.get("result")
    if not isinstance(result, dict):
        raise RouterError("Herdr returned no result")
    return result


def source_pane(explicit=None):
    pane_id = explicit or os.environ.get("ROUTER_SOURCE_PANE") or os.environ.get("HERDR_PANE_ID")
    if pane_id:
        return herdr("pane", "get", pane_id)["pane"]
    # Resolve once, then pin the ID; later focus changes cannot change the target.
    return herdr("pane", "current")["pane"]


def source_directory(pane, explicit=None):
    directory = explicit or pane.get("foreground_cwd") or pane.get("cwd")
    if not directory:
        raise RouterError("Source pane has no working directory; specify --cwd")
    path = Path(directory).expanduser().resolve()
    if not path.is_dir():
        raise RouterError("Working directory does not exist: " + str(path))
    return str(path)


def launch(agent, prompt, source, cwd):
    validate_prompt(prompt)
    name = "router-" + uuid.uuid4().hex[:12]
    try:
        result = herdr("pane", "split", source["pane_id"], "--direction", "right",
                       "--cwd", cwd, "--no-focus")
    except KeyboardInterrupt:
        print("Interrupted while splitting pane {} (cwd {}); a new pane may exist beside it. "
              "No task retry was performed.".format(source["pane_id"], cwd), file=sys.stderr)
        raise
    pane_id = result.get("pane", {}).get("pane_id")
    if not pane_id:
        raise RouterError("Herdr split returned no pane ID; inspect Herdr before retrying")
    try:
        return _start_in_pane(agent, prompt, name, pane_id, cwd)
    except KeyboardInterrupt:
        print("Interrupted while starting {} in pane {}; the task may already be running there. "
              "No task retry was performed.".format(agent, pane_id), file=sys.stderr)
        raise


def _start_in_pane(agent, prompt, name, pane_id, cwd):
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                herdr("agent", "start", name, "--kind", agent, "--pane", pane_id,
                      "--timeout", "30000", "--", "--", prompt)
                break
            except RouterError as exc:
                # This explicit error is returned BEFORE Herdr sends any launch
                # bytes. Newly split login shells can still be initializing.
                if exc.code != "agent_pane_busy" or time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
        # All four CLIs treat `--` as end-of-options and take the initial
        # prompt as a positional operand in interactive mode (devin requires
        # the separator; for claude it also prevents subcommand capture).
        # Passing it at launch lets each CLI handle login/trust before using
        # the task; injecting text after Herdr detection can accidentally
        # answer a trust dialog.
    except RouterError as exc:
        # A timeout may leave a live agent or a submitted prompt. Preserve the
        # terminal and never blindly start a second agent or resubmit the task.
        raise RouterError("{}; inspect pane {}. No task retry was performed.".format(exc, pane_id)) from exc
    try:
        herdr("agent", "focus", pane_id)
    except RouterError as exc:
        print("Agent started in {}. Focus failed: {}".format(pane_id, exc), file=sys.stderr)
    return {"agent": agent, "pane_id": pane_id, "name": name, "cwd": cwd}


def open_input():
    pane = source_pane()
    cwd = source_directory(pane)
    herdr("plugin", "pane", "open", "--plugin", PLUGIN_ID,
          "--entrypoint", "input",
          "--env", "ROUTER_SOURCE_PANE=" + pane["pane_id"],
          "--env", "ROUTER_SOURCE_CWD=" + cwd, "--focus")


def open_watch(pane=None):
    """Open the watch pane split beside the source pane, pinned to its
    workspace. The watch process runs from the plugin root (its scripts are
    relative), so no --cwd is passed; only the workspace ID is handed over."""
    pane = pane or source_pane()
    workspace = monitor.safe_token(pane.get("workspace_id"))
    if workspace is None:
        raise RouterError("Source pane has no workspace ID")
    result = herdr("plugin", "pane", "open", "--plugin", PLUGIN_ID, "--entrypoint", "watch",
                   "--placement", "split", "--target-pane", pane["pane_id"], "--direction", "right",
                   "--env", "ROUTER_WATCH_WORKSPACE=" + workspace, "--focus")
    opened = result.get("plugin_pane", {}).get("pane", {}).get("pane_id")
    return {"watch": opened, "workspace": workspace}


def watch_workspace(explicit=None):
    workspace = explicit or os.environ.get("ROUTER_WATCH_WORKSPACE") or source_pane().get("workspace_id")
    if monitor.safe_token(workspace) is None:
        raise RouterError("Invalid or missing workspace ID")
    return workspace


def _quota_line(agent, state):
    fetched = (" @ " + time.strftime("%H:%M:%S", time.gmtime(state["fetchedAt"]))
               if state.get("fetchedAt") else "")
    text = "  {:7} {:9} {}".format(agent, state["status"], state.get("summary") or "")
    if state["status"] == quota.STATUS_UNKNOWN and state.get("reason"):
        text += " ({})".format(state["reason"])
    return text + fetched + "  [{}]".format(state.get("source"))


def render_quota_status(config, reports):
    lines = ["Quota: {}, unknownPolicy={}, ttl={}s, cursorKeychain={}".format(
        "enabled" if config["quota"]["enabled"] else "disabled",
        config["quota"]["unknownPolicy"], config["quota"]["ttlSeconds"],
        config["quota"].get("cursorKeychain", False))]
    if reports is None:
        lines.append("  disabled — enable via settings or config.json")
    else:
        for agent in AGENTS:
            lines.append(_quota_line(agent, reports[agent]))
    return "\n".join(lines)


def render_candidates(config, reports):
    lines = ["Routing (task → pick; reasons for skipped candidates):"]
    for task in TASKS:
        try:
            agent, skipped = choose(config, task, quota_reports=reports)
            detail = ("; ".join(skipped)) if skipped else ""
            lines.append("  {:13} → {}{}".format(task, agent, "   [" + detail + "]" if detail else ""))
        except RouterError as exc:
            lines.append("  {:13} → none ({})".format(task, exc))
    return "\n".join(lines)


def quota_view(args):
    config = load_config(args.config)
    reports = quota_reports(config, cache_file=args.cache_file)
    print(render_quota_status(config, reports))
    print()
    print(render_candidates(config, reports))
    while True:
        try:
            command = input("\n[r]efresh quota, Enter=back: ").strip().lower()
        except EOFError:
            return
        if command != "r":
            return
        if not config["quota"]["enabled"]:
            print("Quota is disabled; nothing to refresh.")
            continue
        print("Fetching...")
        reports = quota.current_reports(config["quota"], force_refresh=True,
                                        cache_file=args.cache_file)
        print(render_quota_status(config, reports))
        print()
        print(render_candidates(config, reports))


def settings_menu(args):
    path = user_config_path(getattr(args, "config", None))
    config, fingerprint = load_editable_config(path)
    print("Editing {} (changes are validated, backed up, then saved)".format(path))
    while True:
        order = config["routing"]["default"]
        print("\nAgents: [1] cursor.enabled={}  [2] codex.enabled={}  [10] claude.enabled={}  [11] devin.enabled={}".format(
            config["agents"]["cursor"]["enabled"], config["agents"]["codex"]["enabled"],
            config["agents"]["claude"]["enabled"], config["agents"]["devin"]["enabled"]))
        q = config["quota"]
        print("Quota:  [3] enabled={}  [4] unknownPolicy={}  [5] command={}  [6] ttlSeconds={}".format(
            q["enabled"], q["unknownPolicy"], q["command"], q["ttlSeconds"]))
        print("        [9] cursorKeychain={} (macOS: read Cursor CLI sign-in from Keychain)".format(
            q.get("cursorKeychain", False)))
        print("Routing default order: [7] " + " > ".join(order))
        print("Per-task policies: [8] review/change")
        try:
            command = input("[s]ave, Enter=discard and back: ").strip().lower()
        except EOFError:
            return
        if command == "s":
            backup = save_config(path, config, fingerprint)
            print("Saved {}{}".format(path, " (backup: {})".format(backup) if backup else ""))
            return
        if command == "":
            return
        try:
            _apply_setting(config, command)
        except RouterError as exc:
            print(exc)


def _parse_order_input(text):
    """Strictly parse a whitespace/comma separated order into unique agent
    names. Partial lists are allowed; unknown or repeated names are errors."""
    tokens = [token for token in re.split(r"[\s,]+", text.strip()) if token]
    if not tokens:
        raise RouterError("order must not be empty")
    unknown = [token for token in tokens if token not in AGENTS]
    if unknown:
        raise RouterError("unknown agent(s): {} (choose from {})".format(
            ", ".join(sorted(set(unknown))), ", ".join(sorted(AGENTS))))
    if len(set(tokens)) != len(tokens):
        raise RouterError("order must not repeat agents")
    return tokens


def _apply_setting(config, command):
    if command == "1":
        config["agents"]["cursor"]["enabled"] = not config["agents"]["cursor"]["enabled"]
    elif command == "2":
        config["agents"]["codex"]["enabled"] = not config["agents"]["codex"]["enabled"]
    elif command == "10":
        config["agents"]["claude"]["enabled"] = not config["agents"]["claude"]["enabled"]
    elif command == "11":
        config["agents"]["devin"]["enabled"] = not config["agents"]["devin"]["enabled"]
    elif command == "3":
        config["quota"]["enabled"] = not config["quota"]["enabled"]
    elif command == "4":
        config["quota"]["unknownPolicy"] = (
            "deny" if config["quota"]["unknownPolicy"] == "allow" else "allow")
    elif command == "5":
        value = input("quota.command [{}]: ".format(config["quota"]["command"])).strip()
        if value:
            config["quota"]["command"] = value
    elif command == "6":
        value = input("quota.ttlSeconds [{}]: ".format(config["quota"]["ttlSeconds"])).strip()
        if value:
            try:
                ttl = int(value)
            except ValueError:
                raise RouterError("ttlSeconds must be a positive integer")
            if ttl <= 0:
                raise RouterError("ttlSeconds must be a positive integer")
            config["quota"]["ttlSeconds"] = ttl
    elif command == "7":
        current = config["routing"]["default"]
        try:
            value = input("default order [{}] (space/comma separated, subset allowed; Enter=keep): ".format(
                " ".join(current))).strip()
        except EOFError:
            return  # Ctrl+D cancels the edit, like the policy menu.
        if value:
            config["routing"]["default"] = _parse_order_input(value)
    elif command == "8":
        _policy_menu(config)
    elif command == "9":
        config["quota"]["cursorKeychain"] = not config["quota"].get("cursorKeychain", False)
    else:
        raise RouterError("Unknown setting: " + command)


def _policy_menu(config):
    while True:
        print("\nTask policies (task > first choice > fallback):")
        for task in TASKS:
            order = config["routing"]["policies"].get(task, config["routing"]["default"])
            inherited = "" if task in config["routing"]["policies"] else " (default)"
            print("  {}: {}{}".format(task, " > ".join(order), inherited))
        try:
            task = input("Task to edit (Enter=back): ").strip()
        except EOFError:
            return
        if not task:
            return
        if task not in TASKS:
            print("Unknown task: " + task)
            continue
        current = config["routing"]["policies"].get(task, config["routing"]["default"])
        try:
            value = input("{} order [{}] (space/comma separated, subset allowed; "
                          "'-' = inherit default, Enter = keep): ".format(task, " ".join(current))).strip()
        except EOFError:
            continue
        if not value:
            continue
        if value == "-":
            config["routing"]["policies"].pop(task, None)
            continue
        try:
            config["routing"]["policies"][task] = _parse_order_input(value)
        except RouterError as exc:
            print(exc)


KEYBINDING_KEY = "prefix+alt+a"
KEYBINDING_ACTION = PLUGIN_ID + ".run"
KEYBINDING_BLOCK = ('[[keys.command]]\nkey = "{}"\ntype = "plugin_action"\n'
                    'command = "{}"\ndescription = "Route a task"\n').format(
                        KEYBINDING_KEY, KEYBINDING_ACTION)


def herdr_config_path():
    if os.environ.get("HERDR_CONFIG_PATH"):
        return Path(os.environ["HERDR_CONFIG_PATH"])
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "herdr" / "config.toml"


def _config_check(candidate):
    env = dict(os.environ)
    env["HERDR_CONFIG_PATH"] = str(candidate)
    command = [os.environ.get("HERDR_BIN_PATH", "herdr"), "config", "check"]
    try:
        proc = subprocess.run(command, env=env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RouterError("herdr config check failed to run: {}".format(exc))
    detail = proc.stdout.strip().splitlines()
    return proc.returncode == 0, detail[0] if detail else ""


def _strip_toml_comments(text):
    """Remove # comments so commented-out bindings don't count as real.
    Handles basic/literal strings (incl. escapes) and triple-quoted blocks."""
    result = []
    i, size = 0, len(text)
    while i < size:
        if text.startswith('"""', i) or text.startswith("'''", i):
            quote = text[i:i + 3]
            end = text.find(quote, i + 3)
            if end == -1:
                result.append(text[i:])
                break
            result.append(text[i:end + 3])
            i = end + 3
        elif text[i] in "\"'":
            quote = text[i]
            j = i + 1
            while j < size:
                if text[j] == "\\" and quote == '"':
                    j += 2
                    continue
                if text[j] == quote:
                    break
                j += 1
            result.append(text[i:j + 1] if j < size else text[i:])
            i = j + 1
        elif text[i] == "#":
            end = text.find("\n", i)
            if end == -1:
                break
            result.append("\n")
            i = end + 1
        else:
            result.append(text[i])
            i += 1
    return "".join(result)


def install_keybinding(args, confirm=True):
    target = herdr_config_path()
    original = target.read_bytes() if target.exists() else None
    fingerprint = _fingerprint(original)
    text = original.decode() if original is not None else ""
    effective = _strip_toml_comments(text)
    if '"{}"'.format(KEYBINDING_ACTION) in effective:
        print("Keybinding already installed in " + str(target))
        return
    if '"{}"'.format(KEYBINDING_KEY) in effective:
        raise RouterError("Key {} is already bound in {}; pick another key or edit it manually".format(
            KEYBINDING_KEY, target))
    candidate_text = text + ("" if not text or text.endswith("\n") else "\n") + "\n" + KEYBINDING_BLOCK
    with tempfile.TemporaryDirectory() as directory:
        candidate = Path(directory) / "config.toml"
        candidate.write_text(candidate_text)
        ok, detail = _config_check(candidate)
    if not ok:
        raise RouterError("herdr config check rejected the updated config ({}); nothing was saved".format(detail))
    if confirm:
        try:
            answer = input("Add {} → {} to {}? [y/N] ".format(
                KEYBINDING_KEY, KEYBINDING_ACTION, target)).strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print("Not installed.")
            return
    current = _fingerprint(target.read_bytes()) if target.exists() else None
    if current != fingerprint:
        raise RouterError("Herdr config changed while validating; nothing was saved")
    backup = None
    if target.exists():
        backup = _unique_backup(target)
        shutil.copy2(str(target), str(backup))
    _atomic_write(target, candidate_text)
    print("Installed{}".format(" (backup: {})".format(backup) if backup else ""))
    ok, detail = _server_reload()
    if ok:
        print("Reloaded Herdr config — {} is active.".format(KEYBINDING_KEY))
    else:
        print("Saved, but activation failed ({}). Run `herdr server reload-config` manually.".format(
            detail or "no detail"))


def _server_reload():
    command = [os.environ.get("HERDR_BIN_PATH", "herdr"), "server", "reload-config"]
    env = dict(os.environ)
    env.pop("HERDR_CONFIG_PATH", None)
    try:
        proc = subprocess.run(command, env=env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    detail = proc.stdout.strip().splitlines()
    return proc.returncode == 0, detail[0] if detail else ""


def interactive(args):
    if not sys.stdin.isatty():
        raise RouterError("Interactive mode requires a terminal")
    print("Local Agent Router — Ctrl+C cancels\n")
    while True:
        try:
            choice = input("[t]ask route  [w]atch  [q]uota  [s]ettings  [k]eybinding  [x]exit > ").strip().lower()
        except EOFError:
            return {"exit": "eof"}
        if choice in ("x", "exit", ""):
            return {"exit": choice or "enter"}
        try:
            if choice in ("t", "task"):
                print(" / ".join(TASKS))
                task = input("Task type [general]: ").strip() or "general"
                if task not in TASKS:
                    raise RouterError("Unknown task type: " + task)
                agent = input("Agent [auto / cursor / codex / claude / devin]: ").strip() or "auto"
                if agent not in ("auto", *AGENTS):
                    raise RouterError("Unknown agent: " + agent)
                prompt = input("Task: ")
                validate_prompt(prompt)
            elif choice in ("w", "watch"):
                return open_watch()
            elif choice in ("q", "quota"):
                quota_view(args)
                continue
            elif choice in ("s", "settings"):
                settings_menu(args)
                continue
            elif choice in ("k", "keybinding"):
                install_keybinding(args)
                continue
            else:
                print("Unknown choice: " + choice)
                continue
        except RouterError as exc:
            print(exc)
            continue
        return run_task(args, task, prompt, None if agent == "auto" else agent)


def quota_reports(config, force_refresh=False, cache_file=None):
    if not config["quota"]["enabled"]:
        return None
    return quota.current_reports(config["quota"], force_refresh=force_refresh,
                                 cache_file=cache_file)


def validate_prompt(prompt):
    """Herdr rejects argv containing control characters (char::is_control in
    start_agent), so the task text must be one line with no control chars."""
    if not prompt.strip():
        raise RouterError("Task must not be empty")
    bad = sorted({unicodedata.name(c, "U+{:04X}".format(ord(c)))
                  for c in prompt if unicodedata.category(c) == "Cc"})
    if bad:
        raise RouterError("Task prompt must be one line; control characters "
                          "are rejected by Herdr (found: {})".format(", ".join(bad)))


def run_task(args, task, prompt, override):
    validate_prompt(prompt)
    config = load_config(args.config)
    reports = quota_reports(config, cache_file=getattr(args, "cache_file", None))
    agent, skipped = choose(config, task, override, reports)
    if args.dry_run:
        result = {"agent": agent, "task": task, "skipped": skipped}
        if reports is not None:
            result["quota"] = {name: {"status": state["status"], "summary": state["summary"]}
                               for name, state in reports.items()}
        return result
    for reason in skipped:
        print("Skipped " + reason, file=sys.stderr)
    pane = source_pane(args.source_pane)
    cwd = source_directory(pane, args.cwd or os.environ.get("ROUTER_SOURCE_CWD"))
    return launch(agent, prompt, pane, cwd)


def quota_status(args):
    config = load_config(args.config)
    if not config["quota"]["enabled"]:
        raise RouterError("Quota feature is disabled in config (quota.enabled is false)")
    reports = quota.current_reports(config["quota"], force_refresh=args.refresh,
                                    cache_file=args.cache_file)
    return {"agents": reports, "cacheFile": str(quota.cache_path(args.cache_file))}


def _interval(value):
    try:
        return monitor.valid_interval(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("open", help="Open task input from a Herdr plugin action")
    quota_sub = subs.add_parser("quota", help="Show or refresh cached quota states")
    quota_sub.add_argument("--config", help="Explicit JSON config path")
    quota_sub.add_argument("--cache-file", help="Quota cache path (otherwise the state dir)")
    quota_sub.add_argument("--refresh", action="store_true", help="Fetch now, ignoring the cache TTL")
    keys_sub = subs.add_parser("setup-keys", help="Install the Herdr keybinding for the router")
    keys_sub.add_argument("--yes", action="store_true", help="Install without the confirmation prompt")
    settings_sub = subs.add_parser("settings", help="Edit the user config (interactive)")
    settings_sub.add_argument("--config", help="Explicit JSON config path")
    subs.add_parser("open-watch", help="Open the approval-wait watch pane beside the source pane")
    watch_sub = subs.add_parser("watch", help="Watch one workspace for agents waiting for input")
    watch_sub.add_argument("--workspace", help="Workspace ID (otherwise the source pane's workspace)")
    watch_sub.add_argument("--interval", type=_interval, default=monitor.DEFAULT_INTERVAL,
                           help="Seconds between polls (finite, minimum 1)")
    watch_sub.add_argument("--notify", action="store_true", help="Title-only Herdr notification on new waits")
    watch_sub.add_argument("--once", action="store_true", help="Poll once and print JSON")
    for command in ("run", "interactive"):
        sub = subs.add_parser(command)
        sub.add_argument("--config", help="Explicit JSON config path")
        sub.add_argument("--source-pane", help="Source pane ID (otherwise Herdr context)")
        sub.add_argument("--cwd", help="Working directory (otherwise source pane directory)")
        sub.add_argument("--cache-file", help="Quota cache path (otherwise the state dir)")
        sub.add_argument("--dry-run", action="store_true", help="Select only, without contacting Herdr")
        if command == "run":
            sub.add_argument("--agent", choices=AGENTS)
            sub.add_argument("--task", choices=TASKS)
            sub.add_argument("words", nargs="+", help="[task type] prompt; use --task to avoid ambiguity")
    args = parser.parse_args()
    try:
        if args.command == "open":
            open_input()
        elif args.command == "quota":
            print(json.dumps(quota_status(args), ensure_ascii=False))
        elif args.command == "setup-keys":
            install_keybinding(args, confirm=sys.stdin.isatty() and not args.yes)
        elif args.command == "settings":
            if not sys.stdin.isatty():
                raise RouterError("settings requires a terminal")
            settings_menu(args)
        elif args.command == "open-watch":
            print(json.dumps(open_watch(), ensure_ascii=False))
        elif args.command == "watch":
            workspace = watch_workspace(args.workspace)
            if args.once:
                print(json.dumps(monitor.snapshot(workspace), ensure_ascii=False))
            elif not sys.stdin.isatty():
                raise RouterError("watch requires a terminal (use --once for JSON)")
            else:
                monitor.run(workspace, args.interval, args.notify)
        elif args.command == "interactive":
            print(json.dumps(interactive(args), ensure_ascii=False))
        else:
            words = args.words
            task = args.task
            # An explicit --task wins: never reclassify the prompt's first word.
            if task is None and len(words) > 1 and words[0] in TASKS:
                task, words = words[0], words[1:]
            print(json.dumps(run_task(args, task or "general", " ".join(words), args.agent), ensure_ascii=False))
    except monitor.WatchError as exc:
        print("Router: watch failed ({})".format(exc), file=sys.stderr)
        return 1
    except (RouterError, KeyError) as exc:
        print("Router: " + str(exc), file=sys.stderr)
        if args.command == "interactive" or (args.command == "watch" and sys.stdin.isatty()):
            try:
                input("Press Enter to close. Inspect any reported agent pane before retrying.")
            except (EOFError, KeyboardInterrupt):
                pass
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
