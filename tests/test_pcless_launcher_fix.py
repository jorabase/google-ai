"""Offline regressions for the PC-less launcher fix.

Two failures from running the c0184d92 launcher on the phone:

1. ``enter-proot.sh`` died with
   ``proot-distro: inaccessible or not found`` because it runs under
   host ``su -c``, and Android root's $PATH has no Termux usr/bin.
   The root probe had passed anyway because it tested a different
   invocation (bare ``proot-distro`` under su) than the launcher uses.
2. ``stage-module-host.sh`` reported
   ``/data/local/tmp/module_521.apk on the host does not match the
   staged source`` right after copying the same bytes, because
   ``host_matches()`` checked ``sha256sum`` in the Termux shell but
   ran it under su, where the tool may be absent; and
   ``run-termux.sh`` ignored a user-asserted ``EPLUS_MODULES_STAGED=1``
   (the staging script always ran, and on failure the flag was never
   passed into the guest).

   The bypass in (2) was later changed by the billing-loader fix: with
   the flag set the staging script now runs as an idempotent
   verify-and-repair step instead of being skipped, because a missing
   ``module_910.apk`` otherwise fails the Frida boot with an empty
   DexPathList; a staging failure still never clears the
   user-asserted flag (see ``ModulesStagedBypassTests``).

Nothing here connects to a device, Frida or Google Play: all Android
commands are answered by fake binaries in a temporary PATH.
"""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TERMUX_BIN = "/data/data/com.termux/files/usr/bin"
PROOT_DISTRO_ABS = TERMUX_BIN + "/proot-distro"

_FAKE_SU = """#!/bin/sh
# Fake su for tests: handles `su -c "<cmd>"`.
# FAKE_SU_MODE=rootok makes the absolute-path root probe succeed and
# lets the Termux sh prefix through; any other mode just evals the
# command (absolute Termux paths then fail, as under real Android root).
if [ "$1" = "-c" ]; then shift; fi
_cmd=$1
echo "$_cmd" >> "${FAKE_SU_LOG:-/dev/null}"
case "$_cmd" in
    *"login ubuntu -- true")
        if [ "${FAKE_SU_MODE:-}" = "rootok" ]; then exit 0; fi
        eval "$_cmd"; exit $?
        ;;
    /data/data/com.termux/files/usr/bin/sh\\ *)
        if [ "${FAKE_SU_MODE:-}" = "rootok" ]; then
            _rest=${_cmd#/data/data/com.termux/files/usr/bin/sh }
            eval "$_rest"; exit $?
        fi
        eval "$_cmd"; exit $?
        ;;
    *)
        eval "$_cmd"; exit $?
        ;;
esac
"""

_FAKE_PROOT_DISTRO = """#!/bin/sh
# Fake proot-distro: the trivial probe login (`login ubuntu -- true`)
# fails (simulating proot-distro unreachable under su); anything else
# records argv and exits 0 (never runs the guest script).
if [ "$1" = "login" ] && [ "$2" = "ubuntu" ] && [ "$3" = "--" ] \\
        && [ "$4" = "true" ] && [ "$#" = "4" ]; then
    exit 1
fi
printf '%s\\n' "$@" >> "${FAKE_LOG:?}"
exit 0
"""

_FAKE_PKG = """#!/bin/sh
exit 0
"""

_FAKE_STAGE = """#!/bin/sh
# Fake stage-module-host.sh: record that staging ran, exit $STAGE_EXIT.
echo RAN >> "${STAGE_MARKER_LOG:?}"
exit ${STAGE_EXIT:-1}
"""


def _write(path, text, executable=True):
    path.write_text(text, encoding="utf-8")
    if executable:
        path.chmod(0o755)
    return path


class EnterProotPathTests(unittest.TestCase):
    def _text(self):
        return (ROOT / "scripts/enter-proot.sh").read_text(encoding="utf-8")

    def test_absolute_proot_distro_path_used(self):
        text = self._text()
        self.assertIn(PROOT_DISTRO_ABS, text)
        self.assertIn('"$PROOT_DISTRO" login ubuntu', text)

    def test_no_bare_proot_distro_invocation(self):
        # A bare `proot-distro` must never be *executed*: the only bare
        # occurrence allowed is the fallback assignment value.
        for line in self._text().splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if re.match(r"^proot-distro(\s|$)", stripped):
                self.fail("bare proot-distro invocation: %r" % line)
            if "PROOT_DISTRO=proot-distro" in stripped:
                continue
            if re.search(r"[;&|]\s*proot-distro(\s|$)", stripped):
                self.fail("bare proot-distro invocation: %r" % line)

    def test_termux_path_exported(self):
        self.assertIn('export PATH="%s:$PATH"' % TERMUX_BIN, self._text())

    def test_proot_distro_invoked_with_absolute_or_fallback(self):
        # Functional: with no /data/... path on this machine the script
        # falls back to bare proot-distro from PATH; the fake records it.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            _write(bin_dir / "proot-distro", _FAKE_PROOT_DISTRO)
            env = dict(os.environ, PATH=str(bin_dir) + ":/usr/bin:/bin",
                       FAKE_LOG=str(tmp / "proot.log"))
            result = subprocess.run(
                ["sh", str(ROOT / "scripts/enter-proot.sh"),
                 str(tmp), "1", "eplus.py", "--read-only"],
                capture_output=True, text=True, timeout=30, env=env)
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            lines = (tmp / "proot.log").read_text(
                encoding="utf-8").splitlines()
            self.assertIn("login", lines)
            self.assertIn("ubuntu", lines)
            # Args after the "_" separator: repo, staging_ok, script.
            sep = lines.index("_")
            self.assertEqual(lines[sep + 1], str(tmp))
            self.assertEqual(lines[sep + 2], "1")
            self.assertEqual(lines[sep + 3], "eplus.py")


class RunTermuxProbeTests(unittest.TestCase):
    def _text(self):
        return (ROOT / "run-termux.sh").read_text(encoding="utf-8")

    def test_probe_uses_absolute_proot_distro_under_su(self):
        text = self._text()
        match = re.search(r"(?ms)_host_root_available\(\) \{(.*?)^\}", text)
        self.assertIsNotNone(match, "_host_root_available not found")
        body = match.group(1)
        self.assertIn(PROOT_DISTRO_ABS, body)
        self.assertIn('su -c', body)
        self.assertNotIn('su -c "proot-distro ', body)

    def test_su_launch_uses_absolute_termux_sh(self):
        self.assertIn("/data/data/com.termux/files/usr/bin/sh", self._text())


class LauncherBypassHarness:
    """Run the real run-termux.sh against fake Termux binaries.

    Fake repo layout: real run-termux.sh + real enter-proot.sh, a fake
    stage-module-host.sh (records invocation, exits $STAGE_EXIT), and
    fake pkg/su/proot-distro binaries in a temporary PATH.
    """

    def __init__(self, test, env_extra):
        self.test = test
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.bin_dir = self.dir / "bin"
        self.bin_dir.mkdir()
        self.repo = self.dir / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        for name in ("run-termux.sh",):
            (self.repo / name).write_bytes(
                (ROOT / name).read_bytes())
        for name in ("scripts/enter-proot.sh",):
            (self.repo / name).write_bytes(
                (ROOT / name).read_bytes())
        _write(self.repo / "scripts/stage-module-host.sh", _FAKE_STAGE)
        _write(self.bin_dir / "su", _FAKE_SU)
        _write(self.bin_dir / "proot-distro", _FAKE_PROOT_DISTRO)
        _write(self.bin_dir / "pkg", _FAKE_PKG)
        self.log = self.dir / "proot.log"
        self.marker_log = self.dir / "stage.log"
        self.su_log = self.dir / "su.log"
        self.env = dict(
            os.environ,
            PATH=str(self.bin_dir) + ":/usr/bin:/bin",
            PREFIX="/data/data/com.termux/files/usr",
            TERMUX_VERSION="1.0",
            FAKE_LOG=str(self.log),
            FAKE_SU_LOG=str(self.su_log),
            STAGE_MARKER_LOG=str(self.marker_log),
        )
        self.env.update(env_extra)

    def run(self):
        result = subprocess.run(
            ["sh", str(self.repo / "run-termux.sh"),
             "--on-device", "--script", "pro_trial_stack.py",
             "--scan", "--serial", "local",
             "--account", "olidmounshi@gmail.com"],
            capture_output=True, text=True, timeout=60, env=self.env)
        return result

    def proot_args(self):
        lines = self.log.read_text(encoding="utf-8").splitlines()
        sep = lines.index("_")
        return lines[sep + 1:]  # repo, staging_ok, script, script args...

    def cleanup(self):
        self.tmp.cleanup()


class ModulesStagedBypassTests(unittest.TestCase):
    def test_flag_set_verifies_staging_and_keeps_flag_on_failure(self):
        # The flag no longer skips staging: the staging script is
        # idempotent (it verifies each host file and only copies when a
        # file is missing or wrong), so re-running it repairs a missing
        # module_910.apk instead of sailing through to a cryptic Frida
        # ClassNotFoundException. A staging failure must still never
        # clear the user-asserted flag.
        harness = LauncherBypassHarness(
            self, {"EPLUS_MODULES_STAGED": "1", "FAKE_SU_MODE": "plain",
                   "STAGE_EXIT": "1"})
        try:
            result = harness.run()
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            self.assertIn("verifying the billing modules",
                          result.stdout)
            self.assertTrue(harness.marker_log.exists(),
                            "staging script must run to verify host "
                            "files with the flag set")
            self.assertIn("WARNING: host-side module verification failed",
                          result.stdout)
            args = harness.proot_args()
            self.assertEqual(args[1], "1")  # user-asserted flag stands
            self.assertEqual(args[2], "pro_trial_stack.py")
            self.assertIn("olidmounshi@gmail.com", args)
        finally:
            harness.cleanup()

    def test_flag_set_staging_success_passes_flag_to_guest(self):
        harness = LauncherBypassHarness(
            self, {"EPLUS_MODULES_STAGED": "1", "FAKE_SU_MODE": "plain",
                   "STAGE_EXIT": "0"})
        try:
            result = harness.run()
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            self.assertIn("verifying the billing modules",
                          result.stdout)
            self.assertTrue(harness.marker_log.exists(),
                            "staging script must run to verify host "
                            "files with the flag set")
            self.assertNotIn("WARNING: host-side module verification",
                             result.stdout)
            args = harness.proot_args()
            self.assertEqual(args[1], "1")  # staging ok, passed through
            self.assertEqual(args[2], "pro_trial_stack.py")
        finally:
            harness.cleanup()

    def test_flag_unset_staging_runs_and_failure_keeps_flag_clear(self):
        harness = LauncherBypassHarness(
            self, {"FAKE_SU_MODE": "plain", "STAGE_EXIT": "1"})
        try:
            env = dict(harness.env)
            env.pop("EPLUS_MODULES_STAGED", None)
            harness.env = env
            result = harness.run()
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            self.assertTrue(harness.marker_log.exists(),
                            "staging script must run without the flag")
            self.assertIn("WARNING: host-side module staging failed",
                          result.stdout)
            args = harness.proot_args()
            self.assertEqual(args[1], "0")  # staging failed: flag clear
        finally:
            harness.cleanup()

    def test_root_probe_success_takes_root_branch(self):
        harness = LauncherBypassHarness(
            self, {"FAKE_SU_MODE": "rootok", "STAGE_EXIT": "0"})
        try:
            env = dict(harness.env)
            env.pop("EPLUS_MODULES_STAGED", None)
            harness.env = env
            result = harness.run()
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            self.assertIn("Root available: launching proot as real "
                          "Android root (su).", result.stdout)
            # The probe ran under su (absolute path when it exists — the
            # static test covers that; here the fallback bare name is
            # used because /data/... does not exist on this machine).
            self.assertIn("login ubuntu -- true",
                          harness.su_log.read_text(encoding="utf-8"))
            args = harness.proot_args()
            self.assertEqual(args[1], "1")  # staging succeeded
        finally:
            harness.cleanup()

    def test_root_probe_failure_falls_back_unprivileged(self):
        harness = LauncherBypassHarness(
            self, {"FAKE_SU_MODE": "plain", "STAGE_EXIT": "0"})
        try:
            env = dict(harness.env)
            env.pop("EPLUS_MODULES_STAGED", None)
            harness.env = env
            result = harness.run()
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            self.assertIn("WARNING: 'su' is not available", result.stdout)
            args = harness.proot_args()
            self.assertEqual(args[1], "1")  # staging ok, passed through
        finally:
            harness.cleanup()


def _extract_host_matches():
    text = (ROOT / "scripts/stage-module-host.sh").read_text(
        encoding="utf-8")
    match = re.search(r"(?ms)^host_matches\(\) \{(.*?)^\}", text)
    assert match, "host_matches() not found in stage-module-host.sh"
    return match.group(0)


class HostMatchesRobustnessTests(unittest.TestCase):
    """host_matches() must not fail on a missing hash tool under su.

    The old code checked `command -v sha256sum` in the Termux shell
    but ran sha256sum under su, where the tool may be absent — so a
    freshly copied file "did not match the staged source".
    """

    def _run_host_matches(self, target, size, sha, root_bin_files):
        """Run the real host_matches() with a fake su.

        root_bin_files: names to expose inside the fake root shell
        (e.g. {"stat", "wc"} for a root shell without sha256sum).
        Returns (returncode, stdout).
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            root_bin = tmp / "rootbin"
            root_bin.mkdir()
            for name in ("sh", "stat", "wc", "sha256sum", "tr", "cut"):
                if name in root_bin_files:
                    src = {"sh": "/bin/sh", "stat": "/usr/bin/stat",
                           "wc": "/usr/bin/wc",
                           "sha256sum": "/usr/bin/sha256sum",
                           "tr": "/usr/bin/tr",
                           "cut": "/usr/bin/cut"}[name]
                    if os.path.exists(src):
                        os.symlink(src, root_bin / name)
            fake_bin = tmp / "bin"
            fake_bin.mkdir()
            fake_su = fake_bin / "su"
            fake_su.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"-c\" ]; then shift; fi\n"
                "PATH=\"%s\" exec /bin/sh -c \"$1\"\n" % root_bin,
                encoding="utf-8")
            fake_su.chmod(0o755)
            helper = tmp / "helper.sh"
            helper.write_text(
                _extract_host_matches() + "\n"
                "host_matches \"$1\" \"$2\" \"$3\"\n"
                "echo \"rc=$?\"\n", encoding="utf-8")
            env = dict(os.environ,
                       PATH=str(fake_bin) + ":/usr/bin:/bin")
            result = subprocess.run(
                ["sh", str(helper), str(target), str(size), sha],
                capture_output=True, text=True, timeout=30, env=env)
            return result

    def test_matching_file_passes_with_hash_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "module_521.apk"
            blob = b"fake-apk-bytes-1234"
            target.write_bytes(blob)
            import hashlib
            sha = hashlib.sha256(blob).hexdigest()
            result = self._run_host_matches(
                target, len(blob), sha,
                {"sh", "stat", "wc", "sha256sum", "tr", "cut"})
            self.assertIn("rc=0", result.stdout, result.stdout + result.stderr)

    def test_missing_sha256sum_under_su_falls_back_to_size_only(self):
        # The exact failure Fahim hit: file copied fine, but the hash
        # tool is absent from the root shell — must NOT fail staging.
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "module_521.apk"
            blob = b"fake-apk-bytes-1234"
            target.write_bytes(blob)
            import hashlib
            sha = hashlib.sha256(blob).hexdigest()
            result = self._run_host_matches(
                target, len(blob), sha,
                {"sh", "stat", "wc", "tr", "cut"})  # no sha256sum
            self.assertIn("rc=0", result.stdout, result.stdout + result.stderr)
            self.assertIn("size only", result.stdout)

    def test_genuine_size_mismatch_still_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "module_521.apk"
            target.write_bytes(b"short")
            result = self._run_host_matches(
                target, 9999, "0" * 64,
                {"sh", "stat", "wc", "sha256sum", "tr", "cut"})
            self.assertIn("rc=1", result.stdout, result.stdout + result.stderr)

    def test_genuine_sha_mismatch_still_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "module_521.apk"
            blob = b"fake-apk-bytes-1234"
            target.write_bytes(blob)
            result = self._run_host_matches(
                target, len(blob), "f" * 64,
                {"sh", "stat", "wc", "sha256sum", "tr", "cut"})
            self.assertIn("rc=1", result.stdout, result.stdout + result.stderr)

    def test_old_termux_side_sha_check_is_gone(self):
        match = re.search(
            r"(?ms)^host_matches\(\) \{(.*?)^\}",
            (ROOT / "scripts/stage-module-host.sh").read_text(
                encoding="utf-8"))
        body = match.group(1)
        self.assertNotIn("command -v sha256sum", body)
        self.assertIn("/system/bin/sha256sum", body)


if __name__ == "__main__":
    unittest.main()
