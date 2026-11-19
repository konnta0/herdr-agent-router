"""Quota provider boundary for the router. Python 3.9+, standard library only.

The provider contract is an external usage CLI (`quota-cli usage --json` from
github.com/pinkpixel-dev/quota) that prints a JSON array of per-provider usage
records on stdout and writes per-provider failures to stderr. Every failure
mode degrades to "unknown"; only a reported window at 0% remaining counts as
exhausted. No cross-provider percentage comparison happens anywhere.
"""
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import tempfile
import time

CACHE_VERSION = 1
DEFAULT_COMMAND = "quota-cli"
DEFAULT_TTL_SECONDS = 300
DEFAULT_UNKNOWN_POLICY = "allow"
UNKNOWN_POLICIES = ("allow", "deny")
FETCH_TIMEOUT_SECONDS = 25
MAX_STDOUT_BYTES = 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024
CLOCK_SKEW_SECONDS = 60
MIN_RESET_AT = 1
MAX_RESET_AT = 4102444800  # 2100-01-01; anything beyond is corrupt data, not a date.
PROVIDER_BY_AGENT = {"cursor": "cursor", "codex": "codex"}

STATUS_AVAILABLE = "available"
STATUS_EXHAUSTED = "exhausted"
STATUS_UNKNOWN = "unknown"


class QuotaError(Exception):
    pass


def state_dir():
    for variable in ("ROUTER_STATE_DIR", "HERDR_PLUGIN_STATE_DIR", "HERDR_PLUGIN_CONFIG_DIR"):
        value = os.environ.get(variable)
        if value:
            return Path(value)
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "herdr-agent-router"


def cache_path(explicit=None):
    return Path(explicit) if explicit else state_dir() / "quota-cache.json"


def _number(value):
    if type(value) in (int, float) and 0 <= value <= 100:
        return int(round(value))
    return None


def _window(raw):
    if not isinstance(raw, dict):
        return None
    label = raw.get("label")
    if not isinstance(label, str) or not label:
        return None
    reset_at = raw.get("resetAt")
    if type(reset_at) is not int or not MIN_RESET_AT <= reset_at <= MAX_RESET_AT:
        reset_at = None
    return {
        "label": label,
        "remainingPercent": _number(raw.get("remainingPercent")),
        "resetAt": reset_at,
    }


def _normalize_record(record):
    if not isinstance(record, dict):
        return None
    raw_windows = record.get("windows")
    if not isinstance(raw_windows, list):
        return None
    windows = []
    for item in raw_windows:
        window = _window(item)
        if window is None:
            return None
        windows.append(window)
    account = record.get("accountLabel")
    note = record.get("note")
    if account is not None and not isinstance(account, str):
        return None
    if note is not None and not isinstance(note, str):
        return None
    return {"windows": windows, "accountLabel": account, "note": note}


def parse_usage_json(text):
    """Parse `quota-cli usage --json` stdout into {provider: normalized record}."""
    data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError("expected a JSON array of provider records")
    reports = {}
    for record in data:
        normalized = _normalize_record(record)
        if normalized is None:
            continue
        provider = record.get("provider")
        if not isinstance(provider, str) or not provider:
            continue
        reports[provider] = normalized
    return reports


def _reset_text(reset_at):
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(reset_at))
    except (OverflowError, OSError, ValueError):
        return "invalid date"


def describe(record):
    """Human summary like '5h 0% left (reset 2026-11-19T12:00:00Z) · Wk 95% left'."""
    parts = []
    for window in record["windows"]:
        percent = window["remainingPercent"]
        text = window["label"] + (" " + str(percent) + "% left" if percent is not None else " n/a")
        if window["resetAt"] is not None:
            text += " (reset " + _reset_text(window["resetAt"]) + ")"
        parts.append(text)
    if not parts:
        return record.get("note") or "no usage windows"
    return " · ".join(parts)


def _classify(record):
    """(status, reason) for one provider record. Only a reported 0% exhausts."""
    windows = record["windows"]
    if not windows:
        return STATUS_UNKNOWN, record.get("note") or "provider reported no usage windows"
    numbered = [window for window in windows if window["remainingPercent"] is not None]
    if not numbered:
        return STATUS_UNKNOWN, "provider reported no remaining-percent numbers"
    for window in numbered:
        if window["remainingPercent"] == 0:
            reason = window["label"] + " 0% left"
            if window["resetAt"] is not None:
                reason += " (reset " + _reset_text(window["resetAt"]) + ")"
            return STATUS_EXHAUSTED, reason
    return STATUS_AVAILABLE, None


def _report(status, reason, record=None, fetched_at=None, source=DEFAULT_COMMAND):
    return {
        "status": status,
        "reason": reason,
        "summary": describe(record) if record else reason,
        "windows": record["windows"] if record else [],
        "accountLabel": record.get("accountLabel") if record else None,
        "fetchedAt": fetched_at,
        "source": source,
    }


def _run_bounded(argv, timeout):
    """Run argv with a hard timeout and byte-capped stdout/stderr capture.

    The deadline covers the whole lifecycle: a child that closes both pipes and
    keeps running is still killed when the deadline passes. Any output over the
    byte limit is an error, not a truncation."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        limits = {proc.stdout: MAX_STDOUT_BYTES, proc.stderr: MAX_STDERR_BYTES}
        buffers = {proc.stdout: bytearray(), proc.stderr: bytearray()}
        open_streams = set(buffers)
        for stream in buffers:
            os.set_blocking(stream.fileno(), False)
        deadline = time.monotonic() + timeout
        while open_streams:
            if time.monotonic() > deadline:
                proc.kill()
                proc.wait()
                raise QuotaError("quota command timed out after {}s".format(timeout))
            ready, _, _ = select.select(list(open_streams), [], [], 0.1)
            for stream in ready:
                chunk = stream.read1(65536)
                if not chunk:
                    open_streams.discard(stream)
                    continue
                buffer = buffers[stream]
                if len(buffer) + len(chunk) > limits[stream]:
                    proc.kill()
                    proc.wait()
                    raise QuotaError("quota command output exceeded {} byte limit".format(limits[stream]))
                buffer.extend(chunk)
        returncode = proc.poll()
        if returncode is None:
            try:
                returncode = proc.wait(timeout=max(deadline - time.monotonic(), 0))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise QuotaError("quota command timed out after {}s".format(timeout))
        return returncode, buffers[proc.stdout], buffers[proc.stderr]
    finally:
        proc.stdout.close()
        proc.stderr.close()


def fetch_usage(command, timeout=FETCH_TIMEOUT_SECONDS):
    """Run the quota CLI and return {provider: record}. QuotaError on failure.

    The command's stderr is never copied into diagnostics: it can contain
    request details or tokens from another provider's error path."""
    executable = shutil.which(command)
    if not executable:
        raise QuotaError("quota command not found: " + command)
    try:
        returncode, stdout, _ = _run_bounded([executable, "usage", "--json"], timeout)
    except OSError as exc:
        raise QuotaError("quota command failed to run: {}".format(exc))
    if returncode != 0:
        raise QuotaError("quota command exited {}".format(returncode))
    try:
        return parse_usage_json(stdout.decode("utf-8", "replace"))
    except ValueError as exc:
        raise QuotaError("quota command returned invalid JSON: {}".format(exc))


def _validate_cached_reports(reports):
    if not isinstance(reports, dict):
        return None
    normalized = {}
    for provider, record in reports.items():
        if not isinstance(provider, str):
            return None
        record = _normalize_record(record)
        if record is None:
            return None
        normalized[provider] = record
    return normalized


def read_cache(path, now, command):
    """Return {"fetchedAt", "reports"} or None. Anything unusual is a miss."""
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("version") != CACHE_VERSION:
        return None
    if raw.get("command") != command:
        return None
    fetched_at = raw.get("fetchedAt")
    # A future timestamp means a foreign or clock-skewed writer, not fresh data.
    if type(fetched_at) is not int or fetched_at <= 0 or fetched_at > now + CLOCK_SKEW_SECONDS:
        return None
    reports = _validate_cached_reports(raw.get("reports"))
    if reports is None:
        return None
    return {"fetchedAt": fetched_at, "reports": reports}


def _reset_due(reports, now):
    """A 0% window whose reset has passed can no longer be trusted as exhausted."""
    for record in reports.values():
        for window in record["windows"]:
            if (window["remainingPercent"] == 0 and window["resetAt"] is not None
                    and window["resetAt"] <= now):
                return True
    return False


def write_cache(path, reports, command, fetched_at=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({
        "version": CACHE_VERSION,
        "command": command,
        "fetchedAt": fetched_at if fetched_at is not None else int(time.time()),
        "reports": reports,
    })
    handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(handle, "w") as stream:
            stream.write(payload)
        os.replace(temporary, str(path))
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _reports_for_agents(providers, fetched_at, source, error=None):
    reports = {}
    for agent, provider in PROVIDER_BY_AGENT.items():
        if providers is None:
            reports[agent] = _report(STATUS_UNKNOWN, error, fetched_at=fetched_at, source=source)
        elif provider not in providers:
            reports[agent] = _report(STATUS_UNKNOWN,
                                     "provider not reported (signed out or unsupported)",
                                     fetched_at=fetched_at, source=source)
        else:
            status, reason = _classify(providers[provider])
            reports[agent] = _report(status, reason, providers[provider],
                                     fetched_at=fetched_at, source=source)
    return reports


def current_reports(quota_config, force_refresh=False, cache_file=None, now=None):
    """Return {agent: quota report} using a TTL cache. `quota_config` holds
    enabled/command/ttlSeconds/unknownPolicy as validated by load_config."""
    now = time.time() if now is None else now
    path = cache_path(cache_file)
    ttl = quota_config["ttlSeconds"]
    command = quota_config["command"]
    cached = read_cache(path, now, command) if not force_refresh else None
    if (cached is not None and now - cached["fetchedAt"] <= ttl
            and not _reset_due(cached["reports"], now)):
        return _reports_for_agents(cached["reports"], cached["fetchedAt"], command)
    try:
        providers = fetch_usage(command)
    except QuotaError as exc:
        # A stale cache never revives an old verdict: a failed fetch is unknown.
        return _reports_for_agents(None, None, command, error=str(exc))
    fetched_at = int(now)
    try:
        write_cache(path, providers, command, fetched_at)
    except OSError:
        pass
    return _reports_for_agents(providers, fetched_at, command)


def gate(report, unknown_policy):
    """Routing decision for one agent: 'allow' or a human reason to skip."""
    if report["status"] == STATUS_EXHAUSTED:
        return "quota exhausted: " + (report["reason"] or report["summary"])
    if report["status"] == STATUS_UNKNOWN and unknown_policy == "deny":
        return "quota unknown (policy deny): " + (report["reason"] or "no data")
    return "allow"
