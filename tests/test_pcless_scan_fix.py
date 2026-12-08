"""Offline regressions for the PC-less `--scan` force-stop fix.

A failed `am force-stop` of the Play Store must not abort a
`pro_trial_stack --scan`, and the stacking handler must print the real
exception instead of "unexpected engine error".

Nothing here connects to a device, Frida or Google Play.
"""
import importlib.util
import io
import os
import re
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pro_trial_stack as stack
import ultra0
from eplus_transport import AdbTransport, LocalTransport, android_cmd

ROOT = Path(__file__).resolve().parents[1]
PATH_EXPORT = 'export PATH="$PATH:/system/bin:/system/xbin:/vendor/bin"; '


def _completed(argv, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

SERIAL = "emulator-5554"
ACCOUNT = "tester@example.com"

_PLAY_XML = (
    '<hierarchy rotation="0" package="com.android.vending">'
    '<node text="" content-desc="Google Account: tester@example.com" '
    'bounds="[0,0][100,100]" class="android.widget.TextView" />'
    "</hierarchy>"
)


def _load_ultra0():
    """Load ultra0.py standalone, as tests/test_device_diagnostics.py does."""
    script = Path(__file__).resolve().parents[1] / "ultra0.py"
    spec = importlib.util.spec_from_file_location("pcless_scan_fix_ultra0", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ForceStopTests(unittest.TestCase):
    def test_force_stop_failure_is_a_warning_not_a_fatal_error(self):
        mod = _load_ultra0()

        def shell(*args, **kwargs):
            cmd = args[1] if len(args) > 1 else ""
            if "am force-stop" in cmd:
                raise RuntimeError("")
            return ""

        with patch.object(mod, "sh", side_effect=shell), \
                patch.object(mod, "ui_xml", return_value=_PLAY_XML), \
                patch.object(time, "sleep"):
            self.assertEqual(mod.current_play_account(restart=True), ACCOUNT)

    def test_force_stop_helper_warns_and_continues(self):
        mod = _load_ultra0()
        calls = []

        def shell(*args, **kwargs):
            calls.append((args, kwargs))
            raise RuntimeError("")

        with patch.object(mod, "sh", side_effect=shell), \
                redirect_stdout(io.StringIO()) as output:
            mod._force_stop("com.android.vending")
        self.assertTrue(calls[0][1].get("check"))
        self.assertIn("Could not force-stop com.android.vending", output.getvalue())
        self.assertIn("continuing", output.getvalue())


class HandlerVisibilityTests(unittest.TestCase):
    def _run_with_booming_bridge(self):
        class BoomBridge:
            def __enter__(self):
                raise RuntimeError("am force-stop com.android.vending failed")

            def __exit__(self, *args):
                return False

        def factory(serial, account):
            return BoomBridge()

        with redirect_stdout(io.StringIO()) as output:
            code = stack.run(SERIAL, ACCOUNT, bridge_factory=factory)
        return code, output.getvalue()

    def test_handler_prints_real_exception_not_unexpected_engine_error(self):
        code, out = self._run_with_booming_bridge()
        self.assertEqual(code, 1)
        self.assertIn(
            "RuntimeError: am force-stop com.android.vending failed", out)
        self.assertNotIn("unexpected engine error", out)

    def test_handler_prints_traceback_with_eplus_debug(self):
        # traceback.print_exc() writes to stderr, so capture both streams.
        with patch.dict(os.environ, {"EPLUS_DEBUG": "1"}):
            class BoomBridge:
                def __enter__(self):
                    raise RuntimeError("am force-stop com.android.vending failed")

                def __exit__(self, *args):
                    return False

            def factory(serial, account):
                return BoomBridge()

            captured = io.StringIO()
            with redirect_stdout(captured), redirect_stderr(captured):
                code = stack.run(SERIAL, ACCOUNT, bridge_factory=factory)
        out = captured.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("Traceback", out)
        self.assertIn("RuntimeError: am force-stop com.android.vending failed", out)


class AndroidCmdRewriteTests(unittest.TestCase):
    """Bare Android binaries are rewritten to absolute /system/bin paths.

    Inside proot the guest bash has no /system/bin on PATH, so a bare
    `am`/`uiautomator` fails with exit 127 even though /system is bound
    into the guest by proot-distro's defaults.
    """

    def test_bare_android_binaries_rewritten(self):
        cases = {
            "am force-stop com.android.vending":
                "/system/bin/am force-stop com.android.vending",
            "uiautomator dump /sdcard/eplus-ui-x.xml":
                "/system/bin/uiautomator dump /sdcard/eplus-ui-x.xml",
            "dumpsys account | grep 'type=com.google'":
                "/system/bin/dumpsys account | grep 'type=com.google'",
            "pm list packages | grep -q com.foo && echo yes":
                "/system/bin/pm list packages | grep -q com.foo && echo yes",
            "settings get global http_proxy":
                "/system/bin/settings get global http_proxy",
            "settings put global http_proxy :0":
                "/system/bin/settings put global http_proxy :0",
            "input tap 100 200": "/system/bin/input tap 100 200",
            "input keyevent 4": "/system/bin/input keyevent 4",
            "monkey -p com.foo -c android.intent.category.LAUNCHER 1":
                "/system/bin/monkey -p com.foo -c android.intent.category.LAUNCHER 1",
            "getprop ro.product.cpu.abi":
                "/system/bin/getprop ro.product.cpu.abi",
            "cmd package resolve-activity --brief -a android.intent.action.MAIN -p com.android.vending":
                "/system/bin/cmd package resolve-activity --brief -a android.intent.action.MAIN -p com.android.vending",
            "am force-stop com.a; input tap 1 2":
                "/system/bin/am force-stop com.a; /system/bin/input tap 1 2",
        }
        for cmd, want in cases.items():
            got, used = android_cmd(cmd)
            self.assertEqual(got, want, cmd)
            self.assertTrue(used, cmd)

    def test_non_android_commands_untouched(self):
        for cmd in (
            "id",
            "cp a b",
            "test ! -L /x && test -f /x && chmod 644 /x && echo ok",
            "su -c 'test -f /x'",
            "/system/bin/am start -n x/y",
            "pidof com.google.android.apps.subscriptions.red",
            "cat /sdcard/eplus-ui-x.xml",
            "rm -f /sdcard/eplus-ui-x.xml",
        ):
            got, used = android_cmd(cmd)
            self.assertEqual(got, cmd, cmd)
            self.assertFalse(used, cmd)


class LocalTransportShellRewriteTests(unittest.TestCase):
    def _run_shell(self, cmd, env=None):
        transport = LocalTransport()
        with patch.dict(os.environ, env or {}, clear=False):
            with patch("eplus_transport.subprocess.run",
                       return_value=_completed(["su", "-c", cmd])) as run:
                transport.shell(cmd)
        return run.call_args.args[0]

    def test_am_rewritten_to_system_bin_under_su(self):
        argv = self._run_shell("am force-stop com.android.vending")
        self.assertEqual(argv, ["su", "-c",
                                PATH_EXPORT + "/system/bin/am force-stop com.android.vending"])

    def test_uiautomator_rewritten(self):
        argv = self._run_shell("uiautomator dump /sdcard/eplus-ui-x.xml")
        self.assertEqual(argv, ["su", "-c",
                                PATH_EXPORT + "/system/bin/uiautomator dump /sdcard/eplus-ui-x.xml"])

    def test_piped_dumpsys_rewritten(self):
        argv = self._run_shell("dumpsys account | grep 'type=com.google'")
        self.assertEqual(argv, ["su", "-c",
                                PATH_EXPORT + "/system/bin/dumpsys account | grep 'type=com.google'"])

    def test_plain_commands_carry_path_export_too(self):
        # The PATH export is unconditional now: the 2869222 UI-timeout
        # fix switched the dump/force-stop to absolute /system/bin
        # paths, which never set used_android, so no export was emitted
        # and the scripts' bare sub-invocations (cmd, app_process)
        # failed with exit 127. Plain commands still resolve exactly as
        # before — the system dirs are appended, so guest tools keep
        # precedence — but their argv now carries the export as well.
        self.assertEqual(self._run_shell("id"),
                         ["su", "-c", PATH_EXPORT + "id"])
        self.assertEqual(self._run_shell("cp a b"),
                         ["su", "-c", PATH_EXPORT + "cp a b"])

    def test_absolute_android_commands_carry_path_export(self):
        # The exact commands from the phone failure: without the
        # export, /system/bin/am fails on `cmd` and /system/bin/uiautomator
        # fails on `app_process`, both with exit 127.
        argv = self._run_shell(
            "/system/bin/timeout 10 /system/bin/uiautomator "
            "dump /sdcard/eplus-ui-x.xml")
        self.assertEqual(argv, ["su", "-c",
                                PATH_EXPORT + "/system/bin/timeout 10 "
                                "/system/bin/uiautomator dump /sdcard/eplus-ui-x.xml"])
        argv = self._run_shell(
            "/system/bin/timeout 10 /system/bin/am "
            "force-stop com.android.vending")
        self.assertEqual(argv, ["su", "-c",
                                PATH_EXPORT + "/system/bin/timeout 10 "
                                "/system/bin/am force-stop com.android.vending"])

    def test_shell_override_wraps_rewritten_command(self):
        argv = self._run_shell(
            "am force-stop com.android.vending",
            env={"EPLUS_LOCAL_SHELL": "/bin/bash"})
        self.assertEqual(argv, ["su", "-c",
                                "/bin/bash -c " + "'%s%s'"
                                % (PATH_EXPORT, "/system/bin/am force-stop com.android.vending")])

    def test_pc_adb_transport_keeps_bare_names(self):
        transport = AdbTransport()
        with patch("eplus_transport.subprocess.run",
                   return_value=_completed(["adb"])) as run:
            transport.shell("am force-stop com.android.vending")
        self.assertEqual(run.call_args.args[0],
                         ["adb", "shell", "am force-stop com.android.vending"])


class UICaptureDiagnosticsTests(unittest.TestCase):
    def _fake_transport(self, dump_result):
        class FakeTransport:
            def run(self, argv, timeout=60):
                if argv[1:4] == ["/system/bin/timeout",
                                str(ultra0.ANDROID_CMD_TIMEOUT_S),
                                "/system/bin/uiautomator"]:
                    return subprocess.CompletedProcess(
                        argv, dump_result[0], dump_result[1], dump_result[2])
                return subprocess.CompletedProcess(argv, 0, "", "")
        return FakeTransport()

    def test_dump_failure_reports_exit_code_and_stderr(self):
        fake = self._fake_transport(
            (127, "", "bash: line 1: uiautomator: command not found"))
        with patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1"}):
            with patch.object(ultra0, "get_transport", return_value=fake):
                buf = io.StringIO()
                with redirect_stderr(buf):
                    result = ultra0._capture_ui_once()
        self.assertEqual(result, "")
        err = buf.getvalue()
        self.assertIn("127", err)
        self.assertIn("command not found", err)
        self.assertNotIn("diagnostic omitted", err)

    def test_dump_failure_debug_line_with_eplus_debug(self):
        fake = self._fake_transport(
            (127, "", "bash: line 1: uiautomator: command not found"))
        with patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1", "EPLUS_DEBUG": "1"}):
            with patch.object(ultra0, "get_transport", return_value=fake):
                buf = io.StringIO()
                with redirect_stderr(buf):
                    ultra0._capture_ui_once()
        self.assertIn("UI capture debug", buf.getvalue())

    def test_dump_stderr_is_redacted_before_printing(self):
        # Dump stderr can carry the raw UI hierarchy (account emails);
        # diagnostics must never leak it into logs.
        fake = self._fake_transport(
            (1, "", "<hierarchy>private@example.com</hierarchy>"))
        with patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1"}):
            with patch.object(ultra0, "get_transport", return_value=fake):
                buf = io.StringIO()
                with redirect_stderr(buf):
                    self.assertEqual(ultra0._capture_ui_once(), "")
        err = buf.getvalue()
        self.assertIn("dump exit 1", err)
        self.assertIn("[UI hierarchy omitted]", err)
        self.assertNotIn("private@example.com", err)
        self.assertNotIn("<hierarchy>", err)

    def test_dump_stderr_email_is_masked(self):
        fake = self._fake_transport(
            (1, "", "uiautomator: cannot reach private@example.com"))
        with patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1"}):
            with patch.object(ultra0, "get_transport", return_value=fake):
                buf = io.StringIO()
                with redirect_stderr(buf):
                    ultra0._capture_ui_once()
        err = buf.getvalue()
        self.assertIn("[account hidden]", err)
        self.assertNotIn("private@example.com", err)

    def test_dump_timeout_reports_clear_error_and_returns_empty(self):
        # Exit 124 = the Android `timeout` utility killed a hung dump.
        # The capture must say so plainly and return "" (ui_xml retries
        # once, then fails closed) instead of hanging the terminal.
        fake = self._fake_transport((124, "", ""))
        with patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1"}):
            with patch.object(ultra0, "get_transport", return_value=fake):
                buf = io.StringIO()
                with redirect_stderr(buf):
                    self.assertEqual(ultra0._capture_ui_once(), "")
        err = buf.getvalue()
        self.assertIn("timed out after 10s", err)
        self.assertIn("uiautomator dump hung", err)
        self.assertNotIn("diagnostic omitted", err)

    def test_dump_command_uses_absolute_timeout_paths(self):
        # The wrap must use absolute /system/bin paths: the proot guest's
        # PATH has no /system/bin, and android_cmd() only rewrites the
        # first word of a segment, so a bare `timeout 10 uiautomator ...`
        # would fail with 127 instead of running.
        seen = []

        class FakeTransport:
            def run(self, argv, timeout=60):
                seen.append(list(argv))
                return subprocess.CompletedProcess(argv, 0, "", "")

        with patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1"}):
            with patch.object(ultra0, "get_transport", return_value=FakeTransport()):
                buf = io.StringIO()
                with redirect_stderr(buf):
                    ultra0._capture_ui_once()
        dump = seen[0]
        self.assertEqual(dump[0], "shell")
        self.assertEqual(dump[1:4], ["/system/bin/timeout", "10",
                                     "/system/bin/uiautomator"])
        self.assertEqual(dump[4], "dump")
        self.assertRegex(dump[5], r"^/sdcard/eplus-ui-[0-9a-f]{32}\.xml$")

    def test_successful_dump_still_parses(self):
        xml = ('<?xml version="1.0" encoding="UTF-8"?>'
               '<hierarchy rotation="0"><node text="x" bounds="[0,0][10,10]"/></hierarchy>')
        class FakeTransport:
            def run(self, argv, timeout=60):
                if argv[1:4] == ["/system/bin/timeout",
                                str(ultra0.ANDROID_CMD_TIMEOUT_S),
                                "/system/bin/uiautomator"]:
                    return subprocess.CompletedProcess(argv, 0, "", "")
                if argv[1:2] == ["cat"]:
                    return subprocess.CompletedProcess(argv, 0, xml, "")
                return subprocess.CompletedProcess(argv, 0, "", "")
        with patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1"}):
            with patch.object(ultra0, "get_transport", return_value=FakeTransport()):
                buf = io.StringIO()
                with redirect_stderr(buf):
                    self.assertEqual(ultra0._capture_ui_once(), xml)


class ForceStopTimeoutTests(unittest.TestCase):
    def test_force_stop_uses_shell_timeout(self):
        # _force_stop must wrap `am` in the Android `timeout` utility
        # (absolute paths) so a hung force-stop cannot hang the terminal
        # the way a hung uiautomator dump did.
        seen = []

        class FakeTransport:
            def shell(self, cmd, timeout=60):
                seen.append(cmd)
                return subprocess.CompletedProcess(["su", "-c", cmd], 0, "", "")

        with patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1"}):
            with patch.object(ultra0, "get_transport", return_value=FakeTransport()):
                ultra0._force_stop("com.android.vending")
        self.assertEqual(seen, [
            "/system/bin/timeout 10 /system/bin/am force-stop com.android.vending"])

    def test_force_stop_timeout_warns_and_continues(self):
        # Exit 124 = the `timeout` utility killed a hung force-stop:
        # warn with the underlying error and continue, never abort.
        class FakeTransport:
            def shell(self, cmd, timeout=60):
                return subprocess.CompletedProcess(["su", "-c", cmd], 124, "", "")

        with patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1"}):
            with patch.object(ultra0, "get_transport", return_value=FakeTransport()):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    ultra0._force_stop("com.android.vending")
        self.assertIn("Could not force-stop com.android.vending", buf.getvalue())
        self.assertIn("continuing", buf.getvalue())


class LauncherScriptTests(unittest.TestCase):
    def test_run_termux_launches_proot_as_root_with_fallback(self):
        text = (ROOT / "run-termux.sh").read_text(encoding="utf-8")
        self.assertIn("scripts/enter-proot.sh", text)
        self.assertIn("su -c", text)
        self.assertIn("_host_root_available", text)
        self.assertIn("WARNING: 'su' is not available", text)
        self.assertIn("--script", text)

    def test_enter_proot_script(self):
        text = (ROOT / "scripts/enter-proot.sh").read_text(encoding="utf-8")
        # Absolute Termux path (bare `proot-distro` is not on Android
        # root's PATH under su); see tests/test_pcless_launcher_fix.py.
        self.assertIn("/data/data/com.termux/files/usr/bin/proot-distro",
                      text)
        self.assertIn('"$PROOT_DISTRO" login ubuntu', text)
        self.assertIn('export PATH="/data/data/com.termux/files/usr/bin:$PATH"',
                      text)
        self.assertIn("EPLUS_ON_DEVICE=1", text)
        self.assertIn("EPLUS_IN_PROOT=1", text)
        self.assertIn("EPLUS_MODULES_STAGED=1", text)
        self.assertIn('exec python3 "$_script" "$@"', text)

    def test_launcher_scripts_syntax(self):
        for name in ("run-termux.sh", "scripts/enter-proot.sh",
                     "scripts/stage-module-host.sh"):
            result = subprocess.run(["sh", "-n", str(ROOT / name)],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, name)

    def test_sq_quoting_helper(self):
        # Extract the real _sq() from run-termux.sh and exercise it: the
        # su -c command string must survive spaces and single quotes.
        text = (ROOT / "run-termux.sh").read_text(encoding="utf-8")
        match = re.search(r"(?ms)^_sq\(\) \{(.*?)^\}", text)
        self.assertIsNotNone(match, "_sq() not found in run-termux.sh")
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "sq.sh"
            helper.write_text(match.group(0) + "\n"
                "[ \"$(_sq \"abc\")\" = \"'abc'\" ] || exit 1\n"
                "[ \"$(_sq \"a b\")\" = \"'a b'\" ] || exit 2\n"
                "[ \"$(_sq \"it's\")\" = \"'it'\\''s'\" ] || exit 3\n"
                "_want=\"it's a --test\"\n"
                "eval \"set -- $(_sq \"it's a --test\")\"\n"
                "[ \"$1\" = \"$_want\" ] || exit 4\n"
                "echo OK\n", encoding="utf-8")
            result = subprocess.run(["sh", str(helper)],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("OK", result.stdout)

    def test_arg_parsing_consumes_launcher_flags(self):
        # Launcher-only flags (--on-device, --script) are consumed, and
        # eplus.py-only flags (--dry-run, --read-only) reach the script
        # ONLY when it is eplus.py: pro_trial_stack.py rejects them in
        # argparse ("unrecognized arguments") and would crash. Before
        # this fix --on-device leaked through and the scan died with
        # "pro_trial_stack.py: error: unrecognized arguments: --on-device".
        text = (ROOT / "run-termux.sh").read_text(encoding="utf-8")
        lines = text.splitlines(keepends=True)
        start = next(i for i, line in enumerate(lines)
                     if line.startswith('STAGE_ARGS=""'))
        end = next(i for i, line in enumerate(lines)
                   if line.startswith('eval "set -- '))
        parse = "".join(lines[start:end + 1])
        sq = re.search(r"(?ms)^_sq\(\) \{(.*?)^\}", text).group(0)
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "parse.sh"
            helper.write_text(sq + "\nSCRIPT=\"eplus.py\"\n" + parse +
                "[ \"$SCRIPT\" = \"pro_trial_stack.py\" ] || exit 1\n"
                "[ \"$STAGE_ARGS\" = \"--dry-run\" ] || exit 2\n"
                "[ \"$#\" = 5 ] || exit 3\n"
                "[ \"$1\" = \"--scan\" ] || exit 4\n"
                "[ \"$2\" = \"--serial\" ] || exit 5\n"
                "[ \"$3\" = \"local\" ] || exit 6\n"
                "[ \"$4\" = \"--account\" ] || exit 7\n"
                "[ \"$5\" = \"olidmounshi@gmail.com\" ] || exit 8\n"
                "echo OK\n", encoding="utf-8")
            result = subprocess.run(
                ["sh", str(helper), "--on-device", "--dry-run",
                 "--read-only",
                 "--script", "pro_trial_stack.py", "--scan", "--serial",
                 "local", "--account", "olidmounshi@gmail.com"],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("OK", result.stdout)

    def test_arg_parsing_forwards_eplus_flags_to_eplus(self):
        # Same launcher flags, but with the default script (eplus.py):
        # --dry-run and --read-only ARE forwarded (eplus.py accepts
        # them), while --on-device is still consumed.
        text = (ROOT / "run-termux.sh").read_text(encoding="utf-8")
        lines = text.splitlines(keepends=True)
        start = next(i for i, line in enumerate(lines)
                     if line.startswith('STAGE_ARGS=""'))
        end = next(i for i, line in enumerate(lines)
                   if line.startswith('eval "set -- '))
        parse = "".join(lines[start:end + 1])
        sq = re.search(r"(?ms)^_sq\(\) \{(.*?)^\}", text).group(0)
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "parse.sh"
            helper.write_text(sq + "\nSCRIPT=\"eplus.py\"\n" + parse +
                "[ \"$SCRIPT\" = \"eplus.py\" ] || exit 1\n"
                "[ \"$STAGE_ARGS\" = \"--dry-run\" ] || exit 2\n"
                "[ \"$#\" = 2 ] || exit 3\n"
                "[ \"$1\" = \"--dry-run\" ] || exit 4\n"
                "[ \"$2\" = \"--read-only\" ] || exit 5\n"
                "echo OK\n", encoding="utf-8")
            result = subprocess.run(
                ["sh", str(helper), "--on-device", "--dry-run",
                 "--read-only"],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
