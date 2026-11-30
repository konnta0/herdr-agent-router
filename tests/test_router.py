import base64
import http.client
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import quota  # noqa: E402

import monitor  # noqa: E402

spec = importlib.util.spec_from_file_location("router", ROOT / "scripts/router.py")
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)


def enable_quota(config, **overrides):
    section = {"enabled": True, "command": "quota-cli",
               "ttlSeconds": 300, "unknownPolicy": "allow"}
    section.update(overrides)
    config["quota"] = section
    return config


def usage_record(*windows):
    return {"windows": [{"label": label, "remainingPercent": percent, "resetAt": reset}
                        for label, percent, reset in windows],
            "accountLabel": None, "note": None}


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.config = router.load_config(ROOT / "config.json")

    def test_all_default_policies_and_explicit_override(self):
        with patch.object(router.shutil, "which", return_value="/bin/agent"):
            for task in router.TASKS:
                expected = "codex" if task in ("architecture", "review", "investigation") else "cursor"
                self.assertEqual(router.choose(self.config, task)[0], expected)
            self.assertEqual(router.choose(self.config, "implement", "codex")[0], "codex")

    def test_disabled_or_missing_candidate_falls_back(self):
        with patch.object(router.shutil, "which", side_effect=lambda name: None if name == "cursor-agent" else "/bin/codex"):
            agent, skipped = router.choose(self.config, "implement")
            self.assertEqual(agent, "codex")
            self.assertIn("executable missing", skipped[0])
        self.config["agents"]["cursor"]["enabled"] = False
        with patch.object(router.shutil, "which", return_value="/bin/codex"):
            self.assertEqual(router.choose(self.config, "implement")[0], "codex")
            with self.assertRaises(router.RouterError):
                router.choose(self.config, "implement", "cursor")

    def test_no_available_candidate(self):
        with patch.object(router.shutil, "which", return_value=None):
            with self.assertRaisesRegex(router.RouterError, "No available agent"):
                router.choose(self.config, "review")

    def test_invalid_config_fails_before_launch(self):
        for change in (
            lambda c: c.update(version=2),
            lambda c: c["routing"]["policies"].update(review=["external-api"]),
            lambda c: c["routing"].update(default=["cursor", "cursor"]),
            lambda c: c["agents"]["cursor"].update(enabled="false"),
            lambda c: c.update(quota={"enabled": True}),
        ):
            config = json.loads(json.dumps(self.config))
            change(config)
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.json"
                path.write_text(json.dumps(config))
                with self.assertRaises(router.RouterError):
                    router.load_config(path)

    def test_plugin_config_and_explicit_path_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"HERDR_PLUGIN_CONFIG_DIR": directory}):
                self.assertEqual(router.load_config(), self.config)
                path = Path(directory) / "config.json"
                config = json.loads(json.dumps(self.config))
                config["routing"]["default"] = ["codex"]
                path.write_text(json.dumps(config))
                self.assertEqual(router.load_config(), config)
                self.assertEqual(router.load_config(ROOT / "config.json"), self.config)


class LaunchTests(unittest.TestCase):
    def test_overlay_uses_active_pane_but_keeps_original_source_in_environment(self):
        with patch.object(router, "source_pane", return_value={"pane_id": "w1:p1", "cwd": "/tmp"}), patch.object(router, "herdr") as host:
            router.open_input()
        args = host.call_args.args
        self.assertNotIn("--target-pane", args)
        self.assertNotIn("--cwd", args)
        self.assertIn("ROUTER_SOURCE_PANE=w1:p1", args)

    def test_launch_pins_source_and_preserves_prompt_as_one_argument(self):
        prompt = "-日本語 'quote' $(touch /tmp/router-must-not-execute); `whoami`"
        with patch.object(router, "herdr", side_effect=[
            {"pane": {"pane_id": "w1:p2"}}, {}, {}
        ]) as host:
            result = router.launch("codex", prompt, {"pane_id": "w1:p1"}, "/tmp")
        calls = [call.args for call in host.call_args_list]
        self.assertEqual(calls[0], ("pane", "split", "w1:p1", "--direction", "right", "--cwd", "/tmp", "--no-focus"))
        self.assertEqual(calls[1][0:2], ("agent", "start"))
        self.assertEqual(calls[1][-3:], ("--", "--", prompt))
        self.assertEqual(calls[2], ("agent", "focus", "w1:p2"))
        self.assertEqual(result["pane_id"], "w1:p2")

    def test_interrupt_during_start_reports_created_pane_without_retry(self):
        # H-R1: the split pane may already run the task; report it, re-raise,
        # and never retry, switch agents, or close the pane.
        with patch.object(router, "herdr", side_effect=[{"pane": {"pane_id": "wT:p2"}}, KeyboardInterrupt]) as host, \
                patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(KeyboardInterrupt):
                router.launch("codex", "task", {"pane_id": "wT:p1"}, "/tmp")
        self.assertEqual(host.call_count, 2)
        self.assertIn("wT:p2", err.getvalue())
        self.assertIn("No task retry", err.getvalue())

    def test_interrupt_during_split_reports_source_and_cwd(self):
        with patch.object(router, "herdr", side_effect=KeyboardInterrupt) as host, \
                patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(KeyboardInterrupt):
                router.launch("codex", "task", {"pane_id": "wT:p1"}, "/tmp")
        self.assertEqual(host.call_count, 1)
        self.assertIn("wT:p1", err.getvalue())
        self.assertIn("/tmp", err.getvalue())

    def test_interrupt_exits_130_after_reporting_pane(self):
        with tempfile.TemporaryDirectory() as directory:
            for name in ("cursor-agent", "codex"):
                stub = Path(directory) / name
                stub.write_text("#!/bin/sh\nexit 0\n")
                stub.chmod(0o755)
            argv = ["router.py", "run", "--config", str(ROOT / "config.json"),
                    "--source-pane", "wT:p1", "--cwd", directory, "--agent", "codex", "task"]
            responses = [{"pane": {"pane_id": "wT:p1", "cwd": directory}},
                         {"pane": {"pane_id": "wT:p2"}}, KeyboardInterrupt]
            with patch.object(router, "herdr", side_effect=responses) as host, \
                    patch.object(router.shutil, "which", return_value="/bin/agent"), \
                    patch.object(sys, "argv", argv), \
                    patch("sys.stderr", new_callable=io.StringIO) as err:
                self.assertEqual(router.main(), 130)
        self.assertEqual(host.call_count, 3)
        self.assertIn("wT:p2", err.getvalue())
        self.assertIn("Cancelled", err.getvalue())

    def test_control_char_prompt_fails_before_any_pane(self):
        # Herdr 0.7.5 start_agent rejects control chars in args; we must fail
        # before pane creation rather than let the host reject or split.
        for prompt in ("line one\nline two", "tab\there", "carriage\rreturn"):
            with patch.object(router, "herdr") as host:
                with self.assertRaisesRegex(router.RouterError, "control characters"):
                    router.launch("codex", prompt, {"pane_id": "w1:p1"}, "/tmp")
                host.assert_not_called()
        with self.assertRaisesRegex(router.RouterError, "control characters"):
            router.validate_prompt("multi\nline")
        router.validate_prompt("one line, unicode 日本語 ok")

    def test_uncertain_start_or_prompt_failure_never_retries_or_closes(self):
        for responses in (
            [{"pane": {"pane_id": "w1:p2"}}, router.RouterError("timeout")],
            [{"pane": {"pane_id": "w1:p2"}}, router.RouterError("disconnected")],
        ):
            with patch.object(router, "herdr", side_effect=responses) as host:
                with self.assertRaisesRegex(router.RouterError, "inspect pane w1:p2"):
                    router.launch("cursor", "task", {"pane_id": "w1:p1"}, "/tmp")
                self.assertEqual(host.call_count, len(responses))

    def test_foreground_directory_wins_over_shell_and_plugin_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(router.source_directory({"foreground_cwd": directory, "cwd": "/"}), str(Path(directory).resolve()))
            self.assertEqual(router.source_directory({"cwd": "/"}, directory), str(Path(directory).resolve()))

    def test_error_json_and_invalid_json_are_failures(self):
        for stdout in ('{"error":{"message":"not ready"}}', 'not json'):
            result = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
            with patch.object(router.subprocess, "run", return_value=result):
                with self.assertRaises(router.RouterError):
                    router.herdr("pane", "get", "w1:p1")

    def test_non_object_response_and_null_error_are_handled(self):
        for stdout in ('[]', 'null', '{"error":null}', '{"error":"text"}'):
            result = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
            with patch.object(router.subprocess, "run", return_value=result):
                with self.assertRaises(router.RouterError):
                    router.herdr("pane", "get", "w1:p1")

    def test_shell_initialization_busy_is_safe_to_retry(self):
        with patch.object(router, "herdr", side_effect=[
            {"pane": {"pane_id": "w1:p2"}},
            router.RouterError("initializing", "agent_pane_busy"), {}, {}
        ]) as host, patch.object(router.time, "sleep"):
            router.launch("codex", "task", {"pane_id": "w1:p1"}, "/tmp")
        self.assertEqual(host.call_args_list[1], host.call_args_list[2])
        self.assertFalse(any(c.args[:2] == ("agent", "prompt") for c in host.call_args_list))

    def test_error_code_is_preserved_from_cli_stderr(self):
        result = subprocess.CompletedProcess([], 1, stdout="", stderr='{"error":{"code":"agent_pane_busy","message":"busy"}}')
        with patch.object(router.subprocess, "run", return_value=result):
            with self.assertRaises(router.RouterError) as caught:
                router.herdr("agent", "start")
        self.assertEqual(caught.exception.code, "agent_pane_busy")

    @staticmethod
    def _isolated_env(directory):
        # Isolate from the user's real Herdr/plugin config and quota cache.
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("HERDR_") and k != "XDG_CONFIG_HOME"}
        env.update(HERDR_BIN_PATH="/nonexistent/herdr", XDG_CONFIG_HOME=directory,
                   HOME=directory, PATH=directory + os.pathsep + "/usr/bin:/bin")
        return env

    def test_dry_run_uses_no_herdr_or_shell(self):
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / "codex"
            stub.write_text("#!/bin/sh\nexit 0\n")
            stub.chmod(0o755)
            env = self._isolated_env(directory)
            command = ["python3", str(ROOT / "scripts/router.py"), "run", "--dry-run",
                       "--config", str(ROOT / "config.json"), "--agent", "codex", "review", "テスト"]
            result = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["agent"], "codex")
            # Without the stub the same selection reports the missing executable.
            env["PATH"] = "/usr/bin:/bin"
            result = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("executable missing", result.stderr)

    def test_explicit_task_flag_is_not_reclassified(self):
        with tempfile.TemporaryDirectory() as directory:
            for name in ("cursor-agent", "codex"):
                stub = Path(directory) / name
                stub.write_text("#!/bin/sh\nexit 0\n")
                stub.chmod(0o755)
            result = subprocess.run(
                ["python3", str(ROOT / "scripts/router.py"), "run", "--dry-run",
                 "--config", str(ROOT / "config.json"),
                 "--task", "review", "implement", "example", "text"],
                env=self._isolated_env(directory), capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["task"], "review")


def quota_config(**overrides):
    section = {"enabled": True, "command": "quota-cli",
               "ttlSeconds": 300, "unknownPolicy": "allow"}
    section.update(overrides)
    return section


def quota_payload(cursor_windows, codex_windows, cursor_note=None, codex_note=None):
    records = []
    if cursor_windows is not None:
        records.append({"provider": "cursor", "accountLabel": None, "note": cursor_note,
                        "windows": [{"label": label, "remainingPercent": percent, "resetAt": reset}
                                    for label, percent, reset in cursor_windows]})
    if codex_windows is not None:
        records.append({"provider": "codex", "accountLabel": "pro", "note": codex_note,
                        "windows": [{"label": label, "remainingPercent": percent, "resetAt": reset}
                                    for label, percent, reset in codex_windows]})
    return json.dumps(records)


class QuotaParseTests(unittest.TestCase):
    def test_real_quota_cli_shape(self):
        payload = json.dumps([
            {"provider": "codex", "accountLabel": "pro", "note": None, "windows": [
                {"label": "5h", "shortLabel": None, "remainingPercent": 42, "resetAt": 1763500000},
                {"label": "Wk", "shortLabel": None, "remainingPercent": 95, "resetAt": 1764000000}]},
            {"provider": "cursor", "accountLabel": None, "note": None, "windows": [
                {"label": "Plan", "shortLabel": None, "remainingPercent": 80, "resetAt": 1766000000}]},
        ])
        reports = quota.parse_usage_json(payload)
        self.assertEqual(reports["codex"]["windows"][0]["remainingPercent"], 42)
        self.assertEqual(reports["cursor"]["accountLabel"], None)
        status, _ = quota._classify(reports["codex"])
        self.assertEqual(status, quota.STATUS_AVAILABLE)

    def test_exhausted_only_at_zero_percent(self):
        for percent, expected in ((0, quota.STATUS_EXHAUSTED),
                                  (1, quota.STATUS_AVAILABLE),
                                  (None, quota.STATUS_UNKNOWN)):
            record = {"windows": [{"label": "Plan", "remainingPercent": percent, "resetAt": None}],
                      "accountLabel": None, "note": None}
            if percent is None:
                record["windows"] = []
            status, _ = quota._classify(record)
            self.assertEqual(status, expected)

    def test_any_zero_window_marks_exhausted(self):
        record = {"windows": [
            {"label": "5h", "remainingPercent": 90, "resetAt": None},
            {"label": "Wk", "remainingPercent": 0, "resetAt": 99999999}],
            "accountLabel": None, "note": None}
        status, reason = quota._classify(record)
        self.assertEqual(status, quota.STATUS_EXHAUSTED)
        self.assertIn("Wk 0%", reason)

    def test_no_numbers_is_unknown_not_exhausted(self):
        for record in ({"windows": [], "accountLabel": None, "note": "no credit allocation"},
                       {"windows": [{"label": "Plan", "remainingPercent": None, "resetAt": None}],
                        "accountLabel": None, "note": None}):
            status, _ = quota._classify(record)
            self.assertEqual(status, quota.STATUS_UNKNOWN)

    def test_out_of_range_reset_is_dropped_and_never_raises(self):
        for reset in (0, -5, 2**62):
            window = quota._window({"label": "Plan", "remainingPercent": 0, "resetAt": reset})
            self.assertIsNone(window["resetAt"])
        record = {"windows": [{"label": "Plan", "remainingPercent": 0, "resetAt": 2**62}],
                  "accountLabel": None, "note": None}
        status, reason = quota._classify(record)
        self.assertEqual(status, quota.STATUS_EXHAUSTED)
        quota.describe(record)  # must not raise

    def test_invalid_payloads_rejected(self):
        for text in ('{}', '"text"', 'not json', ''):
            with self.assertRaises(ValueError):
                quota.parse_usage_json(text)
        self.assertEqual(quota.parse_usage_json('[{"provider": 3}]'), {})

    def test_malformed_records_skipped(self):
        payload = '[{"provider": "codex", "windows": [{"label": "5h", "remainingPercent": 50, "resetAt": null}]}, {"provider": "cursor", "windows": "broken"}]'
        reports = quota.parse_usage_json(payload)
        self.assertIn("codex", reports)
        self.assertNotIn("cursor", reports)


class QuotaCacheTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.path = Path(self.tempdir.name) / "cache.json"
        self.now = 1763500000
        self.reports = {"cursor": usage_record(("Plan", 80, 1766000000)),
                        "codex": usage_record(("5h", 42, 1763600000), ("Wk", 95, 1764000000))}

    def test_corrupt_or_malformed_cache_is_a_miss(self):
        for payload in ("not json", "[]", '{"version":1,"fetchedAt":1763500000,"reports":{"cursor":{}},"command":"quota-cli"}',
                        '{"version":1,"fetchedAt":"now","reports":{},"command":"quota-cli"}',
                        '{"version":2,"fetchedAt":1763500000,"reports":{},"command":"quota-cli"}'):
            self.path.write_text(payload)
            self.assertIsNone(quota.read_cache(self.path, self.now, "quota-cli"))

    def test_future_fetched_at_is_a_miss(self):
        quota.write_cache(self.path, self.reports, "quota-cli", fetched_at=self.now + 100000)
        self.assertIsNone(quota.read_cache(self.path, self.now, "quota-cli"))

    def test_command_mismatch_is_a_miss(self):
        quota.write_cache(self.path, self.reports, "other-tool", fetched_at=self.now)
        self.assertIsNone(quota.read_cache(self.path, self.now, "quota-cli"))

    def test_fresh_cache_hit_skips_fetch(self):
        quota.write_cache(self.path, self.reports, "quota-cli", fetched_at=self.now)
        with patch.object(quota, "fetch_usage", side_effect=AssertionError("must not fetch")):
            reports = quota.current_reports(quota_config(), cache_file=self.path, now=self.now + 60)
        self.assertEqual(reports["cursor"]["status"], quota.STATUS_AVAILABLE)
        self.assertEqual(reports["cursor"]["fetchedAt"], self.now)

    def test_stale_cache_fetches_and_failed_fetch_is_unknown(self):
        quota.write_cache(self.path, self.reports, "quota-cli", fetched_at=self.now)
        with patch.object(quota, "fetch_usage", side_effect=quota.QuotaError("gone")):
            reports = quota.current_reports(quota_config(), cache_file=self.path, now=self.now + 400)
        self.assertEqual(reports["codex"]["status"], quota.STATUS_UNKNOWN)
        self.assertIn("gone", reports["codex"]["reason"])

    def test_elapsed_reset_forces_refresh_even_within_ttl(self):
        exhausted = {"cursor": usage_record(("Plan", 0, self.now + 10)),
                     "codex": usage_record(("5h", 90, None))}
        quota.write_cache(self.path, exhausted, "quota-cli", fetched_at=self.now)
        recovered = {"cursor": usage_record(("Plan", 100, None)),
                     "codex": usage_record(("5h", 90, None))}
        with patch.object(quota, "fetch_usage", return_value=recovered) as fetch:
            reports = quota.current_reports(quota_config(), cache_file=self.path, now=self.now + 60)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(reports["cursor"]["status"], quota.STATUS_AVAILABLE)
        # And when the forced refresh fails, the elapsed 0% must not stick.
        quota.write_cache(self.path, exhausted, "quota-cli", fetched_at=self.now + 55)
        with patch.object(quota, "fetch_usage", side_effect=quota.QuotaError("down")):
            reports = quota.current_reports(quota_config(), cache_file=self.path, now=self.now + 60)
        self.assertEqual(reports["cursor"]["status"], quota.STATUS_UNKNOWN)

    def test_zero_percent_without_reset_stays_valid_within_ttl(self):
        exhausted = {"cursor": usage_record(("Plan", 0, None)),
                     "codex": usage_record(("5h", 90, None))}
        quota.write_cache(self.path, exhausted, "quota-cli", fetched_at=self.now)
        with patch.object(quota, "fetch_usage", side_effect=AssertionError("must not fetch")):
            reports = quota.current_reports(quota_config(), cache_file=self.path, now=self.now + 60)
        self.assertEqual(reports["cursor"]["status"], quota.STATUS_EXHAUSTED)

    def test_force_refresh_bypasses_cache(self):
        quota.write_cache(self.path, self.reports, "quota-cli", fetched_at=self.now)
        with patch.object(quota, "fetch_usage", return_value={}) as fetch:
            reports = quota.current_reports(quota_config(), cache_file=self.path,
                                            now=self.now + 60, force_refresh=True)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(reports["cursor"]["status"], quota.STATUS_UNKNOWN)


class QuotaRoutingTests(unittest.TestCase):
    def setUp(self):
        self.config = enable_quota(router.load_config(ROOT / "config.json"))
        self.now = 1763500000

    def _reports(self, cursor=None, codex=None, claude=None, devin=None):
        states = {}
        for name, record in (("cursor", cursor), ("codex", codex),
                             ("claude", claude), ("devin", devin)):
            if record is None:
                states[name] = {"status": quota.STATUS_UNKNOWN, "reason": "provider not reported",
                                "summary": "", "windows": [], "accountLabel": None,
                                "fetchedAt": self.now, "source": "quota-cli"}
            else:
                status, reason = quota._classify(record)
                states[name] = {"status": status, "reason": reason,
                                "summary": quota.describe(record), "windows": record["windows"],
                                "accountLabel": None, "fetchedAt": self.now, "source": "quota-cli"}
        return states

    def test_cursor_exhausted_falls_back_to_codex(self):
        reports = self._reports(usage_record(("Plan", 0, None)),
                                usage_record(("5h", 50, None)))
        with patch.object(router.shutil, "which", return_value="/bin/agent"):
            agent, skipped = router.choose(self.config, "implement", quota_reports=reports)
        self.assertEqual(agent, "codex")
        self.assertIn("quota exhausted", skipped[0])

    def test_codex_exhausted_falls_back_to_cursor(self):
        reports = self._reports(usage_record(("Plan", 70, None)),
                                usage_record(("5h", 0, self.now + 100), ("Wk", 80, None)))
        with patch.object(router.shutil, "which", return_value="/bin/agent"):
            agent, skipped = router.choose(self.config, "review", quota_reports=reports)
        self.assertEqual(agent, "cursor")
        self.assertIn("5h 0%", skipped[0])

    def test_all_exhausted_fails_with_reasons(self):
        reports = self._reports(usage_record(("Plan", 0, None)),
                                usage_record(("5h", 0, None)),
                                usage_record(("5h", 0, None)),
                                usage_record(("5h", 0, None)))
        with patch.object(router.shutil, "which", return_value="/bin/agent"):
            with self.assertRaisesRegex(router.RouterError, "quota exhausted"):
                router.choose(self.config, "implement", quota_reports=reports)

    def test_front_exhausted_falls_through_to_claude_then_devin(self):
        # cursor/codex exhausted, claude unknown (allow keeps it), devin unsupported.
        reports = self._reports(usage_record(("Plan", 0, None)),
                                usage_record(("5h", 0, None)))
        with patch.object(router.shutil, "which", return_value="/bin/agent"):
            agent, skipped = router.choose(self.config, "implement", quota_reports=reports)
        self.assertEqual(agent, "claude")
        self.assertEqual(len(skipped), 2)
        # With deny, unknown claude is skipped too; devin is unknown as well,
        # so nothing remains.
        self.config["quota"]["unknownPolicy"] = "deny"
        with patch.object(router.shutil, "which", return_value="/bin/agent"):
            with self.assertRaisesRegex(router.RouterError, "No available agent"):
                router.choose(self.config, "implement", quota_reports=reports)

    def test_unknown_allow_keeps_candidate_unknown_deny_skips(self):
        reports = self._reports(None, usage_record(("5h", 50, None)))
        with patch.object(router.shutil, "which", return_value="/bin/agent"):
            agent, _ = router.choose(self.config, "implement", quota_reports=reports)
            self.assertEqual(agent, "cursor")  # allow: unknown stays in order
        self.config["quota"]["unknownPolicy"] = "deny"
        with patch.object(router.shutil, "which", return_value="/bin/agent"):
            agent, skipped = router.choose(self.config, "implement", quota_reports=reports)
        self.assertEqual(agent, "codex")
        self.assertIn("quota unknown", skipped[0])

    def test_explicit_override_never_substitutes(self):
        reports = self._reports(usage_record(("Plan", 0, None)),
                                usage_record(("5h", 50, None)))
        with patch.object(router.shutil, "which", return_value="/bin/agent"):
            with self.assertRaisesRegex(router.RouterError, "cursor: quota exhausted"):
                router.choose(self.config, "implement", "cursor", reports)
            self.assertEqual(router.choose(self.config, "implement", "codex", reports)[0], "codex")

    def test_quota_disabled_ignores_reports(self):
        self.config["quota"]["enabled"] = False
        reports = self._reports(usage_record(("Plan", 0, None)),
                                usage_record(("5h", 0, None)))
        with patch.object(router.shutil, "which", return_value="/bin/agent"):
            self.assertEqual(router.choose(self.config, "implement")[0], "cursor")


class QuotaFetchTests(unittest.TestCase):
    def test_missing_command_is_unknown_not_crash(self):
        with patch.object(quota.shutil, "which", return_value=None):
            reports = quota.current_reports(quota_config(command="nonexistent-quota"),
                                            cache_file="/nonexistent/cache.json")
        self.assertEqual(reports["cursor"]["status"], quota.STATUS_UNKNOWN)
        self.assertIn("not found", reports["cursor"]["reason"])

    def test_bad_exit_and_bad_json(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "fake-quota"
            script.write_text("#!/bin/sh\necho 'cursor: not signed in' >&2\nexit 1\n")
            script.chmod(0o755)
            with patch.object(quota.shutil, "which", return_value=str(script)):
                with self.assertRaisesRegex(quota.QuotaError, "exited 1"):
                    quota.fetch_usage("fake-quota")
                script.write_text("#!/bin/sh\necho 'not json'\n")
                with self.assertRaisesRegex(quota.QuotaError, "invalid JSON"):
                    quota.fetch_usage("fake-quota")

    def test_timeout_and_output_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "slow-quota"
            script.write_text("#!/bin/sh\nsleep 5\n")
            script.chmod(0o755)
            with patch.object(quota.shutil, "which", return_value=str(script)):
                with self.assertRaisesRegex(quota.QuotaError, "timed out"):
                    quota.fetch_usage("slow-quota", timeout=1)
            script.write_text("#!/bin/sh\nyes | head -c 2000000\n")
            with patch.object(quota.shutil, "which", return_value=str(script)):
                with self.assertRaisesRegex(quota.QuotaError, "exceeded"):
                    quota.fetch_usage("slow-quota")

    def test_closed_pipes_do_not_extend_the_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "quiet-quota"
            script.write_text("#!/usr/bin/env python3\nimport os, time\nos.close(1)\nos.close(2)\ntime.sleep(5)\n")
            script.chmod(0o755)
            with patch.object(quota.shutil, "which", return_value=str(script)):
                started = time.monotonic()
                with self.assertRaisesRegex(quota.QuotaError, "timed out"):
                    quota.fetch_usage("quiet-quota", timeout=1)
                self.assertLess(time.monotonic() - started, 4)

    def test_stderr_content_never_reaches_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "leaky-quota"
            script.write_text("#!/bin/sh\necho 'Authorization: Bearer SYNTHETIC_SECRET' >&2\nexit 1\n")
            script.chmod(0o755)
            with patch.object(quota.shutil, "which", return_value=str(script)):
                with self.assertRaises(quota.QuotaError) as caught:
                    quota.fetch_usage("leaky-quota")
            self.assertNotIn("SYNTHETIC_SECRET", str(caught.exception))
            self.assertIn("exited 1", str(caught.exception))


SECRET_SIGNATURE = "SYNTHETICSECRETSIGNATURE"


def synthetic_jwt(sub="auth0|user_01SYNTH", exp=4102000000):
    def part(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    return "{}.{}.{}".format(part({"alg": "HS256"}), part({"sub": sub, "exp": exp}), SECRET_SIGNATURE)


class FakeResponse(io.BytesIO):
    def __init__(self, body, url=quota.CURSOR_USAGE_URL):
        super().__init__(body)
        self._url = url

    def geturl(self):
        return self._url


class FakeOpener:
    def __init__(self, outcome):
        self.outcome = outcome
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class CursorKeychainTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.argv_log = Path(self.tempdir.name) / "argv"
        platform = patch.object(quota.sys, "platform", "darwin")
        platform.start()
        self.addCleanup(platform.stop)

    def _keychain(self, token=None, exit_code=0):
        script = Path(self.tempdir.name) / "security"
        script.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > '{}'\nprintf '%s\\n' '{}'\n"
                          "echo 'stderr SYNTHETICSECRETSIGNATURE' >&2\nexit {}\n".format(
                              self.argv_log, token if token is not None else synthetic_jwt(), exit_code))
        script.chmod(0o755)
        return patch.object(quota, "KEYCHAIN_COMMAND", str(script))

    def _opener(self, outcome):
        opener = FakeOpener(outcome)
        return opener, patch.object(quota, "_opener", return_value=opener)

    def test_reads_only_known_item_and_sends_cookie_only_to_cursor(self):
        body = json.dumps({"individualUsage": {"plan": {"totalPercentUsed": 42.4}},
                           "billingCycleEnd": "2026-12-01T00:00:00.000Z"}).encode()
        opener, opened = self._opener(FakeResponse(body))
        with self._keychain(), opened:
            record = quota._fetch_cursor_in_process()
        self.assertEqual(self.argv_log.read_text().split(),
                         ["find-generic-password", "-s", "cursor-access-token", "-a", "cursor-user", "-w"])
        request = opener.requests[0]
        self.assertEqual(request.full_url, "https://cursor.com/api/usage-summary")
        self.assertEqual(request.get_header("Cookie"),
                         "WorkosCursorSessionToken=user_01SYNTH%3A%3A" + synthetic_jwt())
        self.assertEqual(record["windows"], [{"label": "Plan", "remainingPercent": 58,
                                              "resetAt": 1796083200}])
        self.assertNotIn(SECRET_SIGNATURE, json.dumps(record))

    def test_normalization_matches_quota_cli_mapping(self):
        cases = [
            ({"individualUsage": {"plan": {"totalPercentUsed": "99.6"}}}, 0),
            ({"individualUsage": {"plan": {"totalPercentUsed": 100}}}, 0),
            ({"individualUsage": {"plan": {"totalPercentUsed": 0.5}}}, 99),
            ({"planUsage": {"total_percent_used": 12}}, 88),
            ({"individualUsage": {"plan": {}}}, None),
            ({"individualUsage": {"plan": {"totalPercentUsed": "NaN"}}}, None),
            ({}, None),
        ]
        for raw, remaining in cases:
            self.assertEqual(quota.normalize_cursor_usage(raw)["windows"][0]["remainingPercent"],
                             remaining, raw)
        exhausted = quota.normalize_cursor_usage({"individualUsage": {"plan": {"totalPercentUsed": 100}}})
        self.assertEqual(quota._classify(exhausted)[0], quota.STATUS_EXHAUSTED)
        self.assertEqual(quota._parse_rfc3339("2026-12-01T09:00:00+09:00"), 1796083200)
        for bad in ("2026-13-01T00:00:00Z", "tomorrow", "9999-01-01T00:00:00Z", 5):
            self.assertIsNone(quota.normalize_cursor_usage({"billingCycleEnd": bad})["windows"][0]["resetAt"])
        with self.assertRaises(quota.QuotaError):
            quota.normalize_cursor_usage(["not", "an", "object"])

    def test_http_failures_are_status_only(self):
        secret_body = io.BytesIO(b"echo " + SECRET_SIGNATURE.encode())
        outcomes = [
            (urllib.error.HTTPError(quota.CURSOR_USAGE_URL, 401, "no", {}, secret_body), "HTTP 401"),
            (urllib.error.HTTPError(quota.CURSOR_USAGE_URL, 500, "no", {}, io.BytesIO(b"x")), "HTTP 500"),
            (urllib.error.URLError(OSError("dns " + SECRET_SIGNATURE)), "OSError"),
            (FakeResponse(b"<html>" + SECRET_SIGNATURE.encode()), "not JSON"),
            (FakeResponse(b"[" + b"1," * (quota.MAX_HTTP_BYTES // 2) + b"1]"), "byte limit"),
            (FakeResponse(b"{}", url="https://elsewhere.example/x"), "unexpected host"),
        ]
        for outcome, expected in outcomes:
            _, opened = self._opener(outcome)
            with self._keychain(), opened:
                with self.assertRaises(quota.QuotaError) as caught:
                    quota._fetch_cursor_in_process()
            self.assertIn(expected, str(caught.exception))
            self.assertNotIn(SECRET_SIGNATURE, str(caught.exception))

    def test_redirect_never_forwards_credentials(self):
        received = []

        class Sink(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(dict(self.headers))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        sink = http.server.HTTPServer(("127.0.0.1", 0), Sink)
        target = "http://127.0.0.1:{}/steal".format(sink.server_port)

        class Redirect(Sink):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", target)
                self.end_headers()

        origin = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
        threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in (sink, origin)]
        for thread in threads:
            thread.start()
        try:
            with self.assertRaisesRegex(quota.QuotaError, "redirected \\(HTTP 302\\)"):
                quota._http_get_json("http://127.0.0.1:{}/api".format(origin.server_port),
                                     {"Cookie": "WorkosCursorSessionToken=" + SECRET_SIGNATURE})
        finally:
            for server in (sink, origin):
                server.shutdown()
                server.server_close()
        self.assertEqual(received, [])

    def test_non_cursor_endpoints_are_refused_before_keychain(self):
        with patch.object(quota, "_read_keychain_token", side_effect=AssertionError("must not read")), \
                patch.object(quota, "_cursor_worker_argv", side_effect=AssertionError("must not spawn")):
            for url in ("https://evil.example/api/usage-summary", "http://cursor.com/api/usage-summary",
                        "https://cursor.com:8443/api/usage-summary", "https://cursor.com.evil.example/"):
                with self.assertRaisesRegex(quota.QuotaError, "non-Cursor endpoint"):
                    quota.fetch_cursor_keychain(url)

    def test_keychain_and_token_failures_are_safe(self):
        opener, opened = self._opener(AssertionError("no HTTP for bad credentials"))
        cases = [
            ({"exit_code": 44}, "not found"),
            ({"exit_code": 51}, "exited 51"),
            ({"token": "not-a-jwt-" + SECRET_SIGNATURE}, "not a JWT"),
            ({"token": synthetic_jwt(sub="google|12345")}, "not a WorkOS"),
            ({"token": synthetic_jwt(exp=1)}, "expired"),
        ]
        for kwargs, expected in cases:
            with self._keychain(**kwargs), opened:
                with self.assertRaises(quota.QuotaError) as caught:
                    quota._fetch_cursor_in_process()
            self.assertIn(expected, str(caught.exception))
            self.assertNotIn(SECRET_SIGNATURE, str(caught.exception))
        self.assertEqual(opener.requests, [])
        with patch.object(quota.sys, "platform", "linux"):
            with self.assertRaisesRegex(quota.QuotaError, "requires macOS"):
                quota._fetch_cursor_in_process()

    def test_reports_merge_sources_and_cache_never_holds_token(self):
        cache = Path(self.tempdir.name) / "cache.json"
        now = 1763500000
        config = quota_config(cursorKeychain=True)
        record = quota.normalize_cursor_usage({"individualUsage": {"plan": {"totalPercentUsed": 30}}})
        with patch.object(quota, "fetch_usage", side_effect=quota.QuotaError("quota command not found: quota-cli")), \
                patch.object(quota, "fetch_cursor_keychain", return_value=record) as keychain:
            reports = quota.current_reports(config, cache_file=cache, now=now)
            again = quota.current_reports(config, cache_file=cache, now=now + 10)
        self.assertEqual(keychain.call_count, 1)
        for result in (reports, again):
            self.assertEqual(result["cursor"]["status"], quota.STATUS_AVAILABLE)
            self.assertEqual(result["cursor"]["source"], quota.KEYCHAIN_SOURCE)
            self.assertEqual(result["codex"]["status"], quota.STATUS_UNKNOWN)
            self.assertIn("not found", result["codex"]["reason"])
            self.assertEqual(result["codex"]["source"], "quota-cli")
        stored = json.loads(cache.read_text())
        self.assertEqual((stored["command"], stored["sources"]), ("quota-cli", ["cursor-keychain"]))
        self.assertNotIn(SECRET_SIGNATURE, cache.read_text())
        # Turning the provider off is a different source set: the cache misses.
        with patch.object(quota, "fetch_usage", return_value={}) as fetch:
            quota.current_reports(quota_config(), cache_file=cache, now=now + 20)
        self.assertEqual(fetch.call_count, 1)

    def test_cache_identity_cannot_alias_across_commands(self):
        # N-R1: command "quota-cli"+keychain must not share a cache with a
        # command literally named "quota-cli+cursor-keychain" without keychain.
        cache = Path(self.tempdir.name) / "alias.json"
        record = quota.normalize_cursor_usage({"individualUsage": {"plan": {"totalPercentUsed": 100}}})
        with patch.object(quota, "fetch_usage", return_value={}), \
                patch.object(quota, "fetch_cursor_keychain", return_value=record):
            quota.current_reports(quota_config(cursorKeychain=True), cache_file=cache, now=1763500000)
        with patch.object(quota, "fetch_usage", return_value={}) as fetch:
            reports = quota.current_reports(quota_config(command="quota-cli+cursor-keychain"),
                                            cache_file=cache, now=1763500010)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(reports["cursor"]["status"], quota.STATUS_UNKNOWN)
        # A pre-existing cache without the sources field still matches keychain-off.
        quota.write_cache(cache, {"codex": usage_record(("5h", 50, None))}, "quota-cli", fetched_at=1763500000)
        raw = json.loads(cache.read_text())
        del raw["sources"]
        cache.write_text(json.dumps(raw))
        self.assertIsNotNone(quota.read_cache(cache, 1763500010, "quota-cli"))
        self.assertIsNone(quota.read_cache(cache, 1763500010, "quota-cli", ["cursor-keychain"]))

    def test_overflowing_numbers_become_unknown(self):
        # N-R2: 10**1000 overflows float(); it must not raise.
        for value in (10 ** 1000, "1e1000", -(10 ** 1000), float("inf")):
            record = quota.normalize_cursor_usage({"individualUsage": {"plan": {"totalPercentUsed": value}}})
            self.assertIsNone(record["windows"][0]["remainingPercent"], value)
            self.assertEqual(quota._classify(record)[0], quota.STATUS_UNKNOWN)

    def test_truncated_body_is_safe_quota_error(self):
        # N-R3: IncompleteRead is not an OSError; the partial body must not leak.
        class Truncated(FakeResponse):
            def read(self, *args):
                raise http.client.IncompleteRead(b'{"secret":"' + SECRET_SIGNATURE.encode(), 100)

        for outcome in (Truncated(b""), http.client.BadStatusLine(SECRET_SIGNATURE)):
            _, opened = self._opener(outcome)
            with self._keychain(), opened:
                with self.assertRaises(quota.QuotaError) as caught:
                    quota._fetch_cursor_in_process()
            self.assertIn("request failed", str(caught.exception))
            self.assertNotIn(SECRET_SIGNATURE, str(caught.exception))
        _, opened = self._opener(Truncated(b""))
        with self._keychain(), opened, patch.object(quota, "fetch_usage", return_value={}), \
                patch.object(quota, "fetch_cursor_keychain", quota._fetch_cursor_in_process):
            providers, errors = quota.fetch_providers(quota_config(cursorKeychain=True))
        self.assertEqual(providers, {})
        self.assertIn("IncompleteRead", errors["cursor"])

    def _worker(self, body):
        script = Path(self.tempdir.name) / "worker.py"
        script.write_text("import sys, time\n" + body)
        return patch.object(quota, "_cursor_worker_argv", return_value=[sys.executable, str(script)])

    def test_overall_deadline_kills_slow_or_hung_worker(self):
        # N-R4: a slow body read / DNS / never-ending worker must be cut at the
        # overall deadline, not after per-operation socket timeouts.
        for body in ("time.sleep(30)\n",
                     "sys.stdout.write('{\"rec'); sys.stdout.flush(); time.sleep(30)\n",
                     "import os\nos.close(1); os.close(2); time.sleep(30)\n"):
            with self._worker(body):
                started = time.monotonic()
                with self.assertRaisesRegex(quota.QuotaError, "timed out after 0.3s"):
                    quota.fetch_cursor_keychain(timeout=0.3)
                self.assertLess(time.monotonic() - started, 2)

    def test_slow_worker_becomes_unknown_in_reports(self):
        with self._worker("time.sleep(30)\n"), \
                patch.object(quota, "CURSOR_TIMEOUT_SECONDS", 0.3), \
                patch.object(quota, "fetch_usage", return_value={"codex": usage_record(("5h", 50, None))}):
            started = time.monotonic()
            reports = quota.current_reports(quota_config(cursorKeychain=True),
                                            cache_file=Path(self.tempdir.name) / "slow.json", now=1763500000)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(reports["cursor"]["status"], quota.STATUS_UNKNOWN)
        self.assertIn("timed out", reports["cursor"]["reason"])
        self.assertEqual(reports["codex"]["status"], quota.STATUS_AVAILABLE)

    def test_worker_output_is_validated_and_bounded(self):
        cases = [
            ("sys.stdout.write('{\"record\": {\"windows\": [{\"label\": \"Plan\", "
             "\"remainingPercent\": 40, \"resetAt\": null}]}}')\n", None),
            ("sys.stdout.write('{\"error\": \"Cursor rejected the stored token (HTTP 401)\"}')\n", "HTTP 401"),
            ("sys.stdout.write('not json')\n", "invalid output"),
            ("sys.stdout.write('{\"record\": {\"windows\": \"bad\"}}')\n", "invalid output"),
            ("sys.stdout.write('x' * 70000)\n", "byte limit"),
            ("sys.stderr.write('" + SECRET_SIGNATURE + "'); sys.exit(3)\n", "exited 3"),
        ]
        for body, expected in cases:
            with self._worker(body):
                if expected is None:
                    record = quota.fetch_cursor_keychain(timeout=5)
                    self.assertEqual(record["windows"][0]["remainingPercent"], 40)
                    continue
                with self.assertRaises(quota.QuotaError) as caught:
                    quota.fetch_cursor_keychain(timeout=5)
            self.assertIn(expected, str(caught.exception))
            self.assertNotIn(SECRET_SIGNATURE, str(caught.exception))

    def test_worker_entry_prints_only_record_or_classified_error(self):
        for outcome, key in ((quota.normalize_cursor_usage({}), "record"),
                             (quota.QuotaError("Cursor usage request failed (HTTP 500)"), "error"),
                             (RuntimeError(SECRET_SIGNATURE), "error")):
            kwargs = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
            with patch.object(quota, "_fetch_cursor_in_process", **kwargs), \
                    patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(quota._cursor_worker(), 0)
            printed = json.loads(out.getvalue())
            self.assertEqual(list(printed), [key])
            self.assertNotIn(SECRET_SIGNATURE, out.getvalue())

    def test_keychain_failure_is_unknown_even_if_quota_cli_reports_cursor(self):
        providers = {"cursor": usage_record(("Plan", 0, None)), "codex": usage_record(("5h", 50, None))}
        with patch.object(quota, "fetch_usage", return_value=providers), \
                patch.object(quota, "fetch_cursor_keychain",
                             side_effect=quota.QuotaError("Cursor rejected the stored token (HTTP 401)")):
            reports = quota.current_reports(quota_config(cursorKeychain=True),
                                            cache_file=Path(self.tempdir.name) / "c.json", now=1763500000)
        self.assertEqual(reports["cursor"]["status"], quota.STATUS_UNKNOWN)
        self.assertIn("HTTP 401", reports["cursor"]["reason"])
        self.assertEqual(reports["codex"]["status"], quota.STATUS_AVAILABLE)

    def test_config_keeps_version1_compatibility(self):
        base = router.load_config(ROOT / "config.json")
        self.assertNotIn("cursorKeychain", base["quota"])
        for value, valid in ((True, True), (False, True), ("yes", False), (None, False)):
            config = json.loads(json.dumps(base))
            config["quota"]["cursorKeychain"] = value
            if valid:
                self.assertIs(router.validate_config(config)["quota"]["cursorKeychain"], value)
            else:
                with self.assertRaises(ValueError):
                    router.validate_config(config)
        config = json.loads(json.dumps(base))
        config["quota"]["extra"] = True
        with self.assertRaises(ValueError):
            router.validate_config(config)
        path = Path(self.tempdir.name) / "config.json"
        args = type("A", (), {"config": str(path)})()
        answers = iter(["9", "s"])
        with patch("builtins.input", lambda *a, **k: next(answers)), \
                patch("sys.stdout", new_callable=io.StringIO):
            router.settings_menu(args)
        self.assertTrue(router.load_config(path)["quota"]["cursorKeychain"])


class SettingsSaveTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.path = Path(self.tempdir.name) / "config.json"

    def test_save_creates_backup_and_valid_config(self):
        config, fingerprint = router.load_editable_config(self.path)
        self.assertIsNone(fingerprint)
        config["quota"]["enabled"] = True
        backup = router.save_config(self.path, config, fingerprint)
        self.assertIsNone(backup)  # nothing existed to back up
        self.assertEqual(router.load_config(self.path)["quota"]["enabled"], True)
        # Second save: file exists → backup + fingerprint tracked
        config, fingerprint = router.load_editable_config(self.path)
        config["quota"]["unknownPolicy"] = "deny"
        backup = router.save_config(self.path, config, fingerprint)
        self.assertIsNotNone(backup)
        self.assertTrue(backup.exists())
        self.assertEqual(router.load_config(self.path)["quota"]["unknownPolicy"], "deny")

    def test_conflict_detects_external_change(self):
        config, fingerprint = router.load_editable_config(self.path)
        router.save_config(self.path, config, fingerprint)
        config, fingerprint = router.load_editable_config(self.path)
        self.path.write_text(self.path.read_text() + " ")
        with self.assertRaisesRegex(router.RouterError, "changed since"):
            router.save_config(self.path, config, fingerprint)

    def test_corrupt_existing_config_is_never_overwritten(self):
        self.path.write_text("{not json")
        with self.assertRaisesRegex(router.RouterError, "refusing to edit"):
            router.load_editable_config(self.path)
        self.assertEqual(self.path.read_text(), "{not json")

    def test_invalid_edit_refused_before_any_write(self):
        # U-R1: validation must happen before the file is touched.
        config, fingerprint = router.load_editable_config(self.path)
        router.save_config(self.path, config, fingerprint)
        before = self.path.read_bytes()
        config, fingerprint = router.load_editable_config(self.path)
        config["agents"] = {}
        with self.assertRaisesRegex(router.RouterError, "invalid config"):
            router.save_config(self.path, config, fingerprint)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.glob("*.bak.*")), [])

    def test_deleted_file_is_a_conflict_not_a_recreate(self):
        # U-R2: deletion between load and save must not silently recreate.
        config, fingerprint = router.load_editable_config(self.path)
        router.save_config(self.path, config, fingerprint)
        config, fingerprint = router.load_editable_config(self.path)
        self.path.unlink()
        with self.assertRaisesRegex(router.RouterError, "changed since"):
            router.save_config(self.path, config, fingerprint)
        self.assertFalse(self.path.exists())

    def test_backups_are_unique_within_one_second(self):
        # U-R3: successive saves in the same second must not clobber backups.
        config, fingerprint = router.load_editable_config(self.path)
        router.save_config(self.path, config, fingerprint)
        for value in ("deny", "allow"):
            config, fingerprint = router.load_editable_config(self.path)
            config["quota"]["unknownPolicy"] = value
            router.save_config(self.path, config, fingerprint)
        self.assertEqual(len(list(self.path.parent.glob("config.json.bak.*"))), 2)

    def test_default_load_reads_user_config_path(self):
        # U-R4: where settings are saved is where the router loads.
        with tempfile.TemporaryDirectory() as directory:
            config, fingerprint = router.load_editable_config(self.path)
            config["routing"]["default"] = ["codex"]
            router.save_config(self.path, config, fingerprint)
            target = (Path(directory) / "herdr" / "plugins" / "config"
                      / router.PLUGIN_ID / "config.json")
            target.parent.mkdir(parents=True)
            shutil.copy2(str(self.path), str(target))
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": directory}, clear=True):
                self.assertEqual(router.load_config()["routing"]["default"], ["codex"])

    def test_settings_menu_saves_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            args = type("A", (), {"config": str(path)})()
            answers = iter(["3", "4", "s"])
            with patch("builtins.input", lambda *a, **k: next(answers)):
                router.settings_menu(args)
            saved = router.load_config(path)
            self.assertTrue(saved["quota"]["enabled"])
            self.assertEqual(saved["quota"]["unknownPolicy"], "deny")


class KeybindingTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.target = Path(self.tempdir.name) / "config.toml"
        self.env_patch = patch.dict(os.environ, {"HERDR_CONFIG_PATH": str(self.target)})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        patcher = patch.object(router, "_config_check", return_value=(True, "ok"))
        self.check = patcher.start()
        self.addCleanup(patcher.stop)
        reloader = patch.object(router, "_server_reload", return_value=(True, "ok"))
        self.reload = reloader.start()
        self.addCleanup(reloader.stop)

    def _install(self, confirm=False):
        args = type("A", (), {})()
        return router.install_keybinding(args, confirm=confirm)

    def test_install_appends_block_and_backs_up(self):
        self.target.write_text("[keys]\nprefix = \"ctrl+b\"\n")
        with patch("builtins.input", return_value="y"):
            self._install(confirm=True)
        text = self.target.read_text()
        self.assertIn("prefix+alt+a", text)
        self.assertIn("local.agent-router.run", text)
        self.assertTrue(list(self.target.parent.glob("config.toml.bak.*")))
        ok_call = self.check.call_args.args[0]
        self.assertTrue(str(ok_call).endswith("config.toml"))

    def test_existing_binding_is_not_duplicated(self):
        self.target.write_text(
            '[[keys.command]]\nkey = "prefix+alt+a"\ntype = "plugin_action"\n'
            'command = "local.agent-router.run"\ndescription = "Route a task"\n')
        with patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            self._install()
        self.assertIn("already installed", out.getvalue())
        self.assertEqual(self.target.read_text().count("[[keys.command]]"), 1)

    def test_commented_binding_does_not_block_install(self):
        # U-R6: comments mentioning our key/command are not real bindings.
        self.target.write_text(
            '# command = "local.agent-router.run"\n'
            '# key = "prefix+alt+a"\n'
            '[[keys.command]]\nkey = "prefix+alt+b"\ntype = "split"\n'
            'command = "pane.split"\ndescription = "x"\n')
        with patch("sys.stdout", new_callable=__import__("io").StringIO):
            self._install()
        self.assertIn('command = "local.agent-router.run"', self.target.read_text())

    def test_external_change_during_install_is_a_conflict(self):
        # U-R5: if the original TOML changes between check/confirm and write,
        # refuse rather than overwrite with the stale candidate.
        self.target.write_text("[keys]\n")
        def _mutate(candidate):
            self.target.write_text("[keys]\n# touched by another process\n")
            return True, "ok"
        self.check.side_effect = _mutate
        with self.assertRaisesRegex(router.RouterError, "changed while validating"):
            self._install()
        self.assertEqual(self.target.read_text(), "[keys]\n# touched by another process\n")
        self.assertEqual(list(self.target.parent.glob("config.toml.bak.*")), [])

    def test_key_conflict_aborts(self):
        self.target.write_text('split_horizontal = "prefix+alt+a"\n')
        with self.assertRaisesRegex(router.RouterError, "already bound"):
            self._install()

    def test_failed_config_check_saves_nothing(self):
        self.target.write_text("[keys]\n")
        self.check.return_value = (False, "duplicate key")
        with self.assertRaisesRegex(router.RouterError, "nothing was saved"):
            self._install()
        self.assertEqual(self.target.read_text(), "[keys]\n")

    def test_declined_confirmation_writes_nothing(self):
        with patch("builtins.input", return_value="n"):
            self._install(confirm=True)
        self.assertFalse(self.target.exists())

    def test_install_reports_reload_result(self):
        with patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            self._install()
        self.assertIn("active", out.getvalue())
        self.reload.assert_called_once()
        self.reload.return_value = (False, "no server")
        with patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            self.target2 = self.target.parent / "other.toml"
            with patch.dict(os.environ, {"HERDR_CONFIG_PATH": str(self.target2)}):
                self._install()
        self.assertIn("activation failed", out.getvalue())
        self.assertTrue(self.target2.exists())  # save itself succeeded


class HomeMenuTests(unittest.TestCase):
    def _run(self, answers):
        feed = iter(answers)
        with patch.object(router.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", lambda *a, **k: next(feed)), \
                patch.object(router, "run_task", return_value={"pane_id": "w1:p9"}) as run, \
                patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            result = router.interactive(type("A", (), {"config": None})())
        return result, run, out.getvalue()

    def test_task_start_passes_choices_to_run_task(self):
        result, run, _ = self._run(["t", "review", "codex", "調べて"])
        self.assertEqual(result, {"pane_id": "w1:p9"})
        self.assertEqual(run.call_args.args[1:], ("review", "調べて", "codex"))

    def test_invalid_inputs_return_to_menu_without_launch(self):
        result, run, out = self._run([
            "t", "bogus",
            "t", "general", "gemini",
            "t", "general", "auto", "two\tparts",
            "t", "general", "auto", "   ",
            "zzz", "x"])
        self.assertEqual(result, {"exit": "x"})
        run.assert_not_called()
        for message in ("Unknown task type", "Unknown agent", "control characters",
                        "must not be empty", "Unknown choice"):
            self.assertIn(message, out)

    def test_submenu_errors_keep_menu_alive(self):
        with patch.object(router, "quota_view", side_effect=router.RouterError("bad config")), \
                patch.object(router, "settings_menu", side_effect=router.RouterError("corrupt")), \
                patch.object(router, "install_keybinding", side_effect=router.RouterError("dup")):
            result, run, out = self._run(["q", "s", "k", ""])
        self.assertEqual(result, {"exit": "enter"})
        for message in ("bad config", "corrupt", "dup"):
            self.assertIn(message, out)


DEVIN_PICKER = (
    "Running rg over the repo\n"
    "❭ Allow       ← ◼◼◼◼ → Once     Exec(rg)\n"
    "  Bypass mode\n"
    "  Deny\n"
    "\n"
    "↑↓ select · ←→ 1-4 scope · e edit · ↵ confirm · esc cancel\n"
)
DEVIN_IDLE_FOOTER = "\n❭ \ncontext: 12% · model x\n"


def agent_entry(pane_id, agent="devin", status="idle", seq=1, workspace="w1"):
    return {"pane_id": pane_id, "agent": agent, "agent_status": status,
            "state_change_seq": seq, "workspace_id": workspace}


def notification_response(shown, reason):
    return json.dumps({"result": {"type": "notification_show", "shown": shown,
                                  "reason": reason}, "id": "cli:test"}).encode()


def run_watch(inp_text, agents, notify_enabled=False, notify_outcome=None):
    """Drive monitor.run with a fake herdr serving the given agent entries.
    Returns (output text, focus calls, notify outcomes seen in the UI)."""
    calls = []

    def fake(args, timeout, limit, label):
        calls.append(tuple(args[:2]) + tuple(args[2:3]))
        if args[:2] == ["agent", "list"]:
            entries = agents() if callable(agents) else agents
            return 0, json.dumps({"result": {"agents": entries}}).encode(), b""
        if args[:2] == ["notification", "show"]:
            if notify_outcome is not None:
                return notify_outcome
            return 0, notification_response(True, "shown"), b""
        return 0, b"{}", b""

    read_fd, write_fd = os.pipe()
    os.write(write_fd, inp_text.encode())
    os.close(write_fd)
    with os.fdopen(read_fd) as inp, patch.object(monitor, "_herdr", side_effect=fake), \
            patch.object(monitor, "MIN_INTERVAL", 0.01):
        out = io.StringIO()
        monitor.run("w1", interval=0.01, notify_enabled=notify_enabled, inp=inp, out=out)
    focus_calls = [c[2] for c in calls if len(c) > 2 and c[:2] == ("agent", "focus")]
    return out.getvalue(), focus_calls, calls


def blocked_entries(count, workspace="w1"):
    return [agent_entry("{}:p{:02d}".format(workspace, i), agent="cursor", status="blocked")
            for i in range(1, count + 1)]


class MonitorDetectionTests(unittest.TestCase):
    def test_real_devin_picker_is_a_candidate(self):
        self.assertTrue(monitor.devin_candidate(DEVIN_PICKER))
        self.assertTrue(monitor.devin_candidate(DEVIN_PICKER.replace("❭ Allow", "  Allow")
                                                .replace("  Deny", "❭ Deny")))

    def test_input_box_history_and_normal_replies_are_not_candidates(self):
        cases = {
            "typed into input box": "❭ allow\n  deny" + DEVIN_IDLE_FOOTER,
            "quoted picker in history": DEVIN_PICKER + "Got it, continuing." + DEVIN_IDLE_FOOTER,
            "normal reply listing options": "Options:\nAllow\nDeny\nBypass mode\n",
            "footer without deny": "❭ Allow  Once\n  Bypass mode\n↑↓ select · ↵ confirm · esc cancel\n",
            "footer without allow": "  Deny\n↑↓ select · ↵ confirm · esc cancel\n",
            "footer not at bottom": DEVIN_PICKER + "a\nb\nc\n",
            "prose mentioning footer": "❭ Allow\n  Deny\nthe ↑↓ select · ↵ confirm · esc cancel footer\n",
            "empty / read noise": "",
        }
        for name, text in cases.items():
            self.assertFalse(monitor.devin_candidate(text), name)

    def test_categories(self):
        self.assertEqual(monitor.categorize("cursor", "blocked"), monitor.WAITING)
        self.assertEqual(monitor.categorize("devin", "blocked", None), monitor.WAITING)
        self.assertIsNone(monitor.categorize("devin", "done", None))  # M-R2
        self.assertIsNone(monitor.categorize("codex", "working"))
        self.assertEqual(monitor.categorize("devin", "idle", None), monitor.UNKNOWN)
        self.assertEqual(monitor.categorize("devin", "idle", True), monitor.CANDIDATE)
        self.assertIsNone(monitor.categorize("devin", "idle", False))
        self.assertEqual(monitor.categorize("cursor", "unknown"), monitor.UNDETECTABLE)


class MonitorEpisodeTests(unittest.TestCase):
    def _panes(self, **categories):
        return {pane: {"agent": "cursor", "status": "x", "seq": 1, "category": category}
                for pane, category in categories.items()}

    def test_one_notification_per_episode_and_renotify_after_clear(self):
        state = monitor.WatchState()
        kinds = lambda events: [(kind, pane) for kind, pane, _, _ in events]
        self.assertEqual(kinds(state.step(self._panes(**{"w1:p2": monitor.WAITING}), 1)), [("new", "w1:p2")])
        self.assertEqual(state.step(self._panes(**{"w1:p2": monitor.CANDIDATE}), 2), [])
        self.assertEqual(state.step(self._panes(**{"w1:p2": monitor.WAITING}), 3), [])
        self.assertEqual(state.step(self._panes(**{"w1:p2": monitor.UNKNOWN}), 4), [])
        self.assertEqual(state.step(self._panes(**{"w1:p2": monitor.UNDETECTABLE}), 5), [])
        self.assertEqual(state.step(None, 6, error="timeout"), [])
        self.assertIn("状態不明", state.banner)
        self.assertEqual(state.entries["w1:p2"]["since"], 1)
        self.assertEqual(kinds(state.step(self._panes(**{"w1:p2": None}), 7)), [("cleared", "w1:p2")])
        self.assertEqual(kinds(state.step(self._panes(**{"w1:p2": monitor.WAITING}), 8)), [("new", "w1:p2")])

    def test_gone_only_from_a_complete_list(self):
        state = monitor.WatchState()
        state.step(self._panes(**{"w1:p2": monitor.WAITING}), 1)
        self.assertEqual(state.step(None, 2, error="malformed agent entry"), [])
        self.assertIn("w1:p2", state.entries)
        events = state.step({}, 3)
        self.assertEqual([(kind, pane) for kind, pane, _, _ in events], [("gone", "w1:p2")])

    def test_agent_change_on_same_pane_clears_the_episode(self):
        state = monitor.WatchState()
        state.step(self._panes(**{"w1:p2": monitor.WAITING}), 1)
        panes = {"w1:p2": {"agent": "codex", "status": "blocked", "seq": 2, "category": monitor.WAITING}}
        self.assertEqual([kind for kind, _, _, _ in state.step(panes, 2)], ["cleared", "new"])


class MonitorObserveTests(unittest.TestCase):
    def _observe(self, state, agents, now, reads, max_reads=monitor.MAX_READS_PER_CYCLE):
        def read(pane_id):
            reads.append(pane_id)
            return results.get(pane_id)
        results = self.results
        with patch.object(monitor, "list_agents",
                          return_value={a["pane_id"]: {"agent": a["agent"], "status": a["agent_status"],
                                                       "seq": a["state_change_seq"]} for a in agents}):
            return monitor.observe("w1", state, now, read=read, max_reads=max_reads)

    def test_state_change_forces_fresh_read_and_no_stale_renotify(self):
        # M-R3: waiting -> working (cleared) -> idle within the read TTL must
        # re-read the screen instead of reusing the earlier True.
        state, reads = monitor.WatchState(), []
        self.results = {"w1:p2": True}
        panes, _ = self._observe(state, [agent_entry("w1:p2", seq=1)], 100, reads)
        self.assertEqual([k for k, *_ in state.step(panes, 100)], ["new"])
        panes, _ = self._observe(state, [agent_entry("w1:p2", status="working", seq=2)], 101, reads)
        self.assertEqual([k for k, *_ in state.step(panes, 101)], ["cleared"])
        self.results = {"w1:p2": False}
        panes, _ = self._observe(state, [agent_entry("w1:p2", seq=3)], 102, reads)
        self.assertEqual(state.step(panes, 102), [])
        self.assertEqual(reads, ["w1:p2", "w1:p2"])
        # A changed pane that cannot be read this cycle is unknown, not stale True.
        self.results = {"w1:p2": True}
        self._observe(state, [agent_entry("w1:p2", seq=3)], 110, reads)
        panes, _ = self._observe(state, [agent_entry("w1:p2", seq=4)], 111, reads, max_reads=0)
        self.assertEqual(panes["w1:p2"]["category"], monitor.UNKNOWN)

    def test_expired_unread_result_is_unknown_but_keeps_episode(self):
        # M-R6: an expired True that is not re-read this cycle must not count.
        state, reads = monitor.WatchState(), []
        state.step({"w1:p2": {"agent": "devin", "status": "idle", "seq": 2,
                              "category": monitor.CANDIDATE}}, 1)
        state.read_at["w1:p2"], state.read_key["w1:p2"], state.read_result["w1:p2"] = 1, ("idle", 2), True
        self.results = {}
        panes, _ = self._observe(state, [agent_entry("w1:p2", seq=2)], 100, reads, max_reads=0)
        self.assertEqual(panes["w1:p2"]["category"], monitor.UNKNOWN)
        self.assertEqual(state.step(panes, 100), [])
        self.assertTrue(state.entries["w1:p2"]["episode"])

    def test_read_cap_is_fair_across_panes(self):
        # M-R4: with more due panes than the cap, every pane is read in turn.
        state, reads = monitor.WatchState(), []
        self.results = {}
        agents = [agent_entry("w1:p{}".format(i)) for i in range(6)]
        for now in (100, 105, 110):
            self._observe(state, agents, now, reads)
        self.assertEqual(set(reads), {a["pane_id"] for a in agents})
        self.assertLessEqual(max(reads.count(a["pane_id"]) for a in agents) -
                             min(reads.count(a["pane_id"]) for a in agents), 1)


class MonitorHerdrIOTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)

    def _stub(self, body):
        script = Path(self.tempdir.name) / "herdr"
        script.write_text("#!/usr/bin/env python3\nimport sys, time, json\n" + body)
        script.chmod(0o755)
        return patch.dict(os.environ, {"HERDR_BIN_PATH": str(script)})

    def _list(self, agents):
        payload = Path(self.tempdir.name) / "agents.json"
        payload.write_text(json.dumps({"result": {"agents": agents}}))
        return self._stub("sys.stdout.write(open({!r}).read())\n".format(str(payload)))

    def test_list_filters_workspace_and_rejects_malformed_entries(self):
        good = [agent_entry("w1:p1", agent="cursor", status="blocked"), agent_entry("w2:p1", workspace="w2"),
                {"pane_id": "w1:p9", "agent": None, "workspace_id": "w1"}]
        with self._list(good):
            panes = monitor.list_agents("w1")
        self.assertEqual(list(panes), ["w1:p1"])
        for bad in (["oops"], [{"pane_id": "w1:p3"}], [agent_entry("w1:p1\x1b]0;evil\x07")],
                    [dict(agent_entry("w1:p1"), agent=7)]):
            with self._list(good + bad), self.assertRaisesRegex(monitor.WatchError, "malformed"):
                monitor.list_agents("w1")

    def test_limits_and_diagnostics_are_fixed_and_safe(self):
        cases = [
            ("time.sleep(30)\n", "timeout", 0.3),
            ("sys.stdout.write('x' * (5 * 1024 * 1024))\n", "output limit", 10),
            ("sys.stderr.write(json.dumps({'error': {'code': 'agent_not_found', "
             "'message': 'SECRET \\x1b]0;x\\x07'}})); sys.exit(1)\n", "agent_not_found", 10),
            ("print('SECRET \\x1b[2J'); sys.exit(2)\n", "exit 2", 10),
            ("print('not json SECRET')\n", "invalid response", 10),
        ]
        for body, expected, timeout in cases:
            with self._stub(body), patch.object(monitor, "LIST_TIMEOUT", timeout):
                with self.assertRaises(monitor.WatchError) as caught:
                    monitor.list_agents("w1")
            self.assertEqual(str(caught.exception), expected)

    def test_read_returns_only_a_boolean(self):
        with self._stub("sys.stdout.write({!r})\n".format(DEVIN_PICKER)):
            self.assertIs(monitor.read_candidate("w1:p2"), True)
        with self._stub("sys.exit(1)\n"):
            self.assertIsNone(monitor.read_candidate("w1:p2"))
        with self._stub("time.sleep(30)\n"), patch.object(monitor, "READ_TIMEOUT", 0.3):
            self.assertIsNone(monitor.read_candidate("w1:p2"))

    def test_notification_uses_positional_title_without_body(self):
        log = Path(self.tempdir.name) / "argv.json"
        body = ("open({!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
                "print(json.dumps({{'result': {{'type': 'notification_show', 'shown': True, "
                "'reason': 'shown'}}}}))\n").format(str(log))
        with self._stub(body):
            self.assertEqual(monitor.notify(monitor.WAITING, "w1:p2", "cursor"), ("shown", "shown"))
        self.assertEqual(json.loads(log.read_text()),
                         ["notification", "show", "入力待ち(Herdr) w1:p2 cursor"])

    def test_run_loop_focuses_only_on_selection_and_never_sends_input(self):
        calls = []

        def fake(args, timeout, limit, label):
            calls.append(tuple(args[:2]))
            if args[:2] == ["agent", "list"]:
                body = {"result": {"agents": [agent_entry("w1:p2", agent="cursor", status="blocked")]}}
                return 0, json.dumps(body).encode(), b""
            if args[:2] == ["notification", "show"]:
                return 0, notification_response(True, "shown"), b""
            return 0, b"{}", b""

        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"1\nx\n")
        os.close(write_fd)
        with os.fdopen(read_fd) as inp, patch.object(monitor, "_herdr", side_effect=fake), \
                patch.object(monitor, "MIN_INTERVAL", 0.01):
            out = io.StringIO()
            monitor.run("w1", interval=0.01, notify_enabled=True, inp=inp, out=out)
        self.assertEqual(calls.count(("notification", "show")), 1)
        self.assertIn(("agent", "focus"), calls)
        self.assertTrue(set(calls) <= {("agent", "list"), ("notification", "show"), ("agent", "focus")})
        self.assertIn("入力待ち(Herdr)", out.getvalue())
        self.assertIn("フォーカス: w1:p2", out.getvalue())

    def test_run_rejects_bad_numbers_and_intervals_safely(self):
        def fake(args, timeout, limit, label):
            calls.append(tuple(args[:2]))
            body = {"result": {"agents": [agent_entry("w1:p2", agent="cursor", status="blocked")]}}
            return 0, json.dumps(body).encode(), b""

        calls = []
        read_fd, write_fd = os.pipe()
        os.write(write_fd, "0\n9\n{}\n²\n-1\n\x1b[200~x\x1b[201~\n".format("9" * 400).encode())
        os.close(write_fd)
        with os.fdopen(read_fd) as inp, patch.object(monitor, "_herdr", side_effect=fake), \
                patch.object(monitor, "MIN_INTERVAL", 0.01):
            out = io.StringIO()
            monitor.run("w1", interval=0.01, inp=inp, out=out)
        self.assertNotIn(("agent", "focus"), calls)
        self.assertNotIn(("notification", "show"), calls)  # notify stays off by default
        self.assertEqual(out.getvalue().count("番号が範囲外"), 2)
        self.assertEqual(out.getvalue().count("不明な入力"), 3)
        for bad in ("nan", "inf", "-inf", "0.5", "x"):
            with self.assertRaises(ValueError):
                monitor.valid_interval(bad)
            with patch.object(sys, "argv", ["router.py", "watch", "--once", "--interval", bad]), \
                    patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
                router.main()


class MonitorPaginationTests(unittest.TestCase):
    def test_snapshot_json_returns_every_row_past_one_page(self):
        for count in (0, 20, 21, 45):
            entries = blocked_entries(count)
            with patch.object(monitor, "list_agents",
                              return_value={a["pane_id"]: {"agent": a["agent"],
                                                           "status": a["agent_status"],
                                                           "seq": a["state_change_seq"]}
                                            for a in entries}):
                result = monitor.snapshot("w1")
            self.assertEqual(len(result), count)
            self.assertTrue(all(row["category"] == monitor.WAITING for row in result))

    def test_page_window_boundaries_and_clamping(self):
        rows = [("w1:p{:02d}".format(i), {"category": monitor.WAITING, "since": 1, "agent": "cursor"})
                for i in range(1, 46)]
        for total, pages in ((20, 1), (21, 2), (45, 3)):
            visible, page, count = monitor.page_window(rows[:total], 0)
            self.assertEqual((len(visible), page, count), (min(total, 20), 0, pages))
        visible, page, count = monitor.page_window(rows, 1)
        self.assertEqual((len(visible), page, count), (20, 1, 3))
        visible, page, count = monitor.page_window(rows, 2)
        self.assertEqual((len(visible), page, count), (5, 2, 3))
        # Past the end or negative: clamped into range, never a dead page.
        self.assertEqual(monitor.page_window(rows, 3)[1:], (2, 3))
        self.assertEqual(monitor.page_window(rows, -1)[1:], (0, 3))
        self.assertEqual(monitor.page_window([], 4)[1:], (0, 1))

    def test_render_shows_total_range_and_page(self):
        state = monitor.WatchState()
        panes = {"w1:p{:02d}".format(i): {"agent": "cursor", "status": "blocked", "seq": 1,
                                          "category": monitor.WAITING} for i in range(1, 46)}
        state.step(panes, 1)
        out = io.StringIO()
        visible, page = monitor.render(state, "w1", False, None, out, page=0)
        text = out.getvalue()
        self.assertIn("全45件", text)
        self.assertIn("表示 1-20", text)
        self.assertIn("ページ 1/3", text)
        self.assertEqual(len(visible), 20)
        self.assertIn("[20]", text)
        self.assertNotIn("[21]", text)
        out = io.StringIO()
        visible, page = monitor.render(state, "w1", False, None, out, page=2)
        self.assertIn("表示 41-45", out.getvalue())
        self.assertIn("ページ 3/3", out.getvalue())
        self.assertEqual(len(visible), 5)
        # Numbers restart at 1 within the visible page.
        row41 = next(line for line in out.getvalue().splitlines() if "w1:p41" in line)
        self.assertTrue(row41.startswith("  [1] "), row41)
        # Empty state: no pagination header, just the idle line.
        empty = monitor.WatchState()
        out = io.StringIO()
        monitor.render(empty, "w1", False, None, out)
        self.assertIn("待ち・不明なし", out.getvalue())
        self.assertNotIn("件  表示", out.getvalue())  # no pagination header without rows

    def test_run_second_page_numbers_focus_their_own_rows(self):
        out, focus_calls, _ = run_watch(">\n1\nx\n", blocked_entries(21))
        self.assertIn("ページ 2/2", out)
        self.assertIn("表示 21-21", out)
        self.assertEqual(focus_calls, ["w1:p21"])
        self.assertIn("フォーカス: w1:p21", out)

    def test_run_prev_and_next_aliases_move_pages(self):
        out, focus_calls, _ = run_watch("next\n<\n1\nx\n", blocked_entries(45))
        self.assertIn("ページ 2/3", out)
        self.assertIn("prev", out)  # key legend mentions the aliases
        # After next then < we are back on page 1, whose first row is w1:p01.
        self.assertEqual(focus_calls, ["w1:p01"])
        out, _, _ = run_watch("prev\nx\n", blocked_entries(45))
        self.assertIn("ページ 1/3", out)
        self.assertNotIn("ページ 2/3", out)

    def test_run_page_is_clamped_when_rows_shrink(self):
        calls = {"n": 0}

        def agents():
            calls["n"] += 1
            return blocked_entries(45 if calls["n"] <= 2 else 3)

        out, _, _ = run_watch(">\n\nx\n", agents)
        self.assertIn("ページ 2/3", out)  # reached page 2 while 45 rows existed
        self.assertIn("全3件", out)
        # After the shrink the UI is corrected back to a valid page.
        tail = out[out.rindex("全3件"):]
        self.assertIn("ページ 1/1", tail)
        self.assertNotIn("ページ 2/", tail)

    def test_notifications_cover_rows_beyond_the_visible_page(self):
        with patch.object(monitor, "notify", return_value=("shown", "shown")) as mocked:
            out, _, _ = run_watch("x\n", blocked_entries(25), notify_enabled=True)
        # Notification is driven by episode events, not by the 20-row page.
        self.assertEqual(mocked.call_count, 25)
        panes = {call.args[1] for call in mocked.call_args_list}
        self.assertEqual(len(panes), 25)
        # The UI log is bounded, but the classification lines are shown.
        self.assertIn("通知表示済み(Herdr)", out)


class MonitorNotifyClassificationTests(unittest.TestCase):
    def test_valid_responses_are_shown_or_suppressed(self):
        payload = {"result": {"type": "notification_show", "shown": True, "reason": "shown"}}
        self.assertEqual(monitor.classify_notification(payload), ("shown", "shown"))
        payload["result"]["extra"] = "forward compatible"
        self.assertEqual(monitor.classify_notification(payload), ("shown", "shown"))
        for reason in ("disabled", "rate_limited", "no_foreground_client", "busy"):
            payload = {"result": {"type": "notification_show", "shown": False, "reason": reason},
                       "id": "x"}
            self.assertEqual(monitor.classify_notification(payload), ("suppressed", reason))

    def test_invalid_shapes_and_inconsistencies_are_never_success(self):
        valid = {"type": "notification_show", "shown": True, "reason": "shown"}
        bad = [
            None, {}, [], {"result": None}, {"result": {}}, {"result": "x"},
            {"error": {"code": "bad_request", "message": "SECRET"}},  # error only
            {"error": {"code": "bad_request"}, "result": None},
            {"result": {"type": "notification_show"}},  # missing shown/reason
            {"result": {"type": "other", "shown": True, "reason": "shown"}},
            {"result": {"type": "notification_show", "shown": 1, "reason": "shown"}},
            {"result": {"type": "notification_show", "shown": "true", "reason": "shown"}},
            {"result": {"type": "notification_show", "shown": True, "reason": "delivered"}},
            # Inconsistent shown/reason pairs:
            {"result": {"type": "notification_show", "shown": True, "reason": "disabled"}},
            {"result": {"type": "notification_show", "shown": False, "reason": "shown"}},
            {"result": {"type": "notification_show", "shown": True, "reason": "rate_limited"}},
            # I2-R1: an error member contradicting a success-looking result.
            {"error": {"code": "bad_request", "message": "SECRET"}, "result": dict(valid)},
            {"error": {"code": "bad_request", "message": "SECRET"},
             "result": {"type": "notification_show", "shown": False, "reason": "busy"}},
        ]
        for payload in bad:
            outcome, detail = monitor.classify_notification(payload)
            self.assertEqual((outcome, detail), ("failed", "invalid response"), payload)
            self.assertNotIn("SECRET", detail)
            self.assertNotIn("bad_request", detail)  # fixed classification only

    def test_notify_transport_and_shape_errors_are_fixed_classifications(self):
        def outcome(result):
            with patch.object(monitor, "_herdr", return_value=result):
                return monitor.notify(monitor.WAITING, "w1:p1", "cursor")

        self.assertEqual(outcome((0, notification_response(True, "shown"), b"")), ("shown", "shown"))
        self.assertEqual(outcome((0, notification_response(False, "busy"), b"")), ("suppressed", "busy"))
        self.assertEqual(outcome((0, b"not json", b"")), ("failed", "invalid response"))
        self.assertEqual(outcome((0, b"{}", b"")), ("failed", "invalid response"))
        error = json.dumps({"error": {"code": "server_error", "message": "SECRET detail"}}).encode()
        self.assertEqual(outcome((1, b"", error)), ("failed", "server_error"))
        self.assertEqual(outcome((2, b"", b"")), ("failed", "exit 2"))
        with patch.object(monitor, "_herdr", side_effect=monitor.WatchError("timeout")):
            self.assertEqual(monitor.notify(monitor.WAITING, "w1:p1", "cursor"), ("failed", "timeout"))
        # No remote text ever leaks into the detail.
        outcome_, detail = outcome((0, json.dumps({"result": "SECRET"}).encode(), b""))
        self.assertNotIn("SECRET", detail)
        self.assertNotIn("SECRET", str(outcome((1, b"", b"SECRET raw stderr"))))

    def test_ui_displays_shown_suppressed_and_failed_classifications(self):
        agents = blocked_entries(1)
        out, _, _ = run_watch("x\n", agents, notify_enabled=True)
        self.assertIn("通知表示済み(Herdr) w1:p01", out)
        out, _, _ = run_watch("x\n", agents, notify_enabled=True,
                              notify_outcome=(0, notification_response(False, "disabled"), b""))
        self.assertIn("通知抑制:disabled w1:p01", out)
        out, _, _ = run_watch("x\n", agents, notify_enabled=True,
                              notify_outcome=(0, b"garbage", b""))
        self.assertIn("通知失敗:invalid response w1:p01", out)

    def test_episode_dedup_is_kept_with_classification(self):
        # The second poll of the same episode must not notify again, whatever
        # the first outcome was.
        with patch.object(monitor, "notify", return_value=("suppressed", "rate_limited")) as mocked:
            run_watch("\n\nx\n", blocked_entries(1), notify_enabled=True)
        self.assertEqual(mocked.call_count, 1)


class WatchLaunchTests(unittest.TestCase):
    def test_open_watch_splits_beside_source_pinned_to_workspace(self):
        source = {"pane_id": "w1:p1", "workspace_id": "w1", "cwd": "/elsewhere"}
        with patch.object(router, "herdr", return_value={"plugin_pane": {"pane": {"pane_id": "w1:p7"}}}) as host:
            result = router.open_watch(source)
        args = host.call_args.args
        self.assertEqual(result, {"watch": "w1:p7", "workspace": "w1"})
        for pair in (("--entrypoint", "watch"), ("--placement", "split"), ("--target-pane", "w1:p1"),
                     ("--env", "ROUTER_WATCH_WORKSPACE=w1")):
            self.assertIn(pair[1], args[args.index(pair[0]) + 1:])
        self.assertNotIn("--cwd", args)
        with self.assertRaises(router.RouterError):
            router.open_watch({"pane_id": "w1:p1", "workspace_id": "w1\x1b]0;x"})

    def test_home_menu_watch_opens_pane_and_ends_overlay(self):
        feed = iter(["w"])
        with patch.object(router.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", lambda *a, **k: next(feed)), \
                patch.object(router, "open_watch", return_value={"watch": "w1:p7", "workspace": "w1"}) as opened, \
                patch("sys.stdout", new_callable=io.StringIO):
            result = router.interactive(type("A", (), {"config": None})())
        self.assertEqual(result["watch"], "w1:p7")
        opened.assert_called_once_with()

    def test_watch_once_prints_categories_without_screen_text(self):
        panes = {"w1:p2": {"agent": "cursor", "status": "blocked", "seq": 3},
                 "w1:p3": {"agent": "codex", "status": "working", "seq": 1}}
        argv = ["router.py", "watch", "--workspace", "w1", "--once"]
        with patch.object(monitor, "list_agents", return_value=panes), patch.object(sys, "argv", argv), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(router.main(), 0)
        self.assertEqual(json.loads(out.getvalue()),
                         [{"pane_id": "w1:p2", "agent": "cursor", "category": monitor.WAITING}])
        with patch.object(sys, "argv", ["router.py", "watch", "--workspace", "bad id", "--once"]), \
                patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(router.main(), 1)

    def test_manifest_declares_watch_action_and_split_pane(self):
        text = (ROOT / "herdr-plugin.toml").read_text()
        self.assertIn('command = ["python3", "scripts/router.py", "open-watch"]', text)
        self.assertIn('id = "watch"\ntitle = "Agent Router Watch"\nplacement = "split"', text)


class MenuRenderTests(unittest.TestCase):
    def test_quota_status_lines(self):
        config = router.load_config(ROOT / "config.json")
        config["quota"] = quota_config()
        reports = {"cursor": {"status": "available", "reason": None,
                              "summary": "Plan 80% left", "windows": [],
                              "accountLabel": None, "fetchedAt": 1763500000, "source": "quota-cli"},
                   "codex": {"status": "unknown", "reason": "provider not reported",
                             "summary": "", "windows": [], "accountLabel": None,
                             "fetchedAt": None, "source": "quota-cli"},
                   "claude": {"status": "available", "reason": None,
                              "summary": "5h 90% left", "windows": [],
                              "accountLabel": None, "fetchedAt": 1763500000, "source": "quota-cli"},
                   "devin": {"status": "unknown", "reason": quota.UNSUPPORTED_AGENTS["devin"],
                             "summary": "", "windows": [], "accountLabel": None,
                             "fetchedAt": None, "source": "unsupported"}}
        text = router.render_quota_status(config, reports)
        self.assertIn("Plan 80% left", text)
        self.assertIn("provider not reported", text)
        self.assertIn("no usage provider exists for devin", text)
        self.assertIn("enabled", text)

    def test_candidates_render_shows_skip_reasons(self):
        config = enable_quota(router.load_config(ROOT / "config.json"))
        exhausted = {"status": "exhausted", "reason": "Plan 0% left", "summary": "",
                     "windows": [], "accountLabel": None, "fetchedAt": 1, "source": "quota-cli"}
        ok = {"status": "available", "reason": None, "summary": "", "windows": [],
              "accountLabel": None, "fetchedAt": 1, "source": "quota-cli"}
        reports = {"cursor": exhausted, "codex": ok, "claude": ok, "devin": ok}
        with patch.object(router.shutil, "which", return_value="/bin/agent"):
            text = router.render_candidates(config, reports)
        self.assertIn("{:13} → codex".format("implement"), text)
        self.assertIn("quota exhausted", text)




class FourAgentConfigTests(unittest.TestCase):
    def _write(self, config):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "config.json"
        path.write_text(json.dumps(config))
        return path

    def _v1_two_agent_config(self):
        return {
            "version": 1,
            "agents": {"cursor": {"enabled": True}, "codex": {"enabled": False}},
            "routing": {"default": ["codex", "cursor"],
                        "policies": {"review": ["codex"]}},
            "quota": {"enabled": True, "command": "quota-cli",
                      "ttlSeconds": 300, "unknownPolicy": "deny"},
        }

    def test_v1_two_agent_config_normalizes_new_agents_without_rewriting(self):
        path = self._write(self._v1_two_agent_config())
        before = path.read_bytes()
        config = router.load_config(path)
        # Missing claude/devin normalized to the bundled default in memory.
        self.assertTrue(config["agents"]["claude"]["enabled"])
        self.assertTrue(config["agents"]["devin"]["enabled"])
        # Existing explicit values and routing order are preserved as-is.
        self.assertFalse(config["agents"]["codex"]["enabled"])
        self.assertEqual(config["routing"]["default"], ["codex", "cursor"])
        self.assertEqual(config["routing"]["policies"], {"review": ["codex"]})
        self.assertEqual(config["quota"]["unknownPolicy"], "deny")
        # No file rewrite happens at load time.
        self.assertEqual(path.read_bytes(), before)
        with patch.object(router.shutil, "which", return_value="/bin/agent"):
            # review's preserved order is ["codex"] and codex is disabled: nothing is available.
            with self.assertRaises(router.RouterError):
                router.choose(config, "review")
            # default ["codex", "cursor"] skips disabled codex and picks cursor.
            agent, skipped = router.choose(config, "general")
            self.assertEqual(agent, "cursor")
            self.assertIn("disabled", skipped[0])

    def test_agents_requires_cursor_codex_and_known_names(self):
        for mutate in (
            lambda c: c.update(agents={}),
            lambda c: c["agents"].pop("cursor"),
            lambda c: c["agents"].update(gemini={"enabled": True}),
            lambda c: c["agents"].update(claude={"enabled": "yes"}),
        ):
            config = self._v1_two_agent_config()
            mutate(config)
            path = self._write(config)
            with self.assertRaises(router.RouterError):
                router.load_config(path)

    def test_bundled_policies_keep_cursor_codex_order_with_claude_devin_fallback(self):
        config = router.load_config(ROOT / "config.json")
        self.assertEqual(config["routing"]["default"], ["cursor", "codex", "claude", "devin"])
        self.assertEqual(config["routing"]["policies"]["review"], ["codex", "cursor", "claude", "devin"])
        with patch.object(router.shutil, "which", return_value="/bin/agent"):
            self.assertEqual(router.choose(config, "implement")[0], "cursor")
            self.assertEqual(router.choose(config, "review")[0], "codex")
            self.assertEqual(router.choose(config, "implement", "claude")[0], "claude")
            self.assertEqual(router.choose(config, "implement", "devin")[0], "devin")
        # Missing executables fall through in order with reasons.
        present = {"cursor-agent": None, "codex": None, "claude": "/bin/claude", "devin": "/bin/devin"}
        with patch.object(router.shutil, "which", side_effect=lambda name: present.get(name)):
            agent, skipped = router.choose(config, "implement")
        self.assertEqual(agent, "claude")
        self.assertEqual(len(skipped), 2)
        self.assertIn("executable missing", skipped[0])
        # A disabled claude falls through to devin.
        config["agents"]["claude"]["enabled"] = False
        with patch.object(router.shutil, "which", side_effect=lambda name: present.get(name)):
            agent, skipped = router.choose(config, "implement")
        self.assertEqual(agent, "devin")
        self.assertTrue(any("disabled" in reason for reason in skipped))


class FourAgentLaunchTests(unittest.TestCase):
    def test_launch_uses_kind_and_separator_prompt_argv_per_agent(self):
        for agent in ("cursor", "codex", "claude", "devin"):
            with patch.object(router, "herdr", side_effect=[
                {"pane": {"pane_id": "w1:p2"}}, {}, {}
            ]) as host:
                router.launch(agent, "task body", {"pane_id": "w1:p1"}, "/tmp")
            start = host.call_args_list[1].args
            self.assertEqual(start[:2], ("agent", "start"))
            self.assertTrue(start[2].startswith("router-"))
            self.assertEqual(start[3:6], ("--kind", agent, "--pane"))
            self.assertEqual(start[-3:], ("--", "--", "task body"))


class OrderInputTests(unittest.TestCase):
    def test_parse_order_input_strict(self):
        self.assertEqual(router._parse_order_input("claude cursor codex"), ["claude", "cursor", "codex"])
        self.assertEqual(router._parse_order_input("claude,cursor"), ["claude", "cursor"])
        self.assertEqual(router._parse_order_input(" devin "), ["devin"])  # partial lists allowed
        for bad in ("", "gemini", "claude claude", "claude gemini", ",", "CURSOR"):
            with self.assertRaises(router.RouterError):
                router._parse_order_input(bad)

    def test_settings_edit_arbitrary_orders_and_save(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "config.json"
        answers = iter([
            "7", "claude cursor",      # default order: claude first
            "8", "review", "devin codex", "",  # per-task partial order, then back
            "8", "implement", "-", "",  # remove implement override (inherits default)
            "10",                       # toggle claude enabled off
            "s",
        ])
        with patch("builtins.input", lambda *a, **k: next(answers)), \
                patch("sys.stdout", new_callable=io.StringIO):
            router.settings_menu(type("A", (), {"config": str(path)})())
        saved = json.loads(path.read_text())
        self.assertEqual(saved["routing"]["default"], ["claude", "cursor"])
        self.assertEqual(saved["routing"]["policies"]["review"], ["devin", "codex"])
        self.assertNotIn("implement", saved["routing"]["policies"])
        self.assertFalse(saved["agents"]["claude"]["enabled"])
        self.assertTrue(saved["agents"]["devin"]["enabled"])  # untouched

    def test_settings_rejects_invalid_orders_without_changing_state(self):
        config = router.load_config(ROOT / "config.json")
        original = json.loads(json.dumps(config["routing"]))
        answers = iter(["bogus gemini", "claude claude"])
        with patch("builtins.input", lambda *a, **k: next(answers)):
            for _ in range(2):
                with self.assertRaises(router.RouterError):
                    router._apply_setting(config, "7")
        self.assertEqual(config["routing"], original)

    def test_default_order_eof_cancels_without_changing_config(self):
        # A4-R1: Ctrl+D during the order prompt is a cancel, not a traceback.
        config = router.load_config(ROOT / "config.json")
        original = json.loads(json.dumps(config["routing"]))

        def eof(*a, **k):
            raise EOFError
        with patch("builtins.input", eof):
            router._apply_setting(config, "7")  # must not raise
        self.assertEqual(config["routing"], original)


class FourAgentQuotaTests(unittest.TestCase):
    def test_claude_is_mapped_and_devin_is_explicitly_unsupported(self):
        providers = {"claude": usage_record(("5h", 90, None))}
        reports = quota._reports_for_agents(providers, 100, quota.agent_sources(quota_config()), {})
        self.assertEqual(reports["claude"]["status"], quota.STATUS_AVAILABLE)
        self.assertEqual(reports["devin"]["status"], quota.STATUS_UNKNOWN)
        self.assertIn("no usage provider", reports["devin"]["reason"])
        self.assertEqual(reports["devin"]["source"], "unsupported")
        # cursor/codex unknown but not crashed; devin unknown even when all fail.
        reports = quota._reports_for_agents({}, None, quota.agent_sources(quota_config()), {})
        self.assertEqual(reports["devin"]["status"], quota.STATUS_UNKNOWN)
        self.assertEqual(reports["claude"]["status"], quota.STATUS_UNKNOWN)

    def test_unsupported_devin_unknown_gated_by_policy(self):
        reports = quota._reports_for_agents({}, None, quota.agent_sources(quota_config()), {})
        self.assertEqual(quota.gate(reports["devin"], "allow"), "allow")
        self.assertIn("quota unknown", quota.gate(reports["devin"], "deny"))


class MonitorFourAgentTests(unittest.TestCase):
    def test_claude_uses_structured_state_only(self):
        self.assertIn("claude", monitor.SUPPORTED_AGENTS)
        self.assertEqual(monitor.categorize("claude", "blocked"), monitor.WAITING)
        self.assertIsNone(monitor.categorize("claude", "idle"))
        self.assertEqual(monitor.categorize("claude", "unknown"), monitor.UNDETECTABLE)

    def test_claude_idle_never_triggers_a_screen_read(self):
        state, reads = monitor.WatchState(), []

        def read(pane_id):
            reads.append(pane_id)
            return True
        agents = {"w1:p1": {"agent": "claude", "status": "idle", "seq": 1}}
        with patch.object(monitor, "list_agents", return_value=agents):
            panes, error = monitor.observe("w1", state, 100, read=read)
        self.assertIsNone(error)
        self.assertEqual(reads, [])  # only devin gets detection reads
        self.assertIsNone(panes["w1:p1"]["category"])


if __name__ == "__main__":
    unittest.main()
