#!/usr/bin/env python3
"""ASCII-only runtime discovery for Windows PowerShell and other terminals.

The original helpers print Unicode progress banners. Those outputs may fail in
cp1252 pipelines. Capture banners and emit only one Base64-encoded UTF-8 value.
No purchase, offer or payment operations are performed here.
"""
import argparse
import base64
import contextlib
import io
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Imported after ROOT is on sys.path (this file runs as a script).
from eplus_transport import LOCAL_SERIAL, on_device_mode


class RuntimeUICaptureError(RuntimeError):
    """A recognized UI capture failure, mapped to the shared exit code 23."""


def open_android_accounts(serial, *, single_device=False):
    from device_diagnostics import locate_adb
    from device_selector import adb_command, online_serials, prefer_alias, same_boot_transports

    # On-device the adb lookup is skipped; the local transport is the device.
    adb = None if on_device_mode() else locate_adb()
    if not adb and not on_device_mode():
        return "missing_adb"
    online = online_serials(adb, distinguish_failure=True)
    if online is None:
        return "adb_error"
    if single_device and online:
        if serial and serial not in online:
            return "device_offline"
        serial = serial or prefer_alias(online)
        if not same_boot_transports(adb, serial, online):
            return "multiple_devices"
    if serial not in online:
        return "device_offline"
    result = adb_command(adb, "-s", serial, "shell", "am", "start", "-W",
                         "-a", "android.settings.SYNC_SETTINGS", "-p", "com.android.settings", timeout=20)
    if result is None or result.returncode or not re.search(r"^Status: ok\s*$", result.stdout, re.MULTILINE):
        return "settings_unavailable"
    return "opened"


def read_active_play_profile(close_apps=False, serial=None):
    from device_diagnostics import locate_adb
    from device_selector import (
        adb_command, close_blocking_apps, online_serials, prefer_alias, same_boot_transports,
    )
    import ultra0

    # On-device the adb lookup is skipped; the local transport is the device.
    adb = None if on_device_mode() else locate_adb()
    if not adb and not on_device_mode():
        return {"status": "adb_missing"}
    online = online_serials(adb, distinguish_failure=True)
    if online is None:
        return {"status": "adb_error"}
    if not online:
        return {"status": "device_missing"}
    if serial and serial not in online:
        return {"status": "device_mismatch"}
    serial = serial or prefer_alias(online)
    if not same_boot_transports(adb, serial, online):
        return {"status": "device_ambiguous"}
    probe = adb_command(adb, "-s", serial, "shell", "echo", "eplus-adb-check", timeout=6)
    if probe is None or probe.returncode or probe.stdout.strip() != "eplus-adb-check":
        return {"status": "adb_shell_unresponsive"}
    ultra0.ADB, ultra0.SERIAL = adb, serial
    if close_apps:
        # Opt-in (Pro): an open Google One or Google Pay window can break UI capture.
        close_blocking_apps(adb, serial)
    try:
        account = ultra0.current_play_account(restart=True)
    except ultra0.UICaptureError:
        return {"status": "ui_capture_failed"}
    if not account:
        return {"status": "account_unverified"}
    return {"status": "ready", "account": account, "serial": serial}


def resolve_value(command, serial=None, vmindex=None, close_apps=False):
    with contextlib.redirect_stdout(io.StringIO()):
        if command == "active-play-profile":
            return json.dumps(read_active_play_profile(close_apps=close_apps, serial=serial), separators=(",", ":"))
        if command == "adb":
            # On-device there is no adb binary; "local" names the transport.
            if on_device_mode():
                return LOCAL_SERIAL
            import setup_env
            return str(setup_env.find_adb())
        if command == "device":
            if on_device_mode():
                return LOCAL_SERIAL
            import setup_env
            from device_selector import auto_select_device
            return auto_select_device(setup_env.find_adb()) or ""
        if command == "connect-device":
            # On-device the phone itself is already the device.
            if on_device_mode():
                return LOCAL_SERIAL
            import setup_env
            return setup_env.connect_emulator(setup_env.find_adb()) or ""
        if command == "android-account-settings":
            return open_android_accounts(serial)
        if command == "android-account-settings-connected":
            return open_android_accounts(serial, single_device=True)
        if command == "start-mumu":
            import os
            from mumu_remote import start_android
            if sys.platform != "win32":
                raise RuntimeError("MuMu startup is Windows-only")
            return start_android(os.environ.get("ADB_PATH", "adb"), vmindex=vmindex)
        if command == "play-accounts-existing":
            # Startup must not install ADB or connect to emulator ports.
            from device_diagnostics import locate_adb
            from device_selector import online_serials
            import ultra0
            # On-device the adb lookup is skipped; the local transport is used.
            adb = None if on_device_mode() else locate_adb()
            if (not adb and not on_device_mode()) or not serial or serial not in online_serials(adb):
                raise RuntimeError("Existing Android transport unavailable")
            ultra0.ADB = adb
            ultra0.SERIAL = serial
            return json.dumps(ultra0.available_google_accounts(), separators=(",", ":"))
        if command in ("play-account", "play-accounts"):
            import ultra0
            ultra0.ADB = ultra0.find_adb()
            ultra0.pick_device(preferred=serial)
            if command == "play-accounts":
                # Candidate list only: not verified as current billing account.
                return json.dumps(ultra0.available_google_accounts(), separators=(",", ":"))
            try:
                return str(ultra0.current_play_account() or "")
            except ultra0.UICaptureError:
                raise RuntimeUICaptureError("Android UI capture failed") from None
    raise ValueError("Unsupported runtime lookup command")


def main(argv=None):
    parser = argparse.ArgumentParser(description="ASCII-safe runtime metadata lookup")
    parser.add_argument("command", choices=("adb", "device", "connect-device", "start-mumu",
                                           "play-account", "play-accounts", "play-accounts-existing",
                                           "active-play-profile",
                                           "android-account-settings", "android-account-settings-connected"))
    parser.add_argument("--serial", help="ADB device serial for account commands")
    parser.add_argument("--vmindex", type=int, help="Existing MuMu instance number")
    parser.add_argument("--close-apps", action="store_true",
                        help="active-play-profile only: close Google One and Google Pay if running first")
    args = parser.parse_args(argv)
    if args.command in ("play-account", "play-accounts", "play-accounts-existing") and not args.serial:
        parser.error("--serial is required for Play account lookup")
    settings_requires_serial = args.command == "android-account-settings"
    settings_has_serial = args.command == "android-account-settings-connected" and args.serial is not None
    if (settings_requires_serial or settings_has_serial) and not re.fullmatch(
            r"[A-Za-z0-9._:/-]{1,90}", args.serial or ""):
        parser.error("A valid --serial is required to open Android account settings")
    try:
        value = (resolve_value(args.command, args.serial, args.vmindex)
                 if args.command == "start-mumu"
                 else resolve_value(args.command, args.serial, close_apps=args.close_apps))
    except RuntimeUICaptureError:
        return 23
    except (Exception, SystemExit) as exc:
        if args.command == "start-mumu":
            try:
                from mumu_remote import MuMuError
                if isinstance(exc, MuMuError):
                    print("MUMU_RECOVERY:" + str(exc), file=sys.stderr)
                    return 1
            except ImportError:
                pass
        print("Runtime lookup failed ({0}); run python setup_env.py for ADB diagnostics.".format(
            type(exc).__name__), file=sys.stderr)
        return 1
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    print("RUNTIME_RESULT:" + encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
