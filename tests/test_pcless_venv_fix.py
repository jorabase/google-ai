"""Offline regressions for the PC-less venv-removal fix.

On 2026-12-08 run-termux.sh hung at "running diagnostics inside
proot Ubuntu (Python 3.12)": Fahim had deleted .venv, so
scripts/enter-proot.sh ran `python3 -m venv .venv` inside proot
(ensurepip bootstrap fails/hangs there) and the next line
`. .venv/bin/activate` failed with
"line 22: .venv/bin/activate: No such file or directory".

The fix removes the virtual-environment setup from both launchers
entirely: the toolkit runs on the system python3 in proot Ubuntu,
where frida 17.31.0 is already installed globally. enter-proot.sh
now pre-flights that frida import (exact pinned version) and fails
closed with the exact pip fix command instead of failing obscurely
later inside the toolkit.

Nothing here connects to a device, Frida or Google Play: the guest
block is exercised with a fake python3 on PATH.
"""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FRIDA_FIX = "pip3 install --break-system-packages frida==17.31.0"

_FAKE_PYTHON3 = """#!/bin/sh
# Fake python3 for the guest-block tests.
# FAKE_FRIDA_VERSION unset/empty -> `import frida` fails.
# Otherwise `python3 -c "import frida; ..."` prints that version.
# Any other invocation (the final exec line) records argv and exits 0.
if [ "$1" = "-c" ]; then
    case "$2" in
        *import\\ frida*)
            if [ -z "${FAKE_FRIDA_VERSION:-}" ]; then
                echo "ModuleNotFoundError: No module named 'frida'" >&2
                exit 1
            fi
            printf '%s\\n' "$FAKE_FRIDA_VERSION"
            exit 0
            ;;
    esac
fi
printf '%s\\n' "$@" >> "${FAKE_PYTHON_LOG:?}"
exit 0
"""


def _write(path, text, executable=True):
    path.write_text(text, encoding="utf-8")
    if executable:
        path.chmod(0o755)
    return path


def _extract_guest_block():
    """Return the guest bash -c '...' block from enter-proot.sh."""
    text = (ROOT / "scripts/enter-proot.sh").read_text(encoding="utf-8")
    start = text.index("bash -c '") + len("bash -c '")
    end = text.index("\n' _ ", start)
    return text[start:end]


class NoVenvTests(unittest.TestCase):
    def test_no_venv_in_launchers(self):
        for name in ("run-termux.sh", "scripts/enter-proot.sh"):
            text = (ROOT / name).read_text(encoding="utf-8")
            for banned in (".venv", "python -m venv", "activate",
                           "ensurepip", "python3-venv", "apt install"):
                self.assertNotIn(banned, text,
                                 "%s still contains %r" % (name, banned))

    def test_guest_runs_system_python3_directly(self):
        text = (ROOT / "scripts/enter-proot.sh").read_text(encoding="utf-8")
        self.assertIn('exec python3 "$_script" "$@"', text)

    def test_env_exports_preserved(self):
        text = (ROOT / "scripts/enter-proot.sh").read_text(encoding="utf-8")
        for export in ("EPLUS_ON_DEVICE=1", "EPLUS_IN_PROOT=1",
                       "EPLUS_MODULES_STAGED=1"):
            self.assertIn(export, text)

    def test_frida_preflight_present(self):
        text = (ROOT / "scripts/enter-proot.sh").read_text(encoding="utf-8")
        self.assertIn('python3 -c "import frida; print(frida.__version__)"',
                      text)
        self.assertIn("17.31.0", text)
        self.assertIn(FRIDA_FIX, text)

    def test_preflight_checks_python3_first(self):
        text = (ROOT / "scripts/enter-proot.sh").read_text(encoding="utf-8")
        self.assertIn("command -v python3", text)
        self.assertIn("python3 is missing in proot Ubuntu", text)

    def test_docs_say_system_python3(self):
        pc = (ROOT / "README-PCLESS.md").read_text(encoding="utf-8")
        self.assertIn("using the system python3 directly", pc)
        self.assertIn("no `.venv`", pc)
        excl = (ROOT / "docs/PCLESS-WINDOWS-EXCLUSIONS.md").read_text(
            encoding="utf-8")
        self.assertIn("system python3 directly, no `.venv`", excl)
        self.assertIn("frida-tools already installed globally in proot", excl)


class GuestBlockFunctionalTests(unittest.TestCase):
    """Run the real guest block against a fake python3.

    The fake answers `import frida` from FAKE_FRIDA_VERSION and
    records the final `python3 <script> ...` invocation, so the
    pre-flight pass/fail paths are exercised without proot or Frida.
    """

    def _run_guest(self, frida_version=None, python3_present=True):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            log = tmp / "python.log"
            if python3_present:
                _write(bin_dir / "python3", _FAKE_PYTHON3)
            helper = tmp / "guest.sh"
            helper.write_text(_extract_guest_block(), encoding="utf-8")
            env = dict(os.environ,
                       PATH=str(bin_dir) + ":/usr/bin:/bin",
                       FAKE_PYTHON_LOG=str(log))
            if frida_version is not None:
                env["FAKE_FRIDA_VERSION"] = frida_version
            if not python3_present:
                # PATH with no real python3 anywhere on it: the guest
                # must report python3 missing (not fall through to the
                # host /usr/bin/python3). /bin/sh is absolute here.
                env["PATH"] = str(bin_dir)
                shell = "/bin/sh"
            else:
                shell = "sh"
            result = subprocess.run(
                [shell, str(helper), str(tmp), "1", "pro_trial_stack.py",
                 "--scan", "--serial", "local",
                 "--account", "olidmounshi@gmail.com"],
                capture_output=True, text=True, timeout=30, env=env)
            ran = log.read_text(encoding="utf-8").splitlines() \
                if log.exists() else []
            return result, ran

    def test_frida_17_31_0_reaches_script(self):
        result, ran = self._run_guest(frida_version="17.31.0")
        self.assertEqual(result.returncode, 0,
                         result.stdout + result.stderr)
        self.assertIn("frida 17.31.0 OK", result.stdout)
        self.assertEqual(ran[0], "pro_trial_stack.py")
        self.assertIn("--scan", ran)
        self.assertIn("olidmounshi@gmail.com", ran)

    def test_frida_missing_fails_closed_with_fix_command(self):
        result, ran = self._run_guest(frida_version=None)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not importable", result.stderr)
        self.assertIn(FRIDA_FIX, result.stderr)
        self.assertEqual(ran, [], "script must not run without frida")

    def test_frida_wrong_version_fails_closed_with_fix_command(self):
        result, ran = self._run_guest(frida_version="16.5.9")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("16.5.9", result.stderr)
        self.assertIn("needs 17.31.0", result.stderr)
        self.assertIn(FRIDA_FIX, result.stderr)
        self.assertEqual(ran, [], "script must not run on version mismatch")

    def test_python3_missing_fails_closed(self):
        result, ran = self._run_guest(python3_present=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("python3 is missing in proot Ubuntu", result.stderr)
        self.assertEqual(ran, [])


if __name__ == "__main__":
    unittest.main()
