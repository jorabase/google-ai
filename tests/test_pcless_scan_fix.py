"""Offline regressions for the PC-less `--scan` force-stop fix.

A failed `am force-stop` of the Play Store must not abort a
`pro_trial_stack --scan`, and the stacking handler must print the real
exception instead of "unexpected engine error".

Nothing here connects to a device, Frida or Google Play.
"""
import importlib.util
import io
import os
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pro_trial_stack as stack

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


if __name__ == "__main__":
    unittest.main()
