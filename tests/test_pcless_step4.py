"""PC-less Step 4: Windows-only paths are excluded from the on-device path.

Pins docs/PCLESS-WINDOWS-EXCLUSIONS.md: the on-device entry points never
reference a Windows-only file, command_for_step() never returns a
PowerShell command on Linux/macOS (even with an explicit shell=), the
plan_a_launcher dead stages are gone, and stage_cleanup() routes through
the transport with explicit confirmation and never kills frida on-device.
"""
import ast
import os
from pathlib import Path
import tempfile
from unittest import mock
import unittest

ROOT = Path(__file__).resolve().parents[1]

WINDOWS_MARKERS = ("mumu_remote", "setup_env", "run-all", ".ps1", ".bat", "startfile")
EXCLUDED_FILES = (
    "setup_env.py",
    "mumu_remote.py",
    "run-all.ps1",
    "legacy/windows/00-environment-check.bat",
    "tools/windows/setup-environment.bat",
    "scripts/user-errors.ps1",
    "tests/test_report_identity.ps1",
    "tests/test_terminal_prompts.ps1",
    "tests/test_user_errors.ps1",
    "ePlus-AI-Toolkit.command",
)
EXPECTED_LAUNCHER_STAGES = {
    "inspect", "auto", "initial", "add-ultra", "strip-base", "selftest", "cleanup",
}


class OnDeviceExclusionTests(unittest.TestCase):
    def test_on_device_entry_points_reference_no_windows_files(self):
        for filename in ("eplus.py", "eplus_transport.py", "run-termux.sh"):
            with self.subTest(file=filename):
                content = (ROOT / filename).read_text(encoding="utf-8")
                for marker in WINDOWS_MARKERS:
                    self.assertNotIn(marker, content)

    def test_excluded_files_are_documented(self):
        doc = ROOT / "docs" / "PCLESS-WINDOWS-EXCLUSIONS.md"
        self.assertTrue(doc.is_file())
        content = doc.read_text(encoding="utf-8")
        for filename in EXCLUDED_FILES:
            with self.subTest(file=filename):
                self.assertIn(filename, content)

    def test_command_for_step_never_returns_powershell_on_linux_or_macos(self):
        from tui_core import command_for_step

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ("macos_runner.py", "ultra0.py", "multiline_ultra.py"):
                (root / name).touch()
            for platform in ("linux", "darwin"):
                for shell in (None, "pwsh"):
                    for step in range(5):
                        with self.subTest(platform=platform, shell=shell, step=step), \
                                mock.patch("tui_core.sys.platform", platform):
                            command = command_for_step(step, root, shell=shell)
                            joined = " ".join(command)
                            self.assertNotIn("powershell", joined)
                            self.assertNotIn("pwsh", joined)
                            self.assertNotIn("run-all.ps1", joined)
                            self.assertIn(command[1], (
                                str(root / "macos_runner.py"),
                                str(root / "ultra0.py"),
                                str(root / "multiline_ultra.py"),
                            ))


class PlanALauncherStep4Tests(unittest.TestCase):
    def test_dead_stages_removed(self):
        import plan_a_launcher

        self.assertEqual(set(plan_a_launcher.STAGES), EXPECTED_LAUNCHER_STAGES)
        source = (ROOT / "plan_a_launcher.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        removed_names = {"MENU", "ENVCHECK", "GUIDE"}
        removed_funcs = {"stage_menu", "stage_envcheck", "stage_docs"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                self.assertNotIn(node.id, removed_names)
            if isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "startfile")
            if isinstance(node, ast.FunctionDef):
                self.assertNotIn(node.name, removed_funcs)

    def test_cleanup_on_device_skips_frida_kill_and_needs_confirmation(self):
        import plan_a_launcher

        calls = []
        with mock.patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1"}), \
                mock.patch("builtins.input", return_value="y"), \
                mock.patch("plan_a_device.sh",
                           side_effect=lambda *args, **kwargs: calls.append(args) or ""), \
                mock.patch("shutil.rmtree"):
            self.assertEqual(plan_a_launcher.stage_cleanup(), 0)
        self.assertEqual(
            calls, [("shell", "rm -f /data/local/tmp/plan_a_library_live.db")])
        self.assertFalse(any("frida" in " ".join(map(str, c)) or
                             "kill" in " ".join(map(str, c)) for c in calls))

        calls.clear()
        with mock.patch.dict(os.environ, {"EPLUS_ON_DEVICE": "1"}), \
                mock.patch("builtins.input", return_value="n"), \
                mock.patch("plan_a_device.sh",
                           side_effect=lambda *args, **kwargs: calls.append(args) or ""), \
                mock.patch("shutil.rmtree"):
            self.assertEqual(plan_a_launcher.stage_cleanup(), 1)
        self.assertEqual(calls, [])

    def test_cleanup_on_pc_kills_frida_after_confirmation(self):
        import plan_a_launcher

        calls = []
        with mock.patch.dict(os.environ, {"EPLUS_ON_DEVICE": "0"}), \
                mock.patch("builtins.input", return_value="y"), \
                mock.patch("plan_a_device.sh",
                           side_effect=lambda *args, **kwargs: calls.append(args) or ""), \
                mock.patch("plan_a_device.kill_frida_processes",
                           side_effect=lambda: calls.append(("kill_frida",))), \
                mock.patch("shutil.rmtree"):
            self.assertEqual(plan_a_launcher.stage_cleanup(), 0)
        self.assertIn(("kill_frida",), calls)
        self.assertIn(("shell", "rm -f /data/local/tmp/plan_a_library_live.db"), calls)


if __name__ == "__main__":
    unittest.main()
