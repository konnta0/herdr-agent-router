"""Optional approval-wait monitor for one Herdr workspace. Python 3.9+, stdlib only.

Polls only while the watch UI (or a `--once` call) runs; nothing is persisted.
It never sends keys, prompts, or approvals: the only actions are reading
state, an optional title-only notification, and focusing a pane the user
picked. Categories are deliberately graded:

- "入力待ち(Herdr)": Herdr's structured agent_status is `blocked`. This is
  Herdr's input-wait verdict, not proof that an approval is pending.
- "承認候補(非断定)": Devin-only fallback when Herdr misses its prompt; several
  UI markers must coincide on the bottom detection lines.
- "不明" / "検知不能": the state could not be read or Herdr reports unknown.
"""
from collections import deque
import json
import math
import os
import re
import select
import sys
import time

import quota

SUPPORTED_AGENTS = ("cursor", "codex", "devin", "claude")
STATUSES = ("idle", "working", "blocked", "done", "unknown")

WAITING = "入力待ち(Herdr)"
CANDIDATE = "承認候補(非断定)"
UNKNOWN = "不明"
UNDETECTABLE = "検知不能"
PENDING = (WAITING, CANDIDATE)

DEFAULT_INTERVAL = 2.0
MIN_INTERVAL = 1.0
LIST_TIMEOUT = 10
LIST_MAX_BYTES = 4 * 1024 * 1024
READ_TIMEOUT = 5
READ_MAX_BYTES = 64 * 1024
READ_LINES = 12
READ_EVERY_SECONDS = 4.0
MAX_READS_PER_CYCLE = 4
PAGE_SIZE = 20
ACTION_TIMEOUT = 10

NOTIFY_REASONS = ("shown", "disabled", "rate_limited", "no_foreground_client", "busy")

_TOKEN = re.compile(r"[A-Za-z0-9:._-]{1,64}")
_ROW_NUMBER = re.compile(r"[0-9]{1,3}")
_ERROR_CODE = re.compile(r"[a-z0-9_]{1,40}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# Devin's permission picker (observed):
#   ❭ Allow       ← ◼◼◼◼ → Once     Exec(rg)
#     Bypass mode
#     Deny
#   ↑↓ select · ←→ 1-4 scope · e edit · ↵ confirm · esc cancel
# "❭" is both the selection cursor and the input prompt, so it cannot tell
# them apart; the picker footer at the very bottom is what does.
_ALLOW_ROW = re.compile(r"^(?:❭\s*)?allow\b")
_DENY_ROW = re.compile(r"^(?:❭\s*)?deny\b")
_PICKER_FOOTER = re.compile(r"^↑↓ select\b.*\bconfirm\b.*\besc cancel$")


class WatchError(Exception):
    """Carries only a fixed, safe diagnostic."""


def safe_token(value):
    """Herdr IDs/names before they reach the terminal: allow-listed chars only."""
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else None


def _herdr(args, timeout, limit, label):
    argv = [os.environ.get("HERDR_BIN_PATH", "herdr"), *args]
    try:
        return quota._run_bounded(argv, timeout, stdout_limit=limit, label=label)
    except quota.QuotaError as exc:
        raise WatchError("timeout" if "timed out" in str(exc) else "output limit")
    except OSError:
        raise WatchError("failed to run")


def _error_code(*streams):
    for raw in streams:
        try:
            error = json.loads(raw.decode("utf-8", "replace")).get("error")
        except (ValueError, AttributeError):
            continue
        code = error.get("code") if isinstance(error, dict) else None
        if isinstance(code, str) and _ERROR_CODE.fullmatch(code):
            return code
    return None


def list_agents(workspace):
    """{pane_id: {"agent", "status", "seq"}} for supported agents in workspace."""
    code, stdout, stderr = _herdr(["agent", "list"], LIST_TIMEOUT, LIST_MAX_BYTES, "agent list")
    if code != 0:
        raise WatchError(_error_code(stdout, stderr) or "exit {}".format(code))
    try:
        agents = json.loads(stdout.decode("utf-8"))["result"]["agents"]
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        raise WatchError("invalid response")
    if not isinstance(agents, list):
        raise WatchError("invalid response")
    panes = {}
    for item in agents:
        # The list is only "complete" (and can prove a pane is gone) when every
        # entry that might belong to this workspace is well formed.
        if not isinstance(item, dict) or not isinstance(item.get("workspace_id"), str):
            raise WatchError("malformed agent entry")
        if item["workspace_id"] != workspace:
            continue
        pane_id, agent = safe_token(item.get("pane_id")), item.get("agent")
        if pane_id is None or (agent is not None and not isinstance(agent, str)):
            raise WatchError("malformed agent entry")
        if agent not in SUPPORTED_AGENTS:
            continue
        status = item.get("agent_status")
        seq = item.get("state_change_seq")
        panes[pane_id] = {"agent": agent, "status": status if status in STATUSES else "unknown",
                          "seq": seq if type(seq) is int else None}
    return panes


def devin_candidate(text):
    """True only when the picker footer is one of the last two non-empty lines
    and both an Allow row and a Deny row sit in the rows just above it. An idle
    screen ends with the input box and context footer instead, so quoted
    history or typed text above it cannot satisfy the footer condition."""
    lines = [_CONTROL.sub("", line).strip().lower() for line in text.splitlines()]
    tail = [line for line in lines if line][-8:]
    footer_at = [i for i, line in enumerate(tail)
                 if i >= len(tail) - 2 and len(line) <= 160 and _PICKER_FOOTER.match(line)]
    if not footer_at:
        return False
    rows = [line for line in tail[:footer_at[0]] if len(line) <= 100]
    return any(_ALLOW_ROW.match(line) for line in rows) and any(_DENY_ROW.match(line) for line in rows)


def read_candidate(pane_id):
    """True/False from the bottom detection buffer; None when unreadable. The
    screen text is matched in memory and dropped; it is never returned."""
    try:
        code, stdout, _ = _herdr(["agent", "read", pane_id, "--source", "detection",
                                  "--lines", str(READ_LINES)], READ_TIMEOUT, READ_MAX_BYTES, "agent read")
    except WatchError:
        return None
    if code != 0:
        return None
    return devin_candidate(stdout.decode("utf-8", "replace"))


def categorize(agent, status, candidate=None):
    if status == "blocked":
        return WAITING
    if status in ("working", "done"):
        return None
    if agent != "devin":
        return UNDETECTABLE if status == "unknown" else None
    if candidate is None:
        return UNKNOWN
    if candidate:
        return CANDIDATE
    return UNDETECTABLE if status == "unknown" else None


class WatchState:
    """Episode tracking in memory, single process only.

    An episode starts when a pane becomes pending (WAITING or CANDIDATE) and
    survives seq changes and WAITING<->CANDIDATE flips. Read errors, list
    errors, and Herdr's "unknown" never end an episode; only an observed
    non-pending state does ("解除"), or a complete list without the pane
    ("消滅")."""

    def __init__(self):
        self.entries = {}
        self.read_at = {}
        self.read_order = {}
        self.reads = 0
        self.read_key = {}
        self.read_result = {}
        self.banner = None
        self.log = deque(maxlen=8)

    def step(self, panes, now, error=None):
        if error is not None:
            self.banner = "一覧取得失敗 ({}): 状態不明、前回の表示を保持".format(error)
            return []
        self.banner = None
        events = []
        for pane_id in list(self.entries):
            if pane_id not in panes:
                entry = self.entries.pop(pane_id)
                for cache in (self.read_at, self.read_order, self.read_key, self.read_result):
                    cache.pop(pane_id, None)
                if entry["episode"]:
                    events.append(("gone", pane_id, entry["agent"], None))
        for pane_id, info in panes.items():
            category = info["category"]
            entry = self.entries.get(pane_id)
            active = bool(entry and entry["episode"] and entry["agent"] == info["agent"])
            if entry and entry["episode"] and not active:
                events.append(("cleared", pane_id, entry["agent"], None))
            if category in PENDING:
                if not active:
                    events.append(("new", pane_id, info["agent"], category))
                since = entry["since"] if active else now
                self.entries[pane_id] = {"agent": info["agent"], "category": category,
                                         "since": since, "episode": True}
            elif category in (UNKNOWN, UNDETECTABLE):
                since = entry["since"] if active else now
                self.entries[pane_id] = {"agent": info["agent"], "category": category,
                                         "since": since, "episode": active}
            else:
                if active:
                    events.append(("cleared", pane_id, info["agent"], None))
                self.entries[pane_id] = {"agent": info["agent"], "category": None,
                                         "since": now, "episode": False}
        for kind, pane_id, agent, category in events:
            label = {"new": "新規 " + (category or ""), "cleared": "解除", "gone": "消滅"}[kind]
            self.log.append("{} {} {} {}".format(time.strftime("%H:%M:%S", time.localtime(now)),
                                                  label, pane_id, agent))
        return events

    def rows(self):
        """Every listed pane, sorted; the interactive UI pages over this."""
        order = {WAITING: 0, CANDIDATE: 1, UNKNOWN: 2, UNDETECTABLE: 3}
        listed = [(pane_id, entry) for pane_id, entry in self.entries.items() if entry["category"]]
        listed.sort(key=lambda item: (order[item[1]["category"]], item[1]["since"], item[0]))
        return listed


def page_window(rows, page, size=PAGE_SIZE):
    """(rows of the page, clamped page, page count). The page is clamped into
    range, so a shrinking list can never leave the UI on a dead page."""
    pages = max(1, (len(rows) + size - 1) // size)
    page = min(max(page, 0), pages - 1)
    return rows[page * size:(page + 1) * size], page, pages


def observe(workspace, state, now, read=read_candidate, max_reads=MAX_READS_PER_CYCLE):
    """One poll. Returns (panes with category, error).

    Devin panes Herdr reports as idle/unknown get a detection read. A cached
    result is reused only while Herdr's (status, seq) is unchanged and within
    READ_EVERY_SECONDS; any state change or expiry makes the pane due, and a
    due pane not read this cycle is "不明" rather than reusing an old True. Reads
    go to changed panes first, then the least recently read, so a cap of
    max_reads per cycle cannot starve later panes."""
    try:
        panes = list_agents(workspace)
    except WatchError as exc:
        return None, str(exc)
    keys = {}
    wanted = []
    for pane_id, info in panes.items():
        if info["agent"] == "devin" and info["status"] in ("idle", "unknown"):
            keys[pane_id] = (info["status"], info["seq"])
            changed = state.read_key.get(pane_id) != keys[pane_id]
            if changed or now - state.read_at.get(pane_id, 0) >= READ_EVERY_SECONDS:
                wanted.append((not changed, state.read_order.get(pane_id, -1), pane_id))
        else:
            state.read_key.pop(pane_id, None)
            state.read_result.pop(pane_id, None)
    for _, _, pane_id in sorted(wanted)[:max_reads]:
        state.reads += 1
        state.read_order[pane_id] = state.reads
        state.read_at[pane_id] = now
        state.read_key[pane_id] = keys[pane_id]
        state.read_result[pane_id] = read(pane_id)
    for pane_id, info in panes.items():
        candidate = None
        if (pane_id in keys and state.read_key.get(pane_id) == keys[pane_id]
                and now - state.read_at.get(pane_id, 0) < READ_EVERY_SECONDS):
            candidate = state.read_result.get(pane_id)
        info["category"] = categorize(info["agent"], info["status"], candidate)
    return panes, None


def classify_notification(payload):
    """Strictly validate Herdr's notification.show result. Returns
    ("shown", "shown") only when Herdr reports it was shown, ("suppressed",
    reason) when Herdr reports it was not, and ("failed", "invalid response")
    for anything else. shown must be a real bool and consistent with reason;
    an "error" member alongside a success-looking result contradicts it, so
    the payload is invalid. "shown" only means Herdr accepted the toast, not
    OS delivery."""
    if not isinstance(payload, dict) or payload.get("error") is not None:
        return ("failed", "invalid response")
    result = payload.get("result")
    if not isinstance(result, dict):
        return ("failed", "invalid response")
    shown, reason = result.get("shown"), result.get("reason")
    if (result.get("type") != "notification_show" or type(shown) is not bool
            or reason not in NOTIFY_REASONS or shown != (reason == "shown")):
        return ("failed", "invalid response")
    return ("shown", reason) if shown else ("suppressed", reason)


def notify(category, pane_id, agent):
    """Title-only notification: category, pane ID, agent kind. No body.
    Returns (outcome, detail) with outcome in shown/suppressed/failed; detail
    is always a fixed classification (a schema reason or a safe error label),
    never remote text."""
    title = "{} {} {}".format(category, pane_id, agent)
    try:
        code, stdout, stderr = _herdr(["notification", "show", title], ACTION_TIMEOUT, 64 * 1024, "notification")
    except WatchError as exc:
        return ("failed", str(exc))
    if code != 0:
        return ("failed", _error_code(stdout, stderr) or "exit {}".format(code))
    try:
        payload = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ("failed", "invalid response")
    return classify_notification(payload)


def focus(pane_id):
    code, stdout, stderr = _herdr(["agent", "focus", pane_id], ACTION_TIMEOUT, 64 * 1024, "agent focus")
    if code != 0:
        raise WatchError(_error_code(stdout, stderr) or "exit {}".format(code))


def render(state, workspace, notify_enabled, message, out, page=0):
    """Draw the page and return (page rows, clamped page). Row numbers always
    refer to the visible page, never to the full list."""
    lines = ["\033[H\033[2J承認待ちモニター  workspace {}  通知 {}".format(
        workspace, "ON" if notify_enabled else "OFF")]
    if state.banner:
        lines.append(state.banner)
    rows = state.rows()
    visible, page, pages = page_window(rows, page)
    if rows:
        lines.append("全{}件  表示 {}-{}  ページ {}/{}".format(
            len(rows), page * PAGE_SIZE + 1, page * PAGE_SIZE + len(visible), page + 1, pages))
    lines.append("")
    if not rows:
        lines.append("  待ち・不明なし（working/idle/done のみ）")
    for index, (pane_id, entry) in enumerate(visible, 1):
        elapsed = int(time.time() - entry["since"])
        lines.append("  [{}] {:16} {:8} {} {}s".format(index, entry["category"], pane_id,
                                                      entry["agent"], elapsed))
    if state.log:
        lines.append("")
        lines.extend("  " + line for line in state.log)
    lines.append("")
    if message:
        lines.append(message)
    lines.append("番号=そのペインへ移動  </> or prev/next=ページ  r=再取得  n=通知切替  x=終了 > ")
    out.write("\n".join(lines))
    out.flush()
    return visible, page


def snapshot(workspace):
    state = WatchState()
    panes, error = observe(workspace, state, time.time())
    if error is not None:
        raise WatchError(error)
    state.step(panes, time.time())
    return [{"pane_id": pane_id, "agent": entry["agent"], "category": entry["category"]}
            for pane_id, entry in state.rows()]


def valid_interval(value):
    """Finite seconds >= MIN_INTERVAL; NaN/inf would break select()."""
    number = float(value)
    if not math.isfinite(number) or number < MIN_INTERVAL:
        raise ValueError("interval must be a finite number >= {}".format(MIN_INTERVAL))
    return number


def run(workspace, interval=DEFAULT_INTERVAL, notify_enabled=False, inp=None, out=None):
    inp, out = inp or sys.stdin, out or sys.stdout
    interval = valid_interval(interval)
    state = WatchState()
    message = None
    page = 0
    while True:
        now = time.time()
        panes, error = observe(workspace, state, now)
        events = state.step(panes, now, error)
        if notify_enabled:
            # Every new episode is notified, whether or not its row is on the
            # visible page.
            for kind, pane_id, agent, category in events:
                if kind != "new":
                    continue
                outcome, detail = notify(category, pane_id, agent)
                if outcome == "shown":
                    label = "通知表示済み(Herdr)"
                else:
                    label = "{}:{}".format({"suppressed": "通知抑制", "failed": "通知失敗"}[outcome],
                                           detail)
                state.log.append("{} {} {} {}".format(
                    time.strftime("%H:%M:%S", time.localtime(now)), label, pane_id, agent))
        rows, page = render(state, workspace, notify_enabled, message, out, page)
        message = None
        ready, _, _ = select.select([inp], [], [], interval)
        if not ready:
            continue
        line = inp.readline()
        if not line:
            return
        # Pasted input arrives wrapped in bracketed-paste markers.
        command = line.replace("\x1b[200~", "").replace("\x1b[201~", "").strip().lower()
        if command in ("x", "q", "exit"):
            return
        if command == "n":
            notify_enabled = not notify_enabled
        elif command in (">", "next"):
            page += 1
        elif command in ("<", "prev"):
            page = max(0, page - 1)
        elif _ROW_NUMBER.fullmatch(command):
            if not 1 <= int(command) <= len(rows):
                message = "番号が範囲外"
                continue
            pane_id = rows[int(command) - 1][0]
            try:
                focus(pane_id)
                message = "フォーカス: " + pane_id
            except WatchError as exc:
                message = "フォーカス失敗 ({}): {}".format(exc, pane_id)
        elif command not in ("", "r"):
            message = "不明な入力"
