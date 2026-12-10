"""Offline regressions for the warm-reuse scan fix (slow cloud phone).

The 3-attempt agent-sync retry (commit 6b37f032) did not help: every
run force-stopped Google One first, so the JVM was cold and every
retry re-sent the same big script to the same cold runtime. The scan
path now reuses an already running Google One and waits 30s after
the PID is verified before the first attach. (15s was raised to 30s
after a cold-started Google One still did not answer after 15s
plus all 3 agent-sync retries.)
"""
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

import multiline_ultra
import ultra0
from multiline_ultra import FridaBridge


class ProcessNotRespondingError(Exception):
    """Stand-in for frida.ProcessNotRespondingError."""


class FakeScript:
    def __init__(self):
        self.handler = None

    def on(self, _event, handler):
        self.handler = handler

    def load(self):
        if self.handler is not None:
            self.handler({"type": "send", "payload": {"ev": "ready"}}, None)

    def unload(self):
        pass


class FakeSession:
    def __init__(self):
        self.script = FakeScript()
        self.detached = False

    def create_script(self, _source):
        return self.script

    def detach(self):
        self.detached = True


def _recording_sh_factory(pidof_results):
    """Fake ultra0.sh: answers pm path / pidof, records everything."""
    calls = []
    pidof_queue = list(pidof_results)

    def fake_sh(*args, **kwargs):
        calls.append(args)
        joined = " ".join(str(a) for a in args)
        if "pm path" in joined:
            return "package:/data/app/base.apk\n"
        if "pidof" in joined:
            return pidof_queue.pop(0) if pidof_queue else ""
        return ""

    fake_sh.calls = calls
    return fake_sh


class LaunchAppReuseTests(unittest.TestCase):
    def test_reuse_running_app_returns_pid_without_force_stop(self):
        fake_sh = _recording_sh_factory(["1234\n"])
        with patch.object(ultra0, "sh", fake_sh), patch("time.sleep"):
            self.assertEqual(ultra0.launch_app(restart=False), 1234)
        joined = " ".join(" ".join(str(a) for a in c) for c in fake_sh.calls)
        self.assertNotIn("force-stop", joined)
        self.assertNotIn("monkey", joined)

    def test_reuse_falls_back_to_start_when_not_running(self):
        # pidof empty at the reuse check, then 1234 once the app starts.
        fake_sh = _recording_sh_factory(["", "1234\n"])
        with patch.object(ultra0, "sh", fake_sh), patch("time.sleep"):
            self.assertEqual(ultra0.launch_app(restart=False), 1234)
        joined = " ".join(" ".join(str(a) for a in c) for c in fake_sh.calls)
        self.assertIn("force-stop", joined)
        self.assertIn("monkey", joined)

    def test_default_still_restarts_running_app(self):
        fake_sh = _recording_sh_factory(["1234\n", "1234\n"])
        with patch.object(ultra0, "sh", fake_sh), patch("time.sleep"):
            self.assertEqual(ultra0.launch_app(), 1234)
        joined = " ".join(" ".join(str(a) for a in c) for c in fake_sh.calls)
        self.assertIn("force-stop", joined)


def _fake_frida_module(order):
    module = types.ModuleType("frida")
    module.ProcessNotRespondingError = ProcessNotRespondingError

    class Remote:
        def attach(self, pid):
            order.append(("attach", pid))
            return FakeSession()

    class Manager:
        def add_remote_device(self, _address):
            return Remote()

    module.get_device_manager = lambda: Manager()
    return module


class WarmReuseBridgeTests(unittest.TestCase):
    def _open_verified(self, bridge, order):
        bridge.device = types.SimpleNamespace(ADB="x", SERIAL="local")
        with patch.object(multiline_ultra, "on_device_mode", return_value=True), \
             patch.object(ultra0, "ensure_root"), \
             patch.object(ultra0, "current_play_account", return_value="a@b.com"), \
             patch.object(ultra0, "ensure_frida_server"), \
             patch.object(ultra0, "ensure_module_apk"), \
             patch.object(ultra0, "launch_app", return_value=123) as launch, \
             patch.object(ultra0, "verify_adb_target_pid", return_value="Google One"), \
             patch.dict(sys.modules, {"frida": _fake_frida_module(order)}), \
             patch("time.sleep", side_effect=lambda s: order.append(("sleep", s))):
            result = bridge._open_verified_device()
        return result, launch

    def test_scan_reuses_running_app_and_settles_30s_before_attach(self):
        order = []
        bridge = FridaBridge(expected_account="a@b.com", expected_device="local",
                             reuse_running_app=True, attach_settle_s=30)
        result, launch = self._open_verified(bridge, order)
        self.assertIs(result, bridge)
        launch.assert_called_once_with(restart=False)
        # The 30s settle happens after PID verification and BEFORE the
        # first attach; the attach then succeeds on the first try.
        self.assertEqual(order, [("sleep", 30), ("attach", 123)])
        self.assertIsNotNone(bridge.session)
        self.assertIsNotNone(bridge.script)

    def test_defaults_keep_old_behaviour(self):
        bridge = FridaBridge(expected_account="a@b.com", expected_device="local")
        self.assertFalse(bridge.reuse_running_app)
        self.assertEqual(bridge.attach_settle_s, 0)
        order = []
        result, launch = self._open_verified(bridge, order)
        self.assertIs(result, bridge)
        launch.assert_called_once_with(restart=True)
        self.assertEqual(order, [("attach", 123)])


class OpenBridgeTests(unittest.TestCase):
    def test_pro_trial_stack_opens_warm_reuse_bridge(self):
        import pro_trial_stack

        with patch.object(multiline_ultra, "FridaBridge") as bridge_cls:
            pro_trial_stack._open_bridge("local", "a@b.com")
        bridge_cls.assert_called_once_with(
            expected_account="a@b.com", expected_device="local",
            reuse_running_app=True, attach_settle_s=30)


if __name__ == "__main__":
    unittest.main()
