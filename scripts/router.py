#!/usr/bin/env python3
"""Select an agent locally; Herdr owns its terminal and lifecycle. Python 3.9+."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid

import quota

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ID = "local.agent-router"
# Match Herdr 0.7.5's canonical executable names, not CLI marketing aliases.
AGENTS = {"cursor": "cursor-agent", "codex": "codex"}
TASKS = ("implement", "bugfix", "refactor", "architecture", "review", "investigation", "general")


class RouterError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def load_config(explicit=None):
    directory = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
    path = Path(explicit) if explicit else (
        Path(directory) / "config.json" if directory else ROOT / "config.json"
    )
    if not explicit and not path.exists():
        path = ROOT / "config.json"
    try:
        config = json.loads(path.read_text())
        if not isinstance(config, dict) or config.get("version") != 1:
            raise ValueError("version must be 1")
        if set(config) - {"version", "agents", "routing", "quota"} or not {"version", "agents", "routing"} <= set(config):
            raise ValueError("expected version, agents and routing, with optional quota")
        if not isinstance(config["agents"], dict) or set(config["agents"]) != set(AGENTS):
            raise ValueError("agents must contain cursor and codex")
        for agent in AGENTS:
            settings = config["agents"][agent]
            if not isinstance(settings, dict) or set(settings) != {"enabled"} or type(settings["enabled"]) is not bool:
                raise ValueError("agents.*.enabled must be a boolean")
        routing = config["routing"]
        if not isinstance(routing, dict) or set(routing) != {"default", "policies"}:
            raise ValueError("routing must contain default and policies")
        policies = routing["policies"]
        if not isinstance(policies, dict) or set(policies) - set(TASKS):
            raise ValueError("unknown task policy")
        for order in [routing["default"], *policies.values()]:
            if not isinstance(order, list) or not order or any(not isinstance(a, str) or a not in AGENTS for a in order) or len(set(order)) != len(order):
                raise ValueError("each policy must be a nonempty list of unique cursor/codex names")
        quota_section = config.get("quota")
        if quota_section is None:
            config["quota"] = {
                "enabled": False,
                "command": quota.DEFAULT_COMMAND,
                "ttlSeconds": quota.DEFAULT_TTL_SECONDS,
                "unknownPolicy": quota.DEFAULT_UNKNOWN_POLICY,
            }
        else:
            if not isinstance(quota_section, dict) or set(quota_section) != {"enabled", "command", "ttlSeconds", "unknownPolicy"}:
                raise ValueError("quota must contain enabled, command, ttlSeconds and unknownPolicy")
            if type(quota_section["enabled"]) is not bool:
                raise ValueError("quota.enabled must be a boolean")
            if not isinstance(quota_section["command"], str) or not quota_section["command"].strip():
                raise ValueError("quota.command must be a nonempty string")
            if type(quota_section["ttlSeconds"]) is not int or quota_section["ttlSeconds"] <= 0:
                raise ValueError("quota.ttlSeconds must be a positive integer")
            if quota_section["unknownPolicy"] not in quota.UNKNOWN_POLICIES:
                raise ValueError("quota.unknownPolicy must be allow or deny")
        return config
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise RouterError("Invalid config {}: {}".format(path, exc)) from exc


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
    name = "router-" + uuid.uuid4().hex[:12]
    result = herdr("pane", "split", source["pane_id"], "--direction", "right",
                   "--cwd", cwd, "--no-focus")
    pane_id = result.get("pane", {}).get("pane_id")
    if not pane_id:
        raise RouterError("Herdr split returned no pane ID; inspect Herdr before retrying")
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
        # Both CLIs accept an initial positional prompt. Passing it at launch
        # lets each CLI handle login/trust before using the task; injecting text
        # after Herdr detection can accidentally answer a trust dialog.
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


def interactive(args):
    if not sys.stdin.isatty():
        raise RouterError("Interactive mode requires a terminal")
    print("Local Agent Router — cancel with Ctrl+C\n")
    print(" / ".join(TASKS))
    task = input("Task type [general]: ").strip() or "general"
    if task not in TASKS:
        raise RouterError("Unknown task type: " + task)
    agent = input("Agent [auto / cursor / codex]: ").strip() or "auto"
    if agent not in ("auto", *AGENTS):
        raise RouterError("Unknown agent: " + agent)
    prompt = input("Task: ")
    return run_task(args, task, prompt, None if agent == "auto" else agent)


def quota_reports(config, force_refresh=False, cache_file=None):
    if not config["quota"]["enabled"]:
        return None
    return quota.current_reports(config["quota"], force_refresh=force_refresh,
                                 cache_file=cache_file)


def run_task(args, task, prompt, override):
    if not prompt.strip():
        raise RouterError("Task must not be empty")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("open", help="Open task input from a Herdr plugin action")
    quota_sub = subs.add_parser("quota", help="Show or refresh cached quota states")
    quota_sub.add_argument("--config", help="Explicit JSON config path")
    quota_sub.add_argument("--cache-file", help="Quota cache path (otherwise the state dir)")
    quota_sub.add_argument("--refresh", action="store_true", help="Fetch now, ignoring the cache TTL")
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
        elif args.command == "interactive":
            print(json.dumps(interactive(args), ensure_ascii=False))
        else:
            words = args.words
            task = args.task
            # An explicit --task wins: never reclassify the prompt's first word.
            if task is None and len(words) > 1 and words[0] in TASKS:
                task, words = words[0], words[1:]
            print(json.dumps(run_task(args, task or "general", " ".join(words), args.agent), ensure_ascii=False))
    except (RouterError, KeyError) as exc:
        print("Router: " + str(exc), file=sys.stderr)
        if args.command == "interactive":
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
