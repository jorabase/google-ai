"""Offline regressions for the Frida agent-sync retry (slow phone).

Frida 17.31.0 has no knob to raise the agent-sync timeout:
SessionOptions (Device.attach) has no timeout field and Script.load()
takes none — verified against the installed frida 17.31.0 package.
The sync window is hardcoded inside frida-core, so on a slow phone
attach/load raises frida.ProcessNotRespondingError ("unexpectedly
timed out trying to sync up with agent"). FridaBridge._attach_and_load
therefore retries the whole attach+load up to AGENT_SYNC_ATTEMPTS
times and only then fails closed with a clear message.
"""
import io
import sys
import types
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import multiline_ultra
from multiline_ultra import (
    AGENT_SYNC_ATTEMPTS,
    AGENT_SYNC_RETRY_DELAY_S,
    FridaBridge,
    StateError,
)


class ProcessNotRespondingError(Exception):
    """Stand-in for frida.ProcessNotRespondingError (frida is not
    installed in this test environment)."""


class FakeScript:
    def __init__(self, bridge, fail_counter):
        # fail_counter is a shared one-item list owned by the device:
        # the first N loads overall fail, later loads succeed.
        self.bridge = bridge
        self.fail_counter = fail_counter
        self.load_calls = 0
        self.handler = None
        self.unloaded = False

    def on(self, _event, handler):
        self.handler = handler

    def load(self):
        self.load_calls += 1
        if self.fail_counter[0] > 0:
            self.fail_counter[0] -= 1
            raise ProcessNotRespondingError(
                "unexpectedly timed out trying to sync up with agent")
        # The real JS boot sends a "ready" event; deliver it straight
        # to the registered handler so _wait("ready") returns.
        if self.handler is not None:
            self.handler({"type": "send",
                          "payload": {"ev": "ready"}}, None)

    def unload(self):
        self.unloaded = True


class FakeSession:
    def __init__(self, bridge, fail_counter):
        self.bridge = bridge
        self.fail_counter = fail_counter
        self.detached = False
        self.script = FakeScript(bridge, fail_counter)

    def create_script(self, _source):
        return self.script

    def detach(self):
        self.detached = True


class FakeDevice:
    def __init__(self, bridge, fail_attach_times=0, fail_load_times=0):
        self.bridge = bridge
        self.fail_attach_times = fail_attach_times
        self.fail_counter = [fail_load_times]
        self.attach_calls = 0
        self.sessions = []

    def attach(self, pid):
        self.attach_calls += 1
        if self.attach_calls <= self.fail_attach_times:
            raise ProcessNotRespondingError(
                "unexpectedly timed out trying to sync up with agent")
        session = FakeSession(self.bridge, self.fail_counter)
        self.sessions.append(session)
        return session


def _fake_frida_module():
    module = types.ModuleType("frida")
    module.ProcessNotRespondingError = ProcessNotRespondingError
    return module


class AttachAndLoadTests(unittest.TestCase):
    def _bridge(self):
        return FridaBridge(timeout=5)

    def _run(self, bridge, device):
        with patch.dict(sys.modules, {"frida": _fake_frida_module()}):
            with patch("time.sleep") as sleep:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    bridge._attach_and_load(device, 1234)
                return sleep, buf.getvalue()

    def test_attach_timeout_retries_once_then_succeeds(self):
        bridge = self._bridge()
        device = FakeDevice(bridge, fail_attach_times=1)
        sleep, out = self._run(bridge, device)
        self.assertEqual(device.attach_calls, 2)
        self.assertIs(bridge.session, device.sessions[-1])
        self.assertIsNotNone(bridge.script)
        sleep.assert_called_once_with(AGENT_SYNC_RETRY_DELAY_S)
        self.assertIn("did not answer in time (attempt 1/3)", out)
        self.assertIn("retrying in 5s", out)

    def test_load_timeout_detaches_half_open_session_then_succeeds(self):
        bridge = self._bridge()
        device = FakeDevice(bridge, fail_load_times=1)
        sleep, out = self._run(bridge, device)
        self.assertEqual(device.attach_calls, 2)
        # The first session was detached before the retry.
        self.assertTrue(device.sessions[0].detached)
        self.assertFalse(device.sessions[-1].detached)
        self.assertIs(bridge.session, device.sessions[-1])
        sleep.assert_called_once_with(AGENT_SYNC_RETRY_DELAY_S)
        self.assertIn("did not answer in time (attempt 1/3)", out)

    def test_all_attempts_failing_raises_clear_state_error(self):
        bridge = self._bridge()
        device = FakeDevice(bridge, fail_attach_times=99)
        with patch.dict(sys.modules, {"frida": _fake_frida_module()}):
            with patch("time.sleep") as sleep:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    with self.assertRaisesRegex(
                            StateError, "did not respond after 3 attempts"):
                        bridge._attach_and_load(device, 1234)
        self.assertEqual(device.attach_calls, AGENT_SYNC_ATTEMPTS)
        # Sleeps happen between attempts only, never after the last.
        self.assertEqual(sleep.call_count, AGENT_SYNC_ATTEMPTS - 1)
        self.assertIn("Open Google One in the foreground", buf.getvalue())
        self.assertIsNone(bridge.session)

    def test_deterministic_boot_error_is_not_retried(self):
        # A script that loads but never sends "ready": _wait raises
        # StateError immediately (timeout=0), and the helper must NOT
        # retry — a real problem is never hidden behind retries.
        bridge = FridaBridge(timeout=0)

        class SilentScript(FakeScript):
            def load(self):
                self.load_calls += 1
                # No ready event delivered.

        class SilentSession(FakeSession):
            def __init__(self, bridge):
                super().__init__(bridge, [0])

            def create_script(self, _source):
                self.script = SilentScript(self.bridge, [0])
                return self.script

        class SilentDevice(FakeDevice):
            def attach(self, pid):
                self.attach_calls += 1
                session = SilentSession(self.bridge)
                self.sessions.append(session)
                return session

        device = SilentDevice(bridge)
        with patch.dict(sys.modules, {"frida": _fake_frida_module()}):
            with patch("time.sleep") as sleep:
                with self.assertRaisesRegex(
                        StateError, "Timed out waiting for the Frida event"):
                    bridge._attach_and_load(device, 1234)
        self.assertEqual(device.attach_calls, 1)
        sleep.assert_not_called()

    def test_retry_budget_is_about_thirty_seconds(self):
        # Three attempts: each sync window plus the 5s pause between
        # attempts gives the hook step up to ~30s of budget instead of
        # failing on the first slow sync.
        self.assertEqual(AGENT_SYNC_ATTEMPTS, 3)
        self.assertEqual(AGENT_SYNC_RETRY_DELAY_S, 5)

    def test_no_bare_attach_remains_outside_helper(self):
        # Every attach in the bridge must go through the retry helper,
        # or a future call site silently loses the slow-device retry.
        import re
        with open(multiline_ultra.__file__, encoding="utf-8") as handle:
            text = handle.read()
        attaches = re.findall(r"\.attach\(pid\)", text)
        self.assertEqual(len(attaches), 1, attaches)


if __name__ == "__main__":
    unittest.main()
