"""ePlus PC-less CLI: read-only diagnostics for Android.

Runs from Termux (on-device, rooted) or Muse Cloud Linux. It only inspects
the environment, connected devices, and the local SKU catalog; it never
performs a checkout, never writes to the device, and never handles
credentials, tokens, cookies, or card details. Frida is optional and
modular: it is imported lazily only when its status is queried, and all
billing-path checks are unavailable without it.

On-device mode (``--on-device`` or ``EPLUS_ON_DEVICE=1``) runs on the
phone itself: device commands go through the local transport (root shell
via ``su -c``, ``cp`` instead of ``adb push``/``pull``, pseudo-serial
``local``) and no adb binary is required.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from eplus_transport import LOCAL_SERIAL, get_transport, on_device_mode

__version__ = "0.1.0"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_MISSING = 2

STATUS_OFFER_DETECTED = "OFFER_DETECTED"
STATUS_ELIGIBILITY_INDICATED = "ELIGIBILITY_INDICATED"
STATUS_CHECKOUT_AVAILABLE = "CHECKOUT_AVAILABLE"
STATUS_SUBSCRIPTION_CONFIRMED = "SUBSCRIPTION_CONFIRMED"

CATALOG_PATH = (
    Path(__file__).resolve().parent / "assets" / "catalog" / "sku_catalog.json"
)
MOCK_NOTE = "Offer metadata visible; eligibility not verified."
ELIGIBILITY_WARNING = "Offer visibility does not prove eligibility."
LIMITED_WARNING = (
    "Limited mode: root/Frida absent; billing-path checks unavailable."
)

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_EMAIL_FULL_RE = re.compile(r"([^@\s]+)@([^@\s]+)")
_COOKIE_RE = re.compile(r"(?i)\b[\w.-]*(?:cookie|session|auth|token)[\w.-]*=[^\s;\"']+")
_CARD_RE = re.compile(r"\b\d{13,19}\b")
# Token-like runs only: "/" is excluded from the charset and the match must
# not touch a "/" on either side, so filesystem paths such as
# /data/data/com.termux/files/usr/bin/adb (long, but split into short
# slash-separated segments) are never redacted. A standalone 32+ char
# token (e.g. a base64-ish secret) is still hidden. Tokens embedded in a
# key=value pair are also caught by _COOKIE_RE.
_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_\-+=/])[A-Za-z0-9_\-+=]{32,}(?![A-Za-z0-9_\-+=/])")
_PHONE_RE = re.compile(r"\+?\d[\d\s().-]*\d")
_PROP_RE = re.compile(r"^\[(.+?)\]: \[(.*)\]$")
_UID_RE = re.compile(r"uid=(\d+)")


def run_cmd(argv, timeout=30):
    """Run argv without a shell; return None if it cannot run or times out."""
    try:
        return subprocess.run(
            list(argv),
            shell=False,
            timeout=timeout,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None


def find_adb(adb_path=None):
    """Return the adb binary: explicit path, $ADB_PATH, then PATH lookup."""
    if adb_path:
        return adb_path
    env_path = os.environ.get("ADB_PATH")
    if env_path:
        return env_path
    return shutil.which("adb")


def parse_adb_devices(text):
    """Parse `adb devices` output; keep only lines in state "device"."""
    devices = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[1] != "device":
            continue
        devices.append({"serial": parts[0], "state": parts[1]})
    return devices


def parse_device_props(text):
    """Parse `adb shell getprop` output lines "[key]: [value]" into a dict."""
    props = {}
    for line in (text or "").splitlines():
        match = _PROP_RE.match(line.strip())
        if match:
            props[match.group(1)] = match.group(2)
    return props


def mask_email(value):
    """Mask an email like upstream tui_core: first 2 chars + ***@domain."""
    match = _EMAIL_FULL_RE.fullmatch((value or "").strip())
    if not match:
        return "Not detected"
    name, domain = match.groups()
    return f"{name[:2]}***@{domain}"


def _phone_replacement(match):
    """Redact a match only when it looks like a phone number."""
    chunk = match.group(0)
    if sum(char.isdigit() for char in chunk) < 7:
        return chunk
    if chunk.startswith("+") or " " in chunk or "(" in chunk:
        return "[phone hidden]"
    if chunk.isdigit():
        return "[phone hidden]"
    return chunk


def redact_text(text):
    """Redact accounts, phones, tokens, cookies, and cards from text."""
    if not text:
        return ""
    redacted = _EMAIL_RE.sub("[account hidden]", text)
    redacted = _COOKIE_RE.sub("[cookie hidden]", redacted)
    redacted = _CARD_RE.sub("[card hidden]", redacted)
    redacted = _TOKEN_RE.sub("[token hidden]", redacted)
    return _PHONE_RE.sub(_phone_replacement, redacted)


def load_sku_catalog(path=None):
    """Load the SKU catalog JSON; return {} when missing or unreadable."""
    catalog_path = Path(path) if path else CATALOG_PATH
    try:
        data = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def mock_offers(catalog):
    """Build mock offers from catalog products; [] for an empty catalog."""
    if not isinstance(catalog, dict):
        return []
    products = []
    pro_trials = catalog.get("pro_trials")
    if isinstance(pro_trials, dict):
        raw_products = pro_trials.get("products")
        if isinstance(raw_products, list):
            products.extend(str(item) for item in raw_products[:30])
    plan_a = catalog.get("plan_a")
    if isinstance(plan_a, dict):
        for key, value in plan_a.items():
            if key != "description" and isinstance(value, str):
                products.append(value)
    offers = []
    seen = set()
    for product in products:
        if not product or product in seen:
            continue
        seen.add(product)
        offers.append(
            {
                "product": product,
                "offer_id": product,
                "first_phase_micros": 0,
                "status": STATUS_OFFER_DETECTED,
                "note": MOCK_NOTE,
            }
        )
    return offers


def classify_offer(offer):
    """Classify an offer; never report a confirmed subscription."""
    if isinstance(offer, dict) and offer.get("eligibility_signal") is True:
        return STATUS_ELIGIBILITY_INDICATED
    return STATUS_OFFER_DETECTED


def _network_reachable():
    """Best-effort connectivity check; False on failure, never raises."""
    try:
        with socket.create_connection(("1.1.1.1", 53), timeout=3):
            return True
    except OSError:
        return False


def _detect_root_status(adb_path):
    """Return rooted/not_rooted from `adb shell id`; unknown without a device.

    On-device the local transport is used instead: the pseudo-device is
    checked first, then root via ``su -c id``.
    """
    if on_device_mode():
        transport = get_transport()
        devices = transport.devices()
        if LOCAL_SERIAL not in (devices.stdout or ""):
            return "unknown"
        result = transport.shell("id")
        match = _UID_RE.search(result.stdout or "")
        if not match:
            return "unknown"
        return "rooted" if match.group(1) == "0" else "not_rooted"
    if not adb_path:
        return "unknown"
    devices_result = run_cmd([adb_path, "devices"], timeout=10)
    if devices_result is None:
        return "unknown"
    if not parse_adb_devices(devices_result.stdout or ""):
        return "unknown"
    result = run_cmd([adb_path, "shell", "id"], timeout=10)
    if result is None:
        return "unknown"
    match = _UID_RE.search(result.stdout or "")
    if not match:
        return "unknown"
    return "rooted" if match.group(1) == "0" else "not_rooted"


def _termux_android_flags():
    """Return (is_termux, is_android) from the environment only."""
    prefix = os.environ.get("PREFIX", "")
    is_termux = prefix.startswith("/data/data/com.termux") or bool(
        os.environ.get("TERMUX_VERSION")
    )
    is_android = (
        is_termux
        or "ANDROID_ROOT" in os.environ
        or os.path.exists("/system/build.prop")
    )
    return is_termux, is_android


def frida_status():
    """Report Frida availability; imports frida lazily, never at module load."""
    try:
        import frida
    except Exception:
        return {
            "available": False,
            "version": None,
            "note": "Frida not installed; billing-path checks unavailable.",
        }
    version = getattr(frida, "__version__", None)
    return {
        "available": True,
        "version": str(version) if version else None,
        "note": "Frida available (optional module).",
    }


def detect_environment():
    """Detect the host/device environment without writing anything."""
    is_termux, is_android = _termux_android_flags()
    if on_device_mode():
        frida = frida_status()
        env = {
            "python_version": platform.python_version(),
            "platform": sys.platform,
            "machine": platform.machine(),
            "is_termux": is_termux,
            "is_android": is_android,
            # No adb binary is used on-device; this labels the transport.
            "adb_path": "local (on-device transport)",
            "adb_found": True,
            "frida_available": frida["available"],
            "frida_version": frida["version"],
            "network_reachable": _network_reachable(),
            "root_status": "unknown",
        }
        env["root_status"] = _detect_root_status(None)
        return env
    adb_path = find_adb()
    frida = frida_status()
    env = {
        "python_version": platform.python_version(),
        "platform": sys.platform,
        "machine": platform.machine(),
        "is_termux": is_termux,
        "is_android": is_android,
        "adb_path": adb_path,
        "adb_found": adb_path is not None,
        "frida_available": frida["available"],
        "frida_version": frida["version"],
        "network_reachable": _network_reachable(),
        "root_status": "unknown",
    }
    env["root_status"] = _detect_root_status(adb_path)
    return env


def build_report(env, devices, offers, mode):
    """Build a redacted report dict from environment, devices, and offers."""
    redacted_env = {}
    for key, value in (env or {}).items():
        # adb_path is a local filesystem path (e.g. a Termux path), not a
        # secret; redacting it would hide useful diagnostics, so copy it
        # through unchanged.
        if key == "adb_path":
            redacted_env[key] = value
            continue
        redacted_env[key] = redact_text(value) if isinstance(value, str) else value
    clean_devices = []
    for device in devices or []:
        entry = dict(device) if isinstance(device, dict) else {}
        if isinstance(entry.get("serial"), str):
            entry["serial"] = redact_text(entry["serial"])
        clean_devices.append(entry)
    clean_offers = []
    status_summary = {}
    for offer in offers or []:
        if not isinstance(offer, dict):
            offer = {}
        status = offer.get("status") or classify_offer(offer)
        clean_offers.append(
            {
                "product": offer.get("product"),
                "offer_id": offer.get("offer_id"),
                "first_phase_micros": offer.get("first_phase_micros", 0),
                "status": status,
                "note": offer.get("note"),
            }
        )
        status_summary[status] = status_summary.get(status, 0) + 1
    warnings = [ELIGIBILITY_WARNING]
    env = env or {}
    if not env.get("frida_available") or env.get("root_status") != "rooted":
        warnings.append(LIMITED_WARNING)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "environment": redacted_env,
        "devices": clean_devices,
        "offers": clean_offers,
        "status_summary": status_summary,
        "warnings": warnings,
    }


def _print_report(report, fmt):
    """Print a report as text (default) or JSON."""
    if fmt == "json":
        print(json.dumps(report, indent=2))
        return
    env = report["environment"]
    print("ePlus PC-less report (read-only)")
    print(f"Generated: {report['generated_at']}")
    print(f"Mode: {report['mode']}")
    print(
        f"Python: {env.get('python_version')} "
        f"({env.get('platform')}/{env.get('machine')})"
    )
    print(f"Termux: {env.get('is_termux')}  Android: {env.get('is_android')}")
    print(f"ADB: {env.get('adb_path') or 'not found'}  Root: {env.get('root_status')}")
    frida_text = "available" if env.get("frida_available") else "not available"
    print(f"Frida: {frida_text}")
    print(f"Network reachable: {env.get('network_reachable')}")
    if report["devices"]:
        print("Devices:")
        for device in report["devices"]:
            print(f"  - {device.get('serial')} ({device.get('state')})")
    else:
        print("Devices: none")
    if report["offers"]:
        print("Offers:")
        for offer in report["offers"]:
            print(f"  - {offer.get('product')} [{offer.get('status')}]")
    else:
        print("Offers: none")
    if report["status_summary"]:
        counts = ", ".join(
            f"{key}: {value}"
            for key, value in sorted(report["status_summary"].items())
        )
        print(f"Status summary: {counts}")
    for warning in report["warnings"]:
        print(f"Warning: {warning}")


def _post_bridge(report, args):
    """Post the report to the bridge if configured; failures are warnings."""
    url = args.bridge_url or os.environ.get("EPLUS_BRIDGE_URL")
    if not url:
        return
    try:
        client = importlib.import_module("bridge.client")
        post_report = client.post_report
    except (ImportError, AttributeError) as exc:
        print(f"Bridge unavailable, report not posted: {exc}", file=sys.stderr)
        return
    token = os.environ.get("EPLUS_BRIDGE_TOKEN") or None
    attempts = (
        lambda: post_report(url, report, token),
        lambda: post_report(url, report),
        lambda: post_report(report, url),
        lambda: post_report(report),
    )
    last_error = None
    for attempt in attempts:
        try:
            attempt()
            return
        except TypeError as exc:
            last_error = exc
        except Exception as exc:
            print(f"Bridge post failed (warning only): {exc}", file=sys.stderr)
            return
    print(f"Bridge post failed (warning only): {last_error}", file=sys.stderr)


def _run_mock(args):
    """Mock mode: catalog offers only, never touches adb or the network."""
    is_termux, is_android = _termux_android_flags()
    env = {
        "python_version": platform.python_version(),
        "platform": sys.platform,
        "machine": platform.machine(),
        "is_termux": is_termux,
        "is_android": is_android,
        "adb_path": None,
        "adb_found": False,
        "frida_available": False,
        "frida_version": None,
        "network_reachable": False,
        "root_status": "unknown",
    }
    catalog = load_sku_catalog(args.sku_catalog)
    offers = mock_offers(catalog)
    report = build_report(env, [], offers, "mock")
    _print_report(report, args.format)
    return EXIT_OK


def _run_dry_run(args):
    """Dry-run mode: print the commands that would run, run nothing."""
    if on_device_mode():
        print("Would use device: local (on-device transport)")
        print("Would run: su -c 'id'")
        print("Would run: su -c 'getprop'")
        catalog_path = args.sku_catalog or str(CATALOG_PATH)
        print(f"Would load SKU catalog: {catalog_path}")
        return EXIT_OK
    adb = find_adb(args.adb_path) or "adb"
    serial = args.device or "<serial>"
    commands = [
        [adb, "devices"],
        [adb, "-s", serial, "shell", "getprop"],
    ]
    for command in commands:
        print("Would run: " + " ".join(command))
    catalog_path = args.sku_catalog or str(CATALOG_PATH)
    print(f"Would load SKU catalog: {catalog_path}")
    return EXIT_OK


def _run_real_on_device(args):
    """Real mode on-device: read-only diagnostics via the local transport."""
    transport = get_transport()
    env = detect_environment()
    env["root_status"] = _detect_root_status(None)
    devices_result = transport.devices()
    devices = parse_adb_devices(devices_result.stdout or "")
    if not devices:
        print("No Android device detected (on-device transport).", file=sys.stderr)
        return EXIT_MISSING
    serial = args.device or devices[0]["serial"]
    if serial != LOCAL_SERIAL:
        print(f"On-device mode: only the local device ({LOCAL_SERIAL}) is available.",
              file=sys.stderr)
        return EXIT_MISSING
    prop_count = 0
    props_result = transport.shell("getprop")
    if props_result is not None:
        prop_count = len(parse_device_props(props_result.stdout or ""))
    catalog = load_sku_catalog(args.sku_catalog)
    # Read-only diagnostics only: no live offer query is performed here.
    offers = []
    report = build_report(env, devices, offers, "real")
    _post_bridge(report, args)
    _print_report(report, args.format)
    if args.format == "text":
        catalog_products = 0
        pro_trials = catalog.get("pro_trials") if isinstance(catalog, dict) else None
        if isinstance(pro_trials, dict) and isinstance(
            pro_trials.get("products"), list
        ):
            catalog_products = len(pro_trials["products"])
        print(f"SKU catalog products: {catalog_products}")
        print(f"Device properties read: {prop_count}")
    return EXIT_OK


def _run_real(args):
    """Real mode: read-only adb diagnostics, then print the report."""
    if on_device_mode():
        return _run_real_on_device(args)
    adb = find_adb(args.adb_path)
    if not adb:
        print("adb not found. Install Android platform tools first:", file=sys.stderr)
        print("  Termux: pkg install -y android-tools", file=sys.stderr)
        print("  Then enable Wireless debugging (Settings > Developer options),",
              file=sys.stderr)
        print("  pair with: adb pair <ip>:<port>", file=sys.stderr)
        print("  and connect with: adb connect <ip>:<port>", file=sys.stderr)
        return EXIT_MISSING
    env = detect_environment()
    env["adb_path"] = adb
    env["adb_found"] = True
    env["root_status"] = _detect_root_status(adb)
    devices_result = run_cmd([adb, "devices"], timeout=args.timeout)
    if devices_result is None:
        print("Failed to run 'adb devices'.", file=sys.stderr)
        return EXIT_MISSING
    devices = parse_adb_devices(devices_result.stdout or "")
    if not devices:
        print("No Android device detected.", file=sys.stderr)
        print("Enable Wireless debugging (Settings > Developer options), then:",
              file=sys.stderr)
        print("  adb pair <ip>:<port>", file=sys.stderr)
        print("  adb connect <ip>:<port>", file=sys.stderr)
        return EXIT_MISSING
    serial = args.device or devices[0]["serial"]
    prop_count = 0
    props_result = run_cmd(
        [adb, "-s", serial, "shell", "getprop"], timeout=args.timeout
    )
    if props_result is not None:
        prop_count = len(parse_device_props(props_result.stdout or ""))
    catalog = load_sku_catalog(args.sku_catalog)
    # Read-only diagnostics only: no live offer query is performed here.
    offers = []
    report = build_report(env, devices, offers, "real")
    _post_bridge(report, args)
    _print_report(report, args.format)
    if args.format == "text":
        catalog_products = 0
        pro_trials = catalog.get("pro_trials") if isinstance(catalog, dict) else None
        if isinstance(pro_trials, dict) and isinstance(
            pro_trials.get("products"), list
        ):
            catalog_products = len(pro_trials["products"])
        print(f"SKU catalog products: {catalog_products}")
        print(f"Device properties read: {prop_count}")
    return EXIT_OK


def _build_parser():
    """Build the argument parser for the CLI."""
    parser = argparse.ArgumentParser(
        prog="eplus",
        description="Read-only ePlus diagnostics for Android (PC via ADB, or on-device with --on-device).",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        default=True,
        help="Safe read-only mode (default; always on).",
    )
    parser.add_argument(
        "--on-device",
        action="store_true",
        help="Run on the phone itself: use the local transport (root shell, "
             "pseudo-serial 'local') instead of ADB. Same as EPLUS_ON_DEVICE=1.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the commands that would run, without running them.",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Use mock catalog offers; never touch adb or the network.",
    )
    parser.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="Report format (default: text).",
    )
    parser.add_argument(
        "--adb-path",
        default=None,
        help="Path to the adb binary (overrides $ADB_PATH).",
    )
    parser.add_argument(
        "--device",
        default=None,
        help="Device serial to inspect (default: first connected device).",
    )
    parser.add_argument(
        "--sku-catalog",
        default=None,
        help="Path to sku_catalog.json.",
    )
    parser.add_argument(
        "--bridge-url",
        default=None,
        help="Bridge URL to post the report to (failures are warnings only).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=30,
        help="Command timeout in seconds (default: 30).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"eplus {__version__}",
    )
    return parser


def main(argv=None):
    """Entry point: parse arguments and run the requested mode."""
    args = _build_parser().parse_args(argv)
    if args.on_device:
        # The flag selects on-device mode for this process (and everything
        # it calls), exactly like setting EPLUS_ON_DEVICE=1.
        os.environ["EPLUS_ON_DEVICE"] = "1"
    try:
        if args.mock:
            return _run_mock(args)
        if args.dry_run:
            return _run_dry_run(args)
        return _run_real(args)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
