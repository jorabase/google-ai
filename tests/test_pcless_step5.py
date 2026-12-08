"""PC-less Step 5: stage the billing module from the Termux host (real su).

Pins the proot-isolation fix: inside proot the guest /data/local/tmp is
not the host's, so the module must be staged by
scripts/stage-module-host.sh (Termux, real su) and ultra0.py must trust
the host-staged marker instead of a guest-side `test -f`; LocalTransport
must refuse host-path copies under proot instead of silently copying
into the guest rootfs; shell() uses the plain `su -c '<cmd>'` form.
All subprocess/adb/su calls are mocked or faked — nothing here runs them.
"""
import base64
import hashlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import eplus_transport as transport
import ultra0
from eplus_transport import LocalTransport

ROOT = Path(__file__).resolve().parents[1]


def _completed(argv, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def _write_marker(directory, name, blob):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / (name + ".staged")).write_text(
        "name=%s\nsize=%d\nsha256=%s\n"
        % (name, len(blob), hashlib.sha256(blob).hexdigest()),
        encoding="utf-8")


def _clear_proot_env():
    """Env with no proot signal, for the not-under-proot cases."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PROOT_")}
    env.pop("EPLUS_IN_PROOT", None)
    return env


class HostStagedMarkerTests(unittest.TestCase):
    def test_ensure_module_apk_skips_push_when_host_staged_marker_present(self):
        blob = b"fake-module-521"
        with tempfile.TemporaryDirectory() as tmp:
            staged = Path(tmp) / "staged"
            _write_marker(staged, "module_521.apk", blob)
            calls = []

            def fake_sh(*args, **kwargs):
                calls.append(args)
                raise AssertionError("sh must not be called when host-staged")

            with mock.patch.dict(os.environ, {
                    "EPLUS_ON_DEVICE": "1",
                    "EPLUS_STAGED_DIR": str(staged)}), \
                    mock.patch.object(ultra0, "sh", side_effect=fake_sh), \
                    mock.patch.object(ultra0, "MODULE_B64",
                                      base64.b64encode(blob).decode()):
                ultra0.ensure_module_apk()
            self.assertEqual(calls, [])

    def test_ensure_module_apk_skips_push_when_env_flag_set(self):
        with mock.patch.dict(os.environ, {
                "EPLUS_ON_DEVICE": "1", "EPLUS_MODULES_STAGED": "1"}), \
                mock.patch.object(ultra0, "sh",
                                  side_effect=AssertionError("sh must not be called")):
            ultra0.ensure_module_apk()

    def test_marker_with_wrong_sha_does_not_skip_push(self):
        blob = b"fake-module-521"
        with tempfile.TemporaryDirectory() as tmp:
            staged = Path(tmp) / "staged"
            _write_marker(staged, "module_521.apk", b"different-bytes")
            calls = []

            def fake_sh(*args, **kwargs):
                calls.append(" ".join(str(a) for a in args))
                if calls[-1].startswith("shell if [ -L "):
                    return "missing"
                if calls[-1].startswith("push "):
                    raise RuntimeError("push refused under proot")
                return ""

            with mock.patch.dict(os.environ, {
                    "EPLUS_ON_DEVICE": "1",
                    "EPLUS_STAGED_DIR": str(staged)}), \
                    mock.patch.object(ultra0, "sh", side_effect=fake_sh), \
                    mock.patch.object(ultra0, "MODULE_B64",
                                      base64.b64encode(blob).decode()), \
                    mock.patch.object(ultra0.sys, "stdout", io.StringIO()):
                with self.assertRaisesRegex(RuntimeError,
                                            "^Billing module setup failed$"):
                    ultra0.ensure_module_apk()
            self.assertTrue(any(c.startswith("push ") for c in calls))

    def test_on_device_push_failure_gives_precise_host_staging_message(self):
        def fake_sh(*args, **kwargs):
            command = " ".join(str(a) for a in args)
            if command.startswith("shell if [ -L "):
                return "missing"
            if command.startswith("push "):
                raise RuntimeError(
                    "Refusing push to /data/local/tmp/module_521.apk from "
                    "inside proot; stage with scripts/stage-module-host.sh")
            return ""

        with mock.patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1"}), \
                mock.patch.object(ultra0, "sh", side_effect=fake_sh), \
                mock.patch.object(ultra0, "MODULE_B64",
                                  base64.b64encode(b"test").decode()), \
                mock.patch.object(ultra0.sys, "stdout", io.StringIO()) as out:
            with self.assertRaisesRegex(RuntimeError,
                                        "^Billing module setup failed$"):
                ultra0.ensure_module_apk()
        self.assertIn("EPLUS_ISSUE:billing_module_setup_failed", out.getvalue())
        self.assertIn("scripts/stage-module-host.sh", out.getvalue())
        self.assertIn("proot", out.getvalue())
        self.assertIn("/data/local/tmp", out.getvalue())

    def test_pc_failure_message_is_unchanged(self):
        def fake_sh(*args, **kwargs):
            command = " ".join(str(a) for a in args)
            if command.startswith("shell if [ -L "):
                return "missing"
            if command.startswith("push "):
                raise RuntimeError("push failed")
            return ""

        env = _clear_proot_env()
        env.pop("EPLUS_ON_DEVICE", None)
        env.pop("EPLUS_MODULES_STAGED", None)
        env.pop("EPLUS_STAGED_DIR", None)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(ultra0, "sh", side_effect=fake_sh), \
                mock.patch.object(ultra0, "MODULE_B64",
                                  base64.b64encode(b"test").decode()), \
                mock.patch.object(ultra0.sys, "stdout", io.StringIO()) as out:
            with self.assertRaisesRegex(RuntimeError,
                                        "^Billing module setup failed$"):
                ultra0.ensure_module_apk()
        self.assertIn("EPLUS_ISSUE:billing_module_setup_failed", out.getvalue())
        self.assertIn("Check authorized Android access", out.getvalue())
        self.assertNotIn("stage-module-host.sh", out.getvalue())


class ProotPushGuardTests(unittest.TestCase):
    def test_push_to_host_path_refuses_under_proot(self):
        with mock.patch.dict(os.environ, {"PROOT_TMP_DIR": "/tmp"}), \
                mock.patch.object(transport.subprocess, "run") as run:
            result = LocalTransport().push("/tmp/a.apk", "/data/local/tmp/a.apk")
        run.assert_not_called()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stage-module-host.sh", result.stderr)
        self.assertIn("proot", result.stderr)

    def test_pull_from_host_path_refuses_under_proot(self):
        with mock.patch.dict(os.environ, {"EPLUS_IN_PROOT": "1"}), \
                mock.patch.object(transport.subprocess, "run") as run:
            result = LocalTransport().pull("/data/local/tmp/x", "/tmp/x")
        run.assert_not_called()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stage-module-host.sh", result.stderr)

    def test_run_push_subcommand_refuses_under_proot(self):
        with mock.patch.dict(os.environ, {"PROOT_TMP_DIR": "/tmp"}), \
                mock.patch.object(transport.subprocess, "run") as run:
            result = LocalTransport().run(
                ["push", "/tmp/a", "/data/local/tmp/a"])
        run.assert_not_called()
        self.assertNotEqual(result.returncode, 0)

    def test_push_to_shared_termux_home_still_copies_under_proot(self):
        with mock.patch.dict(os.environ, {"PROOT_TMP_DIR": "/tmp"}), \
                mock.patch.object(transport.subprocess, "run",
                                  return_value=_completed([])) as run:
            LocalTransport().push(
                "/tmp/a.apk",
                "/data/data/com.termux/files/home/a.apk")
        self.assertIn("cp", run.call_args.args[0][2])

    def test_push_to_host_path_copies_when_not_under_proot(self):
        with mock.patch.dict(os.environ, _clear_proot_env(), clear=True), \
                mock.patch.object(transport.subprocess, "run",
                                  return_value=_completed([])) as run:
            LocalTransport().push("/tmp/a.apk", "/data/local/tmp/a.apk")
        self.assertIn("cp", run.call_args.args[0][2])

    def test_is_proot_signals(self):
        with mock.patch.dict(os.environ, {"EPLUS_IN_PROOT": "1"}):
            self.assertTrue(transport.is_proot())
        with mock.patch.dict(os.environ, {"PROOT_TMP_DIR": "/tmp"}):
            self.assertTrue(transport.is_proot())
        with mock.patch.dict(os.environ, _clear_proot_env(), clear=True):
            self.assertFalse(transport.is_proot())


class ShellQuotingTests(unittest.TestCase):
    # The PATH export LocalTransport.shell() prepends to every `su -c`
    # payload (unconditional since the path-export fix: absolute-path
    # Android commands never set used_android, so a conditional export
    # left `cmd`/`app_process` unresolvable with exit 127).
    PATH_EXPORT = 'export PATH="$PATH:/system/bin:/system/xbin:/vendor/bin"; '

    def test_shell_uses_plain_su_form(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EPLUS_LOCAL_SHELL", None)
            with mock.patch.object(transport.subprocess, "run",
                                   return_value=_completed([])) as run:
                LocalTransport().shell("id")
        self.assertEqual(run.call_args.args[0],
                         ["su", "-c", self.PATH_EXPORT + "id"])

    def test_shell_override_wraps_with_shell_binary(self):
        with mock.patch.dict(os.environ, {"EPLUS_LOCAL_SHELL": "/bin/bash"}), \
                mock.patch.object(transport.subprocess, "run",
                                  return_value=_completed([])) as run:
            LocalTransport().shell("id")
        self.assertEqual(run.call_args.args[0],
                         ["su", "-c", "/bin/bash -c '" + self.PATH_EXPORT + "id'"])


class StageScriptTests(unittest.TestCase):
    def _fake_repo(self, tmp):
        repo = Path(tmp) / "repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "assets" / "modules").mkdir(parents=True)
        (repo / "modules").mkdir(parents=True)
        shutil.copy(ROOT / "scripts" / "stage-module-host.sh",
                    repo / "scripts" / "stage-module-host.sh")
        blob521 = b"fake-module-521-bytes"
        (repo / "assets" / "modules" / "module_521.b64").write_text(
            base64.b64encode(blob521).decode(), encoding="ascii")
        blob910 = b"fake-module-910-bytes"
        (repo / "modules" / "module_910.apk").write_bytes(blob910)
        return repo, blob521, blob910

    def _run_script(self, tmp, repo, args):
        home = Path(tmp) / "termux-home"
        home.mkdir(exist_ok=True)
        bindir = Path(tmp) / "bin"
        bindir.mkdir(exist_ok=True)
        call_log = Path(tmp) / "calls.log"
        for name in ("su", "cp"):
            (bindir / name).write_text(
                "#!/bin/sh\necho \"CALLED %s $@\" >> %s\nexit 1\n"
                % (name, call_log), encoding="utf-8")
            (bindir / name).chmod(0o755)
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["EPLUS_TERMUX_HOME"] = str(home)
        env["PATH"] = str(bindir) + os.pathsep + env["PATH"]
        env.pop("PROOT_TMP_DIR", None)
        result = subprocess.run(
            ["sh", str(repo / "scripts" / "stage-module-host.sh"), *args],
            capture_output=True, text=True, env=env, timeout=60)
        return result, call_log

    def test_script_passes_syntax_check(self):
        result = subprocess.run(
            ["sh", "-n", str(ROOT / "scripts" / "stage-module-host.sh")],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_dry_run_is_idempotent_when_markers_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, blob521, blob910 = self._fake_repo(tmp)
            staged = repo / ".staged"
            _write_marker(staged, "module_521.apk", blob521)
            _write_marker(staged, "module_910.apk", blob910)
            _write_marker(staged, "eplus-plan-a-catalog-910.apk", blob910)
            result, call_log = self._run_script(tmp, repo, ["--dry-run"])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.count("already staged, skipping"), 3)
            self.assertFalse(call_log.exists(),
                             "dry-run must not invoke su or cp")

    def test_dry_run_prints_plan_without_running_su_or_cp(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _blob521, _blob910 = self._fake_repo(tmp)
            result, call_log = self._run_script(tmp, repo, ["--dry-run"])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.count("would stage"), 3)
            self.assertIn("su -c", result.stdout)
            self.assertFalse(call_log.exists(),
                             "dry-run must not invoke su or cp")

    def test_script_refuses_inside_proot(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _blob521, _blob910 = self._fake_repo(tmp)
            home = Path(tmp) / "termux-home"
            home.mkdir(exist_ok=True)
            env = dict(os.environ)
            env["HOME"] = str(home)
            env["EPLUS_TERMUX_HOME"] = str(home)
            env["PROOT_TMP_DIR"] = "/tmp"
            result = subprocess.run(
                ["sh", str(repo / "scripts" / "stage-module-host.sh"),
                 "--dry-run"],
                capture_output=True, text=True, env=env, timeout=60)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("proot", result.stderr.lower())


class RunTermuxStagingTests(unittest.TestCase):
    def test_run_termux_stages_before_proot_and_exports_markers(self):
        content = (ROOT / "run-termux.sh").read_text(encoding="utf-8")
        enter = (ROOT / "scripts" / "enter-proot.sh").read_text(
            encoding="utf-8")
        self.assertIn("stage-module-host.sh", content)
        # The proot invocation (with its env exports) moved to
        # scripts/enter-proot.sh; run-termux.sh launches it after staging
        # and passes the staging flag through as STAGING_OK.
        self.assertIn("EPLUS_IN_PROOT=1", enter)
        self.assertIn("EPLUS_MODULES_STAGED=1", enter)
        self.assertIn("STAGING_OK", content)
        self.assertIn("scripts/enter-proot.sh", content)
        # Staging happens in the Termux branch, before the proot entry.
        self.assertLess(content.index("stage-module-host.sh"),
                        content.index("scripts/enter-proot.sh"))
        # No /data bind into the guest: staging is the safe approach.
        self.assertNotIn("--bind", content)
        self.assertNotIn("--bind", enter)

    def test_staging_script_is_posix_sh(self):
        content = (ROOT / "scripts" / "stage-module-host.sh").read_text(
            encoding="utf-8")
        self.assertTrue(content.startswith("#!/bin/sh"))


if __name__ == "__main__":
    unittest.main()
