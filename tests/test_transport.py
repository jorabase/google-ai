"""Unit tests for eplus_transport; adb and su are always mocked, never run."""
import os
import subprocess
import unittest
from unittest.mock import patch

import eplus_transport as transport
from eplus_transport import (
    AdbTransport,
    LocalTransport,
    LOCAL_SERIAL,
    get_transport,
    on_device_mode,
)


def _completed(argv, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


# The PATH export LocalTransport.shell() prepends to every `su -c`
# payload. The system dirs are appended, so guest tools keep
# precedence and only names missing from the guest PATH (cmd,
# app_process, ...) gain a resolution.
PATH_EXPORT = 'export PATH="$PATH:/system/bin:/system/xbin:/vendor/bin"; '


class OnDeviceModeTests(unittest.TestCase):
    def test_env_detection(self):
        with patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1"}):
            self.assertTrue(on_device_mode())
        with patch.dict(os.environ, {"EPLUS_ON_DEVICE": "0"}):
            self.assertFalse(on_device_mode())
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EPLUS_ON_DEVICE", None)
            self.assertFalse(on_device_mode())

    def test_local_serial_is_fixed(self):
        self.assertEqual(LOCAL_SERIAL, "local")

    def test_get_transport_selection(self):
        with patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1"}):
            self.assertIsInstance(get_transport(), LocalTransport)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EPLUS_ON_DEVICE", None)
            self.assertIsInstance(get_transport("/usr/bin/adb", "emulator-5554"),
                                  AdbTransport)


class AdbTransportTests(unittest.TestCase):
    def test_shell_argv_construction(self):
        with patch.object(transport.subprocess, "run",
                          return_value=_completed([], 0, "uid=0")) as run:
            result = AdbTransport("/usr/bin/adb", "emulator-5554").shell("id")
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv, ["/usr/bin/adb", "-s", "emulator-5554",
                                "shell", "id"])
        self.assertEqual(result.stdout, "uid=0")

    def test_shell_without_serial_omits_dash_s(self):
        with patch.object(transport.subprocess, "run",
                          return_value=_completed([])) as run:
            AdbTransport("adb").shell("id")
        self.assertEqual(run.call_args.args[0], ["adb", "shell", "id"])

    def test_run_passes_argv_verbatim(self):
        with patch.object(transport.subprocess, "run",
                          return_value=_completed([])) as run:
            AdbTransport("adb", "emulator-5554").run(
                ["-s", "emulator-5554", "shell", "pidof", "com.example"])
        self.assertEqual(run.call_args.args[0],
                         ["adb", "-s", "emulator-5554", "shell",
                          "pidof", "com.example"])

    def test_push_pull_devices_forward_root_connect(self):
        adb = AdbTransport("/usr/bin/adb", "emulator-5554")
        with patch.object(transport.subprocess, "run",
                          return_value=_completed([])) as run:
            adb.push("/tmp/a.apk", "/data/local/tmp/a.apk")
            self.assertEqual(run.call_args.args[0],
                             ["/usr/bin/adb", "-s", "emulator-5554", "push",
                              "/tmp/a.apk", "/data/local/tmp/a.apk"])
            adb.pull("/data/x", "/tmp/x")
            self.assertEqual(run.call_args.args[0],
                             ["/usr/bin/adb", "-s", "emulator-5554", "pull",
                              "/data/x", "/tmp/x"])
            adb.devices()
            self.assertEqual(run.call_args.args[0], ["/usr/bin/adb", "devices"])
            adb.forward(["tcp:27042", "tcp:27042"])
            self.assertEqual(run.call_args.args[0],
                             ["/usr/bin/adb", "-s", "emulator-5554", "forward",
                              "tcp:27042", "tcp:27042"])
            adb.root()
            self.assertEqual(run.call_args.args[0],
                             ["/usr/bin/adb", "-s", "emulator-5554", "root"])
            adb.connect(["127.0.0.1:5555"])
            self.assertEqual(run.call_args.args[0],
                             ["/usr/bin/adb", "connect", "127.0.0.1:5555"])

    def test_adb_defaults_to_env_or_plain_adb(self):
        with patch.dict(os.environ, {"ADB_PATH": "/opt/adb"}):
            self.assertEqual(AdbTransport().adb, "/opt/adb")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ADB_PATH", None)
            self.assertEqual(AdbTransport().adb, "adb")


class LocalTransportTests(unittest.TestCase):
    def test_devices_lists_the_local_pseudo_device(self):
        result = LocalTransport().devices()
        self.assertEqual(result.returncode, 0)
        self.assertIn("local\tdevice", result.stdout)
        self.assertTrue(result.stdout.startswith("List of devices attached"))

    def test_shell_runs_through_su(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EPLUS_LOCAL_SHELL", None)
            with patch.object(transport.subprocess, "run",
                              return_value=_completed([], 0, "uid=0(root)")) as run:
                result = LocalTransport().shell("id")
        self.assertEqual(run.call_args.args[0],
                         ["su", "-c", PATH_EXPORT + "id"])
        self.assertEqual(result.stdout, "uid=0(root)")

    def test_shell_uses_plain_su_form_without_shell_override(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EPLUS_LOCAL_SHELL", None)
            with patch.object(transport.subprocess, "run",
                              return_value=_completed([])) as run:
                LocalTransport().shell("id")
        self.assertEqual(run.call_args.args[0],
                         ["su", "-c", PATH_EXPORT + "id"])
        self.assertNotIn("/system/bin/sh", run.call_args.args[0][2])

    def test_shell_honours_local_shell_override(self):
        with patch.dict(os.environ, {"EPLUS_LOCAL_SHELL": "/bin/bash"}):
            with patch.object(transport.subprocess, "run",
                              return_value=_completed([])) as run:
                LocalTransport().shell("id")
        self.assertEqual(run.call_args.args[0],
                         ["su", "-c", "/bin/bash -c '" + PATH_EXPORT + "id'"])
        self.assertNotIn("/system/bin/sh", run.call_args.args[0][2])

    def test_shell_exports_system_path_for_absolute_android_commands(self):
        # Regression: the 2869222 UI-timeout fix switched the dump and
        # force-stop to absolute /system/bin paths, which never set the
        # old used_android flag — so no PATH export was emitted and the
        # scripts' own bare sub-invocations (cmd, app_process) failed
        # with exit 127. The export is now unconditional.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EPLUS_LOCAL_SHELL", None)
            with patch.object(transport.subprocess, "run",
                              return_value=_completed([])) as run:
                LocalTransport().shell(
                    "/system/bin/timeout 10 /system/bin/uiautomator "
                    "dump /sdcard/eplus-ui-x.xml")
        self.assertEqual(run.call_args.args[0],
                         ["su", "-c", PATH_EXPORT +
                          "/system/bin/timeout 10 /system/bin/uiautomator "
                          "dump /sdcard/eplus-ui-x.xml"])
        with patch.object(transport.subprocess, "run",
                          return_value=_completed([])) as run:
            LocalTransport().shell(
                "/system/bin/timeout 10 /system/bin/am "
                "force-stop com.android.vending")
        self.assertEqual(run.call_args.args[0],
                         ["su", "-c", PATH_EXPORT +
                          "/system/bin/timeout 10 /system/bin/am "
                          "force-stop com.android.vending"])

    def test_system_path_is_appended_not_prepended(self):
        # Guest tools keep precedence: `cp`/`id` still resolve to the
        # guest binaries, only names missing from the guest PATH gain a
        # resolution from /system/bin.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EPLUS_LOCAL_SHELL", None)
            with patch.object(transport.subprocess, "run",
                              return_value=_completed([])) as run:
                LocalTransport().shell("cp a b")
        payload = run.call_args.args[0][2]
        self.assertTrue(payload.startswith('export PATH="$PATH:'),
                        payload)

    def test_push_pull_map_to_cp(self):
        # Not under proot: the host-path guard only refuses inside proot.
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("PROOT_")}
        env.pop("EPLUS_IN_PROOT", None)
        with patch.dict(os.environ, env, clear=True):
            with patch.object(transport.subprocess, "run",
                              return_value=_completed([])) as run:
                LocalTransport().push("/tmp/a.apk", "/data/local/tmp/a.apk")
                command = run.call_args.args[0][2]
                self.assertIn("cp", command)
                self.assertIn("/tmp/a.apk", command)
                self.assertIn("/data/local/tmp/a.apk", command)
                self.assertNotIn("adb", command)
                LocalTransport().pull("/data/x", "/tmp/x")
                command = run.call_args.args[0][2]
                self.assertIn("cp", command)
                self.assertIn("/data/x", command)

    def test_forward_root_connect_are_no_ops(self):
        local = LocalTransport()
        with patch.object(transport.subprocess, "run") as run:
            self.assertEqual(local.forward(["tcp:27042", "tcp:27042"]).returncode, 0)
            self.assertEqual(local.root().returncode, 0)
            self.assertEqual(local.connect(["127.0.0.1:5555"]).returncode, 0)
        run.assert_not_called()

    def test_run_maps_shell_and_strips_serial(self):
        with patch.object(transport.subprocess, "run",
                          return_value=_completed([], 0, "ok")) as run:
            result = LocalTransport().run(["-s", "local", "shell", "pidof", "x"])
        self.assertEqual(result.stdout, "ok")
        self.assertIn("pidof x", run.call_args.args[0][2])

    def test_run_maps_devices_and_push_pull(self):
        local = LocalTransport()
        self.assertIn("local\tdevice", local.run(["devices"]).stdout)
        with patch.object(transport.subprocess, "run",
                          return_value=_completed([])) as run:
            local.run(["push", "/tmp/a", "/data/a"])
            self.assertIn("cp", run.call_args.args[0][2])

    def test_run_rejects_unsupported_subcommands(self):
        with self.assertRaisesRegex(ValueError, "connect"):
            LocalTransport().run(["connect", "127.0.0.1:5555"])
        with self.assertRaisesRegex(ValueError, "install"):
            LocalTransport().run(["install", "app.apk"])

    def test_results_are_completed_process_compatible(self):
        result = LocalTransport().devices()
        self.assertIsInstance(result, subprocess.CompletedProcess)
        self.assertTrue(hasattr(result, "returncode"))
        self.assertTrue(hasattr(result, "stdout"))
        self.assertTrue(hasattr(result, "stderr"))


if __name__ == "__main__":
    unittest.main()
