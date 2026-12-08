"""Pure Frida compatibility checks; no real Android or checkout."""
import importlib.util
import io
import lzma
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

script = Path(__file__).resolve().parents[1] / "ultra0.py"
spec = importlib.util.spec_from_file_location("google_ai_original", script)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class FridaCompatibilityTests(unittest.TestCase):
    def test_pinned_host_is_not_reinstalled(self):
        with patch("importlib.metadata.version", return_value="17.31.0"), patch.object(mod.subprocess, "run") as run:
            mod.ensure_frida_client()
            run.assert_not_called()

    def test_mismatched_frida_reinstalls_and_restarts(self):
        with patch("importlib.metadata.version", return_value="17.27.0"), \
             patch.dict(os.environ, {"ULTRA0_FRIDA_REPAIR_ATTEMPTED": "0"}), \
             patch.object(mod.subprocess, "run", return_value=MagicMock(returncode=0)), \
             patch.object(mod.os, "execv", side_effect=RuntimeError("mock process restart")) as restart:
            with self.assertRaisesRegex(RuntimeError, "mock process restart"):
                mod.ensure_frida_client()
            restart.assert_called_once()

    def test_failed_install_explains_error(self):
        with patch("importlib.metadata.version", return_value="17.27.0"), \
             patch.dict(os.environ, {"ULTRA0_FRIDA_REPAIR_ATTEMPTED": "0"}), \
             patch.object(mod.subprocess, "run", return_value=MagicMock(returncode=1, stderr="network error")), \
             patch.object(mod.os, "execv") as restart:
            with self.assertRaisesRegex(RuntimeError, "network error"):
                mod.ensure_frida_client()
            restart.assert_not_called()

    def test_matching_server_is_kept(self):
        def shell(*args, **kwargs):
            if "pidof frida-server" in args[-1]: return "4123"
            if "--version" in args[-1]: return "17.31.0"
            raise AssertionError(args)
        with patch.object(mod, "ensure_frida_client"), patch.object(mod, "sh", side_effect=shell) as adb:
            mod.ensure_frida_server()
            self.assertEqual(adb.call_count, 2)

    def test_mismatched_running_server_is_replaced(self):
        state = {"pid": "4123", "version": "17.27.0", "pushed": False}
        calls = []
        def shell(*args, **kwargs):
            command = " ".join(args)
            calls.append(command)
            if "pidof frida-server" in command: return state["pid"]
            if "--version" in command: return state["version"]
            if "getprop ro.product.cpu.abi" in command: return "x86_64"
            if "kill 4123" in command: state["pid"] = ""; return ""
            if args[0] == "push":
                state["pushed"] = True
                state["version"] = "17.31.0"
                return ""
            if "shell id" in command: return "uid=0(root)"
            if "nohup " in command: state["pid"] = "8200"; return ""
            if "chmod 755" in command: return ""
            raise AssertionError(args)
        compressed = lzma.compress(b"test binary; do not execute")
        with patch.object(mod, "ensure_frida_client"), patch.object(mod, "sh", side_effect=shell), \
             patch.object(mod.time, "sleep"), patch("urllib.request.urlopen", return_value=io.BytesIO(compressed)):
            mod.ensure_frida_server()
        self.assertTrue(state["pushed"])
        self.assertEqual(state["pid"], "8200")
        self.assertTrue(any("kill 4123" in c for c in calls))

    # ---- Step 3: on-device mode never touches the running frida-server. ----

    def test_on_device_mismatched_client_is_reported_not_reinstalled(self):
        with patch("importlib.metadata.version", return_value="17.27.0"), \
             patch.object(mod, "on_device_mode", return_value=True), \
             patch.object(mod.subprocess, "run") as run, \
             patch.object(mod.os, "execv") as restart:
            with self.assertRaisesRegex(RuntimeError, "never reinstalls Frida on-device"):
                mod.ensure_frida_client()
            run.assert_not_called()
            restart.assert_not_called()

    def test_on_device_matching_client_is_accepted(self):
        with patch("importlib.metadata.version", return_value="17.31.0"), \
             patch.object(mod, "on_device_mode", return_value=True), \
             patch.object(mod.subprocess, "run") as run:
            mod.ensure_frida_client()
            run.assert_not_called()

    def test_on_device_running_server_is_reused_untouched(self):
        with patch.object(mod, "ensure_frida_client"), \
             patch.object(mod, "on_device_mode", return_value=True), \
             patch.object(mod, "_frida_server_reachable", return_value=True), \
             patch.object(mod, "sh", side_effect=AssertionError("must not shell out")):
            mod.ensure_frida_server()

    def test_on_device_missing_server_fails_closed(self):
        with patch.object(mod, "ensure_frida_client"), \
             patch.object(mod, "on_device_mode", return_value=True), \
             patch.object(mod, "_frida_server_reachable", return_value=False), \
             patch.object(mod, "sh", side_effect=AssertionError("must not shell out")):
            with self.assertRaisesRegex(RuntimeError, "Start frida-server 17.31.0 manually"):
                mod.ensure_frida_server()

    def test_on_device_device_mapping_uses_remote_device(self):
        manager = MagicMock()
        manager.add_remote_device.return_value = MagicMock(id="127.0.0.1:27042")
        fake_frida = MagicMock()
        fake_frida.get_device_manager.return_value = manager
        with patch.object(mod, "on_device_mode", return_value=True), \
             patch.object(mod, "verify_adb_target_pid", return_value=mod.PKG), \
             patch.dict(sys.modules, {"frida": fake_frida}):
            device = mod.get_target_frida_device(1234, "local")
        manager.add_remote_device.assert_called_once_with("127.0.0.1:27042")
        self.assertEqual(device.id, "127.0.0.1:27042")

    def test_java_bridge_is_prepended_and_hook_kept(self):
        hook = "var PRODUCTS=[\"g1.test\"]; send(1);"
        script = mod.with_java_bridge(hook)
        self.assertIn("var bridge=function()", script)
        self.assertIn("globalThis,'Java'", script)
        self.assertTrue(script.endswith(hook))
        self.assertIn("var PRODUCTS=[\"g1.test\"];", script)

    def test_vendored_java_bridge_exists(self):
        bridge = Path(mod.__file__).resolve().parent / "assets" / "frida" / "java-bridge.js"
        self.assertTrue(bridge.is_file())
        self.assertIn("var bridge=function()", bridge.read_text(encoding="utf-8"))

    def test_missing_java_bridge_fails_closed(self):
        with patch.object(mod, "JAVA_BRIDGE_PATH", Path("/nonexistent/java-bridge.js")), \
             patch.dict(sys.modules, {"frida_tools": None}):
            with self.assertRaisesRegex(RuntimeError, "frida-java-bridge is missing"):
                mod.with_java_bridge("send(1);")


class PlanADeviceFridaTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "plan_a_device.py"
        spec = importlib.util.spec_from_file_location("google_ai_plan_a_device", path)
        self.device = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.device)

    def test_on_device_stop_and_kill_refuse_without_shelling_out(self):
        with patch.object(self.device, "on_device_mode", return_value=True), \
             patch.object(self.device, "sh", side_effect=AssertionError("must not shell out")):
            with self.assertRaisesRegex(RuntimeError, "never touched"):
                self.device.kill_frida_processes()
            with self.assertRaisesRegex(RuntimeError, "never touched"):
                self.device.stop_frida_server()

    def test_frida_server_is_never_bound_to_all_interfaces(self):
        source = (Path(__file__).resolve().parents[1] / "plan_a_device.py").read_text(encoding="utf-8")
        self.assertNotIn("-l 0.0.0.0", source)
        self.assertNotIn("0.0.0.0:%d", source)
        self.assertIn("-l 127.0.0.1:%d", source)


if __name__ == "__main__":
    unittest.main()
