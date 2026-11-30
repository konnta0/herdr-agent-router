"""Quota provider boundary for the router. Python 3.9+, standard library only.

The provider contract is an external usage CLI (`quota-cli usage --json` from
github.com/pinkpixel-dev/quota) that prints a JSON array of per-provider usage
records on stdout and writes per-provider failures to stderr. Every failure
mode degrades to "unknown"; only a reported window at 0% remaining counts as
exhausted. No cross-provider percentage comparison happens anywhere.
"""
import base64
import binascii
import calendar
import http.client
import json
import math
import os
from pathlib import Path
import re
import select
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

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
PROVIDER_BY_AGENT = {"cursor": "cursor", "codex": "codex", "claude": "claude"}
# Agents with no usage provider anywhere: always unknown, never guessed.
UNSUPPORTED_AGENTS = {"devin": "no usage provider exists for devin"}
UNSUPPORTED_SOURCE = "unsupported"

# Cursor via the macOS Keychain item the Cursor CLI already maintains. Only this
# exact service/account is read; the token never leaves process memory.
KEYCHAIN_COMMAND = "/usr/bin/security"
KEYCHAIN_SERVICE = "cursor-access-token"
KEYCHAIN_ACCOUNT = "cursor-user"
KEYCHAIN_SOURCE = "macos-keychain+cursor.com/api/usage-summary"
KEYCHAIN_TIMEOUT_SECONDS = 10
MAX_TOKEN_BYTES = 16 * 1024
CURSOR_USAGE_URL = "https://cursor.com/api/usage-summary"
CURSOR_USAGE_HOST = "cursor.com"
HTTP_TIMEOUT_SECONDS = 10
MAX_HTTP_BYTES = 1024 * 1024
CURSOR_TIMEOUT_SECONDS = 25  # hard cap on the whole worker (Keychain + HTTP)
MAX_WORKER_BYTES = 64 * 1024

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


def _run_bounded(argv, timeout, stdout_limit=MAX_STDOUT_BYTES,
                 stderr_limit=MAX_STDERR_BYTES, label="quota command"):
    """Run argv with a hard timeout and byte-capped stdout/stderr capture.

    The deadline covers the whole lifecycle: a child that closes both pipes and
    keeps running is still killed when the deadline passes. Any output over the
    byte limit is an error, not a truncation."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    try:
        limits = {proc.stdout: stdout_limit, proc.stderr: stderr_limit}
        buffers = {proc.stdout: bytearray(), proc.stderr: bytearray()}
        open_streams = set(buffers)
        for stream in buffers:
            os.set_blocking(stream.fileno(), False)
        deadline = time.monotonic() + timeout
        while open_streams:
            if time.monotonic() > deadline:
                proc.kill()
                proc.wait()
                raise QuotaError("{} timed out after {}s".format(label, timeout))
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
                    raise QuotaError("{} output exceeded {} byte limit".format(label, limits[stream]))
                buffer.extend(chunk)
        returncode = proc.poll()
        if returncode is None:
            try:
                returncode = proc.wait(timeout=max(deadline - time.monotonic(), 0))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise QuotaError("{} timed out after {}s".format(label, timeout))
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


_JWT_PATTERN = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
_RFC3339 = re.compile(r"(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|z|[+-]\d{2}:\d{2})")


def _read_keychain_token():
    """Read the Cursor CLI access token from the one known Keychain item.

    `security -w` prints only the password of the exact service/account match.
    stdout goes to this process's pipe, never to a terminal or log; stderr is
    discarded for the same reason as quota-cli's."""
    if sys.platform != "darwin":
        raise QuotaError("Cursor Keychain provider requires macOS")
    argv = [KEYCHAIN_COMMAND, "find-generic-password",
            "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w"]
    try:
        code, stdout, _ = _run_bounded(argv, KEYCHAIN_TIMEOUT_SECONDS,
                                       stdout_limit=MAX_TOKEN_BYTES, label="Keychain read")
    except OSError as exc:
        raise QuotaError("Keychain read failed to run ({})".format(type(exc).__name__))
    if code == 44:
        raise QuotaError("Cursor Keychain item not found (sign in with cursor-agent)")
    if code != 0:
        raise QuotaError("Keychain read exited {} (locked or access denied)".format(code))
    token = stdout.decode("utf-8", "replace").strip()
    if not token:
        raise QuotaError("Cursor Keychain item is empty")
    return token


def _workos_user_id(token, now):
    """User id from the token's own `sub` claim, as quota-cli does. The JWT
    is only decoded to build the cookie; it is not verified or refreshed."""
    if not _JWT_PATTERN.fullmatch(token):
        raise QuotaError("Cursor Keychain token is not a JWT")
    payload = token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise QuotaError("Cursor Keychain token payload is unreadable")
    subject = claims.get("sub") if isinstance(claims, dict) else None
    user_id = subject.rsplit("|", 1)[-1] if isinstance(subject, str) else ""
    if not re.fullmatch(r"user_[A-Za-z0-9]+", user_id):
        raise QuotaError("Cursor Keychain token is not a WorkOS session token")
    expires = claims.get("exp")
    if type(expires) in (int, float) and expires <= now:
        raise QuotaError("Cursor token expired; run cursor-agent to sign in again")
    return user_id


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """urllib copies request headers (including Cookie) onto redirects, so no
    redirect is followed at all."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


def _opener():
    return urllib.request.build_opener(
        _RefuseRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))


def _http_get_json(url, headers, timeout=HTTP_TIMEOUT_SECONDS, limit=MAX_HTTP_BYTES):
    """GET url, returning parsed JSON. Diagnostics carry only the HTTP status
    and sizes: never headers, body text, or the request cookie."""
    deadline = time.monotonic() + timeout
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        response = _opener().open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if code in (401, 403):
            raise QuotaError("Cursor rejected the stored token (HTTP {}); sign in again with cursor-agent".format(code))
        if 300 <= code < 400:
            raise QuotaError("Cursor usage request redirected (HTTP {}); not followed".format(code))
        raise QuotaError("Cursor usage request failed (HTTP {})".format(code))
    except urllib.error.URLError as exc:
        raise QuotaError("Cursor usage request failed ({})".format(type(exc.reason).__name__))
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise QuotaError("Cursor usage request failed ({})".format(type(exc).__name__))
    with response:
        if urllib.parse.urlsplit(response.geturl()).netloc != urllib.parse.urlsplit(url).netloc:
            raise QuotaError("Cursor usage response came from an unexpected host")
        body = bytearray()
        try:
            while True:
                if time.monotonic() > deadline:
                    raise QuotaError("Cursor usage request timed out after {}s".format(timeout))
                chunk = response.read(65536)
                if not chunk:
                    break
                if len(body) + len(chunk) > limit:
                    raise QuotaError("Cursor usage response exceeded {} byte limit".format(limit))
                body.extend(chunk)
        except (OSError, http.client.HTTPException) as exc:
            # IncompleteRead carries the partial body; only its type is reported.
            raise QuotaError("Cursor usage request failed ({})".format(type(exc).__name__))
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise QuotaError("Cursor usage response was not JSON ({} bytes)".format(len(body)))


def _pick_number(node, keys):
    """Cursor sends these as JSON numbers or numeric strings."""
    for key in keys:
        value = node.get(key)
        if type(value) not in (int, float, str):
            continue
        try:
            number = float(value.strip() if isinstance(value, str) else value)
        except (ValueError, OverflowError):
            continue
        if math.isfinite(number):
            return number
    return None


def _parse_rfc3339(value):
    match = _RFC3339.fullmatch(value.strip()) if isinstance(value, str) else None
    if not match:
        return None
    date, clock, zone = match.groups()
    try:
        moment = time.strptime(date + "T" + clock, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    offset = 0
    if zone not in ("Z", "z"):
        offset = (int(zone[1:3]) * 60 + int(zone[4:6])) * 60 * (1 if zone[0] == "+" else -1)
    return calendar.timegm(moment) - offset


def normalize_cursor_usage(raw):
    """Same mapping as quota-cli's cursor/local_usage.rs: one "Plan" window
    from individualUsage.plan.totalPercentUsed, reset at billingCycleEnd."""
    if not isinstance(raw, dict):
        raise QuotaError("Cursor usage response has an unexpected shape")
    plan = None
    for path in (("individualUsage", "plan"), ("individual_usage", "plan"),
                 ("planUsage",), ("plan_usage",)):
        node = raw
        for part in path:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, dict):
            plan = node
            break
    used = _pick_number(plan, ("totalPercentUsed", "total_percent_used")) if plan else None
    remaining = None if used is None else int(min(max(100 - math.floor(used + 0.5), 0), 100))
    reset = _parse_rfc3339(raw.get("billingCycleEnd", raw.get("billing_cycle_end")))
    return _normalize_record({
        "windows": [{"label": "Plan", "remainingPercent": remaining, "resetAt": reset}],
        "accountLabel": None,
        "note": None,
    })


def _check_cursor_url(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != CURSOR_USAGE_HOST or parsed.port:
        raise QuotaError("refusing to send Cursor credentials to a non-Cursor endpoint")


def _cursor_worker_argv():
    return [sys.executable, str(Path(__file__).resolve()), "cursor-worker"]


def fetch_cursor_keychain(url=CURSOR_USAGE_URL, timeout=None):
    """Cursor usage from the existing Keychain credential, with a hard overall
    deadline. urllib timeouts are per socket operation, so the whole fetch runs
    in a worker process that `_run_bounded` kills at the deadline. The token is
    read inside the worker and never crosses argv, stdout, or this process."""
    _check_cursor_url(url)
    timeout = CURSOR_TIMEOUT_SECONDS if timeout is None else timeout
    try:
        code, stdout, _ = _run_bounded(_cursor_worker_argv(), timeout,
                                       stdout_limit=MAX_WORKER_BYTES, label="Cursor usage fetch")
    except OSError as exc:
        raise QuotaError("Cursor usage fetch failed to run ({})".format(type(exc).__name__))
    if code != 0:
        raise QuotaError("Cursor usage fetch exited {}".format(code))
    try:
        result = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise QuotaError("Cursor usage fetch returned invalid output")
    if isinstance(result, dict) and isinstance(result.get("error"), str):
        raise QuotaError(result["error"][:300])
    record = _normalize_record(result.get("record")) if isinstance(result, dict) else None
    if record is None:
        raise QuotaError("Cursor usage fetch returned invalid output")
    return record


def _cursor_worker():
    """Entry point of the isolated worker: prints only a normalized record or
    a classified error. stderr is discarded by the parent."""
    try:
        output = {"record": _fetch_cursor_in_process()}
    except QuotaError as exc:
        output = {"error": str(exc)}
    except Exception as exc:  # never let a traceback carry request details
        output = {"error": "Cursor usage fetch failed ({})".format(type(exc).__name__)}
    sys.stdout.write(json.dumps(output))
    return 0


def _fetch_cursor_in_process(url=CURSOR_USAGE_URL, now=None):
    """One Keychain read and one HTTPS request. The token is used in memory
    for this request only and never stored, printed, or refreshed."""
    _check_cursor_url(url)
    token = _read_keychain_token()
    headers = {}
    try:
        user_id = _workos_user_id(token, time.time() if now is None else now)
        headers = {
            "Accept": "application/json",
            "Cookie": "WorkosCursorSessionToken={}%3A%3A{}".format(user_id, token),
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
        }
        raw = _http_get_json(url, headers)
    finally:
        del token, headers
    return normalize_cursor_usage(raw)


def fetch_providers(quota_config):
    """({provider: record}, {provider: safe error}) from every configured source."""
    providers, errors = {}, {}
    try:
        providers.update(fetch_usage(quota_config["command"]))
    except QuotaError as exc:
        errors.update({provider: str(exc) for provider in PROVIDER_BY_AGENT.values()})
    if quota_config.get("cursorKeychain"):
        providers.pop("cursor", None)
        errors.pop("cursor", None)
        try:
            providers["cursor"] = fetch_cursor_keychain()
        except QuotaError as exc:
            errors["cursor"] = str(exc)
    return providers, errors


def extra_sources(quota_config):
    """Providers beyond the command. Stored as a separate cache field (never
    folded into the command string) so no command value can alias it."""
    return ["cursor-keychain"] if quota_config.get("cursorKeychain") else []


def agent_sources(quota_config):
    command = quota_config["command"]
    sources = {agent: command for agent in PROVIDER_BY_AGENT}
    sources["cursor"] = KEYCHAIN_SOURCE if quota_config.get("cursorKeychain") else command
    for agent in UNSUPPORTED_AGENTS:
        sources[agent] = UNSUPPORTED_SOURCE
    return sources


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


def read_cache(path, now, command, sources=()):
    """Return {"fetchedAt", "reports", "errors"} or None. Anything unusual is a miss."""
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("version") != CACHE_VERSION:
        return None
    if raw.get("command") != command or raw.get("sources", []) != list(sources):
        return None
    fetched_at = raw.get("fetchedAt")
    # A future timestamp means a foreign or clock-skewed writer, not fresh data.
    if type(fetched_at) is not int or fetched_at <= 0 or fetched_at > now + CLOCK_SKEW_SECONDS:
        return None
    reports = _validate_cached_reports(raw.get("reports"))
    if reports is None:
        return None
    errors = raw.get("errors", {})
    if not isinstance(errors, dict) or any(
            not isinstance(key, str) or not isinstance(value, str) or len(value) > 500
            for key, value in errors.items()):
        return None
    return {"fetchedAt": fetched_at, "reports": reports, "errors": errors}


def _reset_due(reports, now):
    """A 0% window whose reset has passed can no longer be trusted as exhausted."""
    for record in reports.values():
        for window in record["windows"]:
            if (window["remainingPercent"] == 0 and window["resetAt"] is not None
                    and window["resetAt"] <= now):
                return True
    return False


def write_cache(path, reports, command, fetched_at=None, errors=None, sources=()):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({
        "version": CACHE_VERSION,
        "command": command,
        "sources": list(sources),
        "fetchedAt": fetched_at if fetched_at is not None else int(time.time()),
        "reports": reports,
        "errors": errors or {},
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


def _reports_for_agents(providers, fetched_at, sources, errors):
    reports = {}
    for agent, provider in PROVIDER_BY_AGENT.items():
        source = sources[agent]
        if provider in providers:
            status, reason = _classify(providers[provider])
            reports[agent] = _report(status, reason, providers[provider],
                                     fetched_at=fetched_at, source=source)
        else:
            reason = errors.get(provider) or "provider not reported (signed out or unsupported)"
            reports[agent] = _report(STATUS_UNKNOWN, reason, fetched_at=fetched_at, source=source)
    for agent, reason in UNSUPPORTED_AGENTS.items():
        # Unsupported is a fixed fact, not a fetch failure: it stays unknown
        # even when every provider fetch fails.
        reports[agent] = _report(STATUS_UNKNOWN, reason,
                                 fetched_at=fetched_at, source=sources[agent])
    return reports


def current_reports(quota_config, force_refresh=False, cache_file=None, now=None):
    """Return {agent: quota report} using a TTL cache. `quota_config` holds
    enabled/command/ttlSeconds/unknownPolicy[/cursorKeychain] as validated by
    load_config."""
    now = time.time() if now is None else now
    path = cache_path(cache_file)
    ttl = quota_config["ttlSeconds"]
    command = quota_config["command"]
    extras = extra_sources(quota_config)
    sources = agent_sources(quota_config)
    cached = read_cache(path, now, command, extras) if not force_refresh else None
    if (cached is not None and now - cached["fetchedAt"] <= ttl
            and not _reset_due(cached["reports"], now)):
        return _reports_for_agents(cached["reports"], cached["fetchedAt"], sources, cached["errors"])
    providers, errors = fetch_providers(quota_config)
    if not providers:
        # A stale cache never revives an old verdict: a failed fetch is unknown.
        return _reports_for_agents({}, None, sources, errors)
    fetched_at = int(now)
    try:
        write_cache(path, providers, command, fetched_at, errors, extras)
    except OSError:
        pass
    return _reports_for_agents(providers, fetched_at, sources, errors)


def gate(report, unknown_policy):
    """Routing decision for one agent: 'allow' or a human reason to skip."""
    if report["status"] == STATUS_EXHAUSTED:
        return "quota exhausted: " + (report["reason"] or report["summary"])
    if report["status"] == STATUS_UNKNOWN and unknown_policy == "deny":
        return "quota unknown (policy deny): " + (report["reason"] or "no data")
    return "allow"


if __name__ == "__main__" and sys.argv[1:] == ["cursor-worker"]:
    sys.exit(_cursor_worker())
