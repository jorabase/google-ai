"""No-device tests for Play Store account and Google One launch diagnostics."""
import importlib.util
import json
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import call, patch

script = Path(__file__).resolve().parents[1] / "ultra0.py"
spec = importlib.util.spec_from_file_location("ai_diagnostics", script)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class DeviceDiagnosticsTests(unittest.TestCase):
    def test_google_one_restart_failure_stops_before_relaunch(self):
        def shell(*args, **kwargs):
            if "pm path" in args[1]:
                return "package:/data/app/base.apk"
            if "force-stop" in args[1]:
                self.assertTrue(kwargs.get("check"))
                raise RuntimeError("Could not stop Google One")
            self.fail("Application must not relaunch after a failed stop")

        with patch.object(mod, "sh", side_effect=shell):
            with self.assertRaisesRegex(RuntimeError, "Could not stop"):
                mod.launch_app()

    def test_active_play_account_button_identifies_profile_with_multiple_accounts(self):
        with patch.object(mod, "ui_xml", return_value='<node package="com.android.vending"/>'), \
             patch.object(mod, "nodes", return_value=[
                 {"desc": "Google Account: Test selected@example.com", "text": ""},
                 {"desc": "", "text": "other@example.com"}]), \
             patch.object(mod, "tap") as tap:
            self.assertEqual(mod.current_play_account(), "selected@example.com")
        tap.assert_not_called()

    def test_new_and_localized_active_profile_labels(self):
        for label in ("Signed in as ", "Google Account: ", "T\u00e0i kho\u1ea3n Google: ",
                      "Google \u5e10\u53f7\uff1a", "Google \u8d26\u53f7: "):
            with self.subTest(label=label), \
                 patch.object(mod, "ui_xml", return_value='<node package="com.android.vending"/>'), \
                 patch.object(mod, "nodes", return_value=[
                     {"desc": label + "selected@example.com", "text": ""},
                     {"desc": "", "text": "other@example.com"}]):
                self.assertEqual(mod.current_play_account(), "selected@example.com")

    def test_conflicting_active_profile_labels_fail_closed(self):
        with patch.object(mod, "ui_xml", return_value='<node package="com.android.vending"/>'), \
             patch.object(mod, "nodes", return_value=[
                 {"desc": "Signed in as one@example.com", "text": ""},
                 {"desc": "Google Account: two@example.com", "text": ""}]), \
             patch.object(mod, "tap") as tap:
            self.assertEqual(mod.current_play_account(), "")
        tap.assert_not_called()

    def test_russian_account_settings_label_is_recognized(self):
        with patch.object(mod, "ui_xml", return_value='<node package="com.android.vending"/>'), \
             patch.object(mod, "nodes", side_effect=[
                 [{"desc": "\u0410\u043a\u043a\u0430\u0443\u043d\u0442 \u0438 \u043d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438", "text": "", "x": 1, "y": 2}],
                 [{"desc": "selected@example.com", "text": ""}]]), \
             patch.object(mod, "tap") as tap, patch.object(mod, "sh"), patch.object(mod.time, "sleep"):
            self.assertEqual(mod.current_play_account(), "selected@example.com")
        tap.assert_called_once_with(1, 2)

    def test_offer_check_reports_play_store_startup_failure_without_querying(self):
        with ExitStack() as mocks:
            for name in ("find_adb", "pick_device", "ensure_root", "ensure_network",
                         "ensure_frida_server", "ensure_module_apk"):
                mocks.enter_context(patch.object(mod, name))
            vending = mocks.enter_context(patch.object(mod, "ensure_vending", return_value=False))
            query = mocks.enter_context(patch.object(mod, "process"))
            mocks.enter_context(patch.object(Path, "mkdir"))
            report = mocks.enter_context(patch.object(Path, "write_text"))
            mocks.enter_context(patch.object(sys, "argv", ["ultra0.py", "--list"]))
            self.assertEqual(mod.main(), 0)
        vending.assert_called_once_with(retry_startup=True)
        query.assert_not_called()
        self.assertEqual(json.loads(report.call_args.args[0])["status"], "play_store_not_started")

    def test_play_store_startup_retry_is_limited_to_offer_checks(self):
        for retry, expected_launches in ((False, 1), (True, 2)):
            with self.subTest(retry=retry), \
                 patch.object(mod.sys, "platform", "win32"), \
                 patch.object(mod, "sh", return_value="") as adb, \
                 patch.object(mod.time, "sleep"):
                mod.ensure_vending(retry_startup=retry)
            commands = [call.args[1] for call in adb.call_args_list]
            launch = f"monkey -p {mod.VENDING} -c android.intent.category.LAUNCHER 1"
            self.assertEqual(commands.count(launch), expected_launches)
            # The force-stop is wrapped in the Android `timeout` utility
            # (absolute paths) so a hung `am` cannot hang the terminal.
            self.assertEqual(commands.count(
                f"/system/bin/timeout {mod.ANDROID_CMD_TIMEOUT_S} "
                f"/system/bin/am force-stop {mod.VENDING}"), int(retry))

    def test_play_store_already_running_is_not_restarted(self):
        with patch.object(mod, "sh", return_value="1234") as adb:
            mod.ensure_vending(retry_startup=True)
        adb.assert_called_once_with("shell", f"pidof {mod.VENDING}")

    def test_catalog_restarts_play_store_even_when_running(self):
        with (
            patch.object(mod.sys, "platform", "win32"),
            patch.object(mod, "sh", side_effect=["1234", "", "", "5678"]) as adb,
            patch.object(mod.time, "sleep"),
        ):
            self.assertTrue(mod.ensure_vending(retry_startup=True, restart=True))
        self.assertEqual(adb.call_args_list, [
            call("shell", f"pidof {mod.VENDING}"),
            call("shell", f"/system/bin/timeout {mod.ANDROID_CMD_TIMEOUT_S} "
                          f"/system/bin/am force-stop {mod.VENDING}",
                 timeout=15, check=True),
            call("shell", f"monkey -p {mod.VENDING} -c android.intent.category.LAUNCHER 1", timeout=30),
            call("shell", f"pidof {mod.VENDING}"),
        ])

    def test_plan_a_catalog_requests_a_fresh_play_store(self):
        with (
            patch.object(mod, "ensure_vending", return_value=False) as play,
            patch.object(mod, "launch_app") as google_one,
        ):
            self.assertEqual(mod.list_plan_a_catalog()["status"], "play_store_not_started")
        play.assert_called_once_with(retry_startup=True, restart=True)
        google_one.assert_not_called()

    def test_checkout_account_read_restarts_play_store_before_ui_capture(self):
        launcher = f"{mod.VENDING}/.LauncherAlias"
        with (
            patch.object(mod.sys, "platform", "win32"),
            patch.object(mod, "sh", side_effect=["", launcher, ""]) as adb,
            patch.object(mod.time, "sleep"),
            patch.object(mod, "nodes", return_value=[{"desc": "Google Account: selected@example.test"}]),
        ):
            def capture():
                self.assertEqual(adb.call_args_list[0], call(
                    "shell", f"/system/bin/timeout {mod.ANDROID_CMD_TIMEOUT_S} "
                             f"/system/bin/am force-stop {mod.VENDING}",
                    timeout=15, check=True))
                self.assertEqual(adb.call_args_list[-1], call("shell", f"am start -n {launcher}", timeout=25))
                return f'<node package="{mod.VENDING}"/>'

            with patch.object(mod, "ui_xml", side_effect=capture) as ui:
                self.assertEqual(mod.current_play_account(restart=True), "selected@example.test")
                ui.assert_called_once_with()

    def test_unknown_account_fails_closed_without_launching(self):
        with patch.object(mod, "current_play_account", return_value=""), \
             patch.object(mod, "launch_app") as launch:
            result = mod.process("example@example.com", add=False, no_switch=True, list_only=True)
            self.assertEqual(result["status"], "account_unverified")
            launch.assert_not_called()

    def test_account_mismatch_is_separate_from_unknown(self):
        with patch.object(mod, "current_play_account", return_value="another@example.com"), \
             patch.object(mod, "launch_app") as launch:
            result = mod.process("example@example.com", add=False, no_switch=True, list_only=True)
            self.assertEqual(result["status"], "wrong_account")
            launch.assert_not_called()

    def test_play_store_comes_to_foreground_before_account_read(self):
        xml = ['<node package="com.google.android.apps.subscriptions.red" />',
               '<node package="com.android.vending" />',
               '<node package="com.android.vending" />']
        profile = [{"desc": "Account and settings", "text": "", "x": 12, "y": 34}]
        email = [{"desc": "example@example.com", "text": "", "x": 12, "y": 34}]
        launcher = "com.android.vending/.LauncherAlias"
        with patch.object(mod, "ui_xml", side_effect=xml), \
             patch.object(mod, "nodes", side_effect=[profile, email]), \
             patch.object(mod, "tap"), patch.object(mod.time, "sleep"), \
             patch.object(mod, "sh", side_effect=[f"preferredOrder=0\n{launcher}", "", ""]) as adb:
            result = mod.current_play_account()
            self.assertEqual(result, "example@example.com")
            adb.assert_any_call("shell", f"am start -n {launcher}", timeout=25)

    def test_google_one_package_launcher_fallback_checks_real_pid(self):
        for pid, expected in (("152", 152), ("", 0)):
            with self.subTest(pid=pid):
                pids = iter(["", pid, pid, pid, pid])
                def shell(_, command, **kwargs):
                    if command.startswith("pm path"):
                        return "package:/data/app/base.apk"
                    if command.startswith("monkey"):
                        return "No activities found"
                    return next(pids) if command.startswith("pidof") else ""

                with patch.object(mod, "sh", side_effect=shell) as adb, patch.object(mod.time, "sleep"):
                    self.assertEqual(mod.launch_app(), expected)
                adb.assert_any_call("shell", f"am start -a android.intent.action.MAIN "
                                    f"-c android.intent.category.LAUNCHER -p {mod.PKG}", timeout=25)

    def test_launcher_stderr_and_timeout_use_package_intent_only_if_needed(self):
        from subprocess import CompletedProcess, TimeoutExpired
        for failure in ("stderr", "timeout"):
            for running in (True, False):
                with self.subTest(failure=failure, running=running):
                    pids = iter([b"123" if running else b"", b"234"])
                    def run(cmd, **kwargs):
                        command = cmd[-1]
                        stdout = stderr = b""
                        if command.startswith("pm path"):
                            stdout = b"package:/base.apk"
                        elif command.startswith("monkey"):
                            if failure == "timeout":
                                raise TimeoutExpired(cmd, 30)
                            stderr = b"No activities found"
                        elif command.startswith("pidof"):
                            stdout = next(pids)
                        return CompletedProcess(cmd, 0, stdout, stderr)

                    with patch.object(mod.subprocess, "run", side_effect=run) as adb, patch.object(mod.time, "sleep"):
                        self.assertEqual(mod.launch_app(), 123 if running else 234)
                    intents = [c for c in adb.call_args_list if c.args[0][-1].startswith("am start")]
                    self.assertEqual(len(intents), 0 if running else 1)

    def test_unrooted_selected_device_stops_before_runtime_setup(self):
        with patch.object(mod, "sh", return_value="uid=2000(shell)"), patch.object(mod.time, "sleep"):
            with self.assertRaisesRegex(SystemExit, "Root is unavailable"):
                mod.ensure_root()

    def test_missing_google_one_is_not_launched(self):
        with patch.object(mod, "sh", return_value="") as adb:
            self.assertEqual(mod.launch_app(), 0)
            self.assertEqual(adb.call_count, 1)

    def test_slow_google_one_launch_is_retried(self):
        seen = {"pid": 0}
        def shell(*args, **kwargs):
            cmd = " ".join(args)
            if "pm path" in cmd: return "package:/data/app/base.apk"
            if "pidof" in cmd:
                seen["pid"] += 1
                return "" if seen["pid"] == 1 else "1234"
            return ""
        with patch.object(mod, "sh", side_effect=shell), patch.object(mod.time, "sleep") as pause:
            self.assertEqual(mod.launch_app(), 1234)
            self.assertEqual(pause.call_count, 2)


if __name__ == "__main__":
    unittest.main()
