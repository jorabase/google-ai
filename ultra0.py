#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Google AI subscription offer inspection and Android diagnostic CLI.

Usage:
        python ultra0.py --check
        python ultra0.py --list --serial SERIAL
        python ultra0.py --catalog-only --serial SERIAL

Requirements:
        - A rooted Android device/emulator with ADB debugging
        - Google Play Store and Google One with the intended account
        - Python 3 and a compatible Frida client and server

Legacy checkout has been retired. This CLI provides diagnostics only.
Offer metadata does not prove eligibility or subscription activation.
"""
import argparse, base64, hashlib, hmac, json, os, re, socket, struct, subprocess, sys, threading, time
import shlex
from pathlib import Path
import tempfile
from uuid import uuid4
from xml.etree import ElementTree

# Product and offer IDs live in assets/catalog/sku_catalog.json. An invalid
# catalog raises at import time so no query or checkout can start.
from sku_catalog import CATALOG as SKUS

# Device transport: AdbTransport on a PC host, LocalTransport (root shell +
# cp, pseudo-serial "local") when EPLUS_ON_DEVICE=1. All device calls in
# this module go through it; see eplus_transport.py.
from eplus_transport import LOCAL_SERIAL, get_transport, on_device_mode

# Standalone launches may use a Windows legacy console code page that cannot
# encode status symbols. Preserve the console's encoding, but escape unsupported
# characters rather than aborting ADB/device checks with UnicodeEncodeError.
# The PowerShell launcher separately forces UTF-8 for its piped Python children.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(errors="backslashreplace")

# Manual confirmation gate for an unfamiliar Android verification screen.
HUMAN_EVENT = threading.Event()
WAITING = {"on": False, "msg": ""}


def wait_human(msg: str, timeout: int = 600) -> bool:
    """Wait for explicit Enter/approval; never assume success on timeout.

    Windows select.select() cannot poll regular console/pipe stdin, while the
    Textual "Completed action on Android" button writes a newline to the pipe.
    Reading on a daemon thread supports both Windows and other platforms.
    """
    WAITING["on"] = True
    WAITING["msg"] = msg
    HUMAN_EVENT.clear()
    received = threading.Event()
    closed = threading.Event()

    def _read_confirmation():
        try:
            value = sys.stdin.readline()
            if value:
                received.set()
            else:
                closed.set()
        except (OSError, ValueError, UnicodeError):
            closed.set()

    print(f"\n⏸  Action required: {msg}", flush=True)
    print("   Press Enter to continue after completing the step on Android.", flush=True)
    reader = threading.Thread(target=_read_confirmation, daemon=True)
    reader.start()
    deadline = time.monotonic() + max(0, timeout)
    approved = False
    try:
        while time.monotonic() < deadline:
            if HUMAN_EVENT.is_set() or received.is_set():
                approved = True
                break
            if closed.is_set():
                break
            time.sleep(0.1)
    finally:
        WAITING["on"] = False
        WAITING["msg"] = ""
    if approved:
        print("▶  Manual confirmation received; continuing", flush=True)
    else:
        warn("Manual verification was not confirmed before timeout/EOF; stopping this operation")
    return approved

# ---------- Constants ----------
PKG = "com.google.android.apps.subscriptions.red"   # Google One
VENDING = "com.android.vending"                     # Google Play Store
GMS = "com.google.android.gms"
PRODUCT = "g1.play.20tb"                            # Ultra 5x / 20TB
OFFER = "eft-12month"                               # Historical promotional offer ID
MODULE_REMOTE = "/data/local/tmp/module_521.apk"
# Host-staged billing-module markers (PC-less Step 5). The host staging
# script (scripts/stage-module-host.sh, run in Termux with real su) writes
# one marker per module under <repo>/.staged/ recording name/size/sha256.
# The repo dir in Termux home is shared with the proot guest, so this is
# the only trustworthy on-device presence signal: a guest-side
# `test -f /data/local/tmp/...` cannot see the host file at all.
HOST_STAGED_DIRNAME = ".staged"
HOST_STAGE_HELP = (
    "Billing module not staged on the Android host. Inside proot the push "
    "cannot reach /data/local/tmp (proot fake root; guest /data is not the "
    "host /data). In Termux (outside proot) run: "
    "sh ./scripts/stage-module-host.sh — then re-run."
)
FRIDA_REMOTE = "/data/local/tmp/frida-server"
FRIDA_REQUIRED = "17.31.0"
FRIDA_PORT = 27042  # frida-server listens on localhost only, on-device and on PC.
# Shell-level guard (seconds) for Android commands that can block forever
# on a stuck system service (uiautomator dump, am force-stop). The Python
# subprocess timeout alone cannot bound them on-device: killing `su`
# leaves the hung grandchild holding the stdout/stderr pipes, so
# subprocess.run() waits for EOF forever — and Ctrl-C cannot cancel it
# either, because the wait is inside communicate(). The Android `timeout`
# utility kills the hung command itself and exits 124, so the shell call
# always returns promptly. Absolute paths: the proot guest's PATH has no
# /system/bin, and android_cmd() only rewrites the first word of a
# segment, so a bare `timeout 10 uiautomator ...` would fail with 127
# instead of running.
ANDROID_CMD_TIMEOUT_S = 10
REPORT_DIR = Path("ultra0-report")

def report_filename(email: str) -> str:
    """Use the complete account identity without leaking it into filenames.

    The original local-part-only name overwrote reports for accounts at
    different domains (e.g. alice@gmail.com and alice@yahoo.com).
    """
    normalized = email.strip().lower()
    if normalized == "current@device":
        return "current.json"  # Stable identifier for read-only offer listing.
    return "account-" + hashlib.sha256(normalized.encode("utf-8")).hexdigest() + ".json"


ADB_CANDIDATES = [
    os.environ.get("ADB_PATH", ""),
    # Windows / MuMu
    r"C:\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe",
    r"C:\Program Files\Netease\MuMuPlayerGlobal-12.0\shell\adb.exe",
    r"C:\Program Files\Netease\MuMu\emulator\nemu\vmonitor\bin\adb_server.exe",
    r"C:\Program Files\Netease\MuMu\nx_main\adb.exe",
    r"C:\Program Files (x86)\Netease\MuMuPlayer-12.0\shell\adb.exe",
    "adb.exe", "adb",
    # macOS / Linux
    os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
    "/opt/homebrew/bin/adb", "/usr/local/bin/adb", "/usr/bin/adb",
]


# ---------- Device helpers (routed through the transport) ----------
def find_adb() -> str | None:
    """Return the adb binary, or None in on-device mode (no adb is used)."""
    if on_device_mode():
        return None
    for c in ADB_CANDIDATES:
        if not c:
            continue
        if c in ("adb", "adb.exe") or Path(c).exists():
            try:
                subprocess.run([c, "version"], capture_output=True, timeout=5)
                return c
            except Exception:
                continue
    sys.exit("❌ ADB not found. Install Android SDK platform-tools and add adb to PATH.")


ADB = None
SERIAL = None


def sh(*args, timeout=60, check=False, binary=False, include_stderr=False):
    """Run a device command through the transport and return its stdout.

    ``shell <cmd>`` goes through ``transport.shell()``; ``push``/``pull``
    through the transport's file copy; every other adb subcommand is passed
    (with the ``-s <serial>`` prefix, when a serial is set) to
    ``transport.run()``. PC behaviour is unchanged; on-device the same calls
    run as root via ``su -c`` / ``cp`` with the pseudo-serial ``local``.
    """
    transport = get_transport(ADB, SERIAL)
    if args and args[0] == "shell":
        result = transport.shell(" ".join(args[1:]), timeout=timeout)
    elif args and args[0] == "push":
        result = transport.push(args[1], args[2], timeout=timeout)
    elif args and args[0] == "pull":
        result = transport.pull(args[1], args[2], timeout=timeout)
    else:
        argv = ((["-s", SERIAL] if SERIAL else []) + list(args))
        result = transport.run(argv, timeout=timeout)
    if check and result.returncode != 0:
        raise RuntimeError((result.stderr or "")[:300])
    output = (result.stdout or "") + "\n" + (result.stderr or "") if include_stderr else (result.stdout or "")
    return output.encode("utf-8", "ignore") if binary else output.strip()


def note(msg):
    print(f"   {msg}", flush=True)


def step(msg):
    print(f"\n▶ {msg}", flush=True)


def ok(msg):
    print(f"   ✅ {msg}", flush=True)


def warn(msg):
    print(f"   ⚠️  {msg}", flush=True)


def _force_stop(package: str) -> None:
    """Best-effort `am force-stop`: a failed stop must not abort the scan.

    `am force-stop` exits non-zero when the package is not running, or
    when the shell (su on-device, adb on PC) reports the kill oddly.
    Either way the launch + PID/UI check that follows is the real verdict,
    so warn with the underlying error and continue. Account verification
    stays strict: a genuinely unreadable account still fails afterwards.
    """
    try:
        sh("shell", f"/system/bin/timeout {ANDROID_CMD_TIMEOUT_S} "
                    f"/system/bin/am force-stop {package}",
           timeout=15, check=True)
    except RuntimeError as exc:
        warn(f"Could not force-stop {package} ({str(exc) or 'no details'}); continuing.")


# ---------- Device selection ----------
def pick_device(preferred=None):
    """Select exactly one online Android device; respect an explicit --serial.

    On-device the phone itself is the only device: the pseudo-serial
    ``local`` is selected and no ADB probing happens.
    """
    global SERIAL
    if on_device_mode():
        if preferred and preferred != LOCAL_SERIAL:
            sys.exit(f"❌ On-device mode: only the local device ({LOCAL_SERIAL}) is available, not {preferred}.")
        SERIAL = LOCAL_SERIAL
        ok(f"Connected Android device: {SERIAL} (on-device, no ADB)")
        return
    out = sh("devices")
    lines = [l for l in out.splitlines()[1:] if "\tdevice" in l]
    if not lines:
        # When no device is online, probe common emulator ADB ports.
        for port in ("16384", "7555", "16416", "62001", "21503"):
            try:
                sh("connect", f"127.0.0.1:{port}", timeout=10)
            except Exception:
                pass
            out = sh("devices")
            lines = [l for l in out.splitlines()[1:] if "\tdevice" in l]
            if lines:
                note(f"Connected to emulator at 127.0.0.1:{port}")
                break
    if not lines:
        sys.exit("❌ No Android device detected. Start MuMu, enable ADB debugging, or configure ADB_PATH.")
    online = [l.split("\t")[0] for l in lines]
    if preferred and preferred not in online:
        sys.exit(f"❌ ADB device {preferred} is not online. Available: {', '.join(online)}")
    if not preferred and len(online) != 1:
        from device_selector import auto_select_device
        selected = auto_select_device(ADB, serials=online)
        if not selected:
            sys.exit(f"❌ Multiple distinct Android devices: {', '.join(online)}. "
                     "Use --serial to select one.")
        note(f"Auto-selected Android device: {selected}")
        SERIAL = selected
    else:
        SERIAL = preferred or online[0]
    ok(f"Connected ADB device: {SERIAL}")


def ensure_root():
    def _id():
        try:
            return sh("shell", "id", timeout=15)
        except Exception:
            return ""

    uid = _id()
    if "uid=0" not in uid:
        if on_device_mode():
            # No `adb root` on-device: go straight to `su -c id`.
            try:
                uid = sh("shell", "su -c id", timeout=15)
            except Exception:
                uid = ""
        else:
            # Some emulators support adb root without needing su.
            try:
                sh("root", timeout=20)
                time.sleep(2)
                uid = _id()
                if "uid=0" in uid:
                    note("Successfully enabled adb root")
            except Exception:
                pass
            if "uid=0" not in uid:
                try:
                    uid = sh("shell", "su -c id", timeout=15)
                except Exception:
                    uid = ""
    if "uid=0" not in uid:
        sys.exit("❌ Root is unavailable. Enable root in MuMu settings and restart, or run adb root manually.")


def ensure_frida_client():
    """Pin Frida 17.31.0 for the original Java bridge-based script.

    On-device the installed client is never reinstalled or downgraded: the
    phone already runs frida 17.31.0 in proot Ubuntu, and a pip reinstall
    could replace it with a build that no longer matches the running
    frida-server. A mismatch fails closed with a manual-fix message.
    On a PC the previous behaviour is kept (pip-install the pin and restart
    so the matching server can be started below).
    """
    from importlib.metadata import PackageNotFoundError, version
    try:
        installed = version("frida")
    except PackageNotFoundError:
        installed = "not installed"
    if installed == FRIDA_REQUIRED:
        return
    if on_device_mode():
        raise RuntimeError(
            f"On-device Frida client is {installed}; expected {FRIDA_REQUIRED}. "
            "The toolkit never reinstalls Frida on-device. Install the matching "
            f"client in proot Ubuntu yourself and retry: "
            f"python3 -m pip install frida=={FRIDA_REQUIRED}")
    if os.environ.get("ULTRA0_FRIDA_REPAIR_ATTEMPTED") == "1":
        raise RuntimeError(f"Host Frida is {installed}; expected {FRIDA_REQUIRED}. "
                           f"Manual fix: {sys.executable} -m pip install frida=={FRIDA_REQUIRED}")
    warn(f"Host Frida {installed} is incompatible with the original Java script; installing {FRIDA_REQUIRED}...")
    try:
        result = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
                                 "--no-cache-dir", f"frida=={FRIDA_REQUIRED}"],
                                capture_output=True, text=True, errors="replace", timeout=240)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Unable to install Frida {FRIDA_REQUIRED}: {exc}") from exc
    if result.returncode:
        msgs = (result.stderr or result.stdout).strip().splitlines()
        raise RuntimeError(f"Frida installation failed: {(msgs[-1] if msgs else 'pip failed')[:240]}")
    note("Frida Python updated; restarting script with the same arguments...")
    os.environ["ULTRA0_FRIDA_REPAIR_ATTEMPTED"] = "1"
    os.environ["ULTRA0_FRIDA_RESTART_SERVER"] = "1"
    os.execv(sys.executable, [sys.executable, *sys.argv])


def _frida_server_reachable(port: int) -> bool:
    """True when something answers a TCP connect on 127.0.0.1:port."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3):
            return True
    except OSError:
        return False


def ensure_frida_server():
    """Reuse the running frida-server; never kill or replace it on-device.

    On-device (EPLUS_ON_DEVICE=1) the phone already runs frida-server
    17.31.0 on 127.0.0.1:27042. This only checks that it answers there and
    leaves it untouched. If it is not listening, fail closed: the user
    starts frida-server 17.31.0 manually on the phone (as root) and retries.
    Nothing is downloaded, pushed, killed, or restarted on-device.

    On a PC the previous behaviour is kept: a mismatched or missing server
    on the ADB device is replaced with the matching 17.31.0 build and
    started, because the emulator's server is disposable there.
    """
    ensure_frida_client()
    if on_device_mode():
        if _frida_server_reachable(FRIDA_PORT):
            ok(f"frida-server is reachable on 127.0.0.1:{FRIDA_PORT} (on-device; left untouched)")
            return
        raise RuntimeError(
            f"frida-server is not reachable on 127.0.0.1:{FRIDA_PORT} on-device. "
            "Start frida-server 17.31.0 manually on the phone (as root) and retry; "
            "the toolkit never starts, kills, or replaces it on-device.")
    running = sh("shell", "pidof frida-server || true").strip()
    try:
        deployed_version = sh("shell", f"{FRIDA_REMOTE} --version 2>/dev/null", timeout=12).strip()
    except subprocess.TimeoutExpired:
        deployed_version = ""
    must_restart = os.environ.pop("ULTRA0_FRIDA_RESTART_SERVER", "") == "1"
    if running and deployed_version == FRIDA_REQUIRED and not must_restart:
        ok(f"frida-server {FRIDA_REQUIRED} is running")
        return
    if running:
        warn(f"Restarting frida-server (device version: {deployed_version or 'unknown'})")
        for pid in running.split():
            if pid.isdigit():
                sh("shell", f"kill {pid}")
        time.sleep(1)
        remaining = sh("shell", "pidof frida-server || true").strip()
        if remaining:
            for pid in remaining.split():
                if pid.isdigit():
                    sh("shell", f"su -c 'kill {pid}'")
            time.sleep(1)
        if sh("shell", "pidof frida-server || true").strip():
            raise RuntimeError("Cannot stop old Frida server; restart MuMu and retry")
    if deployed_version != FRIDA_REQUIRED:
        abi = sh("shell", "getprop ro.product.cpu.abi").strip()
        arch = {"arm64-v8a": "arm64", "armeabi-v7a": "arm", "armeabi": "arm",
                "x86_64": "x86_64", "x86": "x86"}.get(abi)
        if not arch:
            raise RuntimeError(f"Unsupported device ABI: {abi}")
        import urllib.request, lzma
        url = (f"https://github.com/frida/frida/releases/download/{FRIDA_REQUIRED}/"
               f"frida-server-{FRIDA_REQUIRED}-android-{arch}.xz")
        archive = Path(tempfile.gettempdir()) / f"frida-server-{FRIDA_REQUIRED}-{arch}.xz"
        extracted = Path(tempfile.gettempdir()) / f"frida-server-{FRIDA_REQUIRED}-{arch}"
        note(f"Downloading official matching Frida server: {url}")
        with urllib.request.urlopen(url, timeout=120) as response, open(archive, "wb") as output:
            output.write(response.read())
        with lzma.open(archive, "rb") as source, open(extracted, "wb") as output:
            output.write(source.read())
        sh("push", str(extracted), FRIDA_REMOTE, timeout=180, check=True)
        sh("shell", f"chmod 755 {FRIDA_REMOTE}", check=True)
    if "uid=0" in sh("shell", "id"):
        sh("shell", f"nohup {FRIDA_REMOTE} -D >/dev/null 2>&1 &", timeout=15)
    else:
        sh("shell", f"su -c 'nohup {FRIDA_REMOTE} -D >/dev/null 2>&1 &'", timeout=15)
    for _ in range(20):
        time.sleep(0.5)
        if sh("shell", "pidof frida-server || true").strip():
            ok(f"frida-server {FRIDA_REQUIRED} started")
            return
    raise RuntimeError(f"frida-server {FRIDA_REQUIRED} could not start")


def dismiss_play_account_dialog_on_mac() -> bool:
    """Only dismiss an explicitly identified Play Store account dialog.

    A failed capture or ambiguous UI must not cause a global BACK event.
    The caller can still bring Play Store forward using its explicit launcher.
    """
    try:
        xml = _capture_ui_once()
        root = ElementTree.fromstring(xml)
    except (UICaptureError, OSError, subprocess.SubprocessError, ElementTree.ParseError):
        return False
    if root.tag != "hierarchy":
        return False
    # A dialog class alone is insufficient: it may be a purchase or security
    # prompt. Require a Play Store-owned dialog with an explicit account-menu
    # close affordance, and refuse mixed-package or ambiguous hierarchies.
    packages = {node.get("package") for node in root.iter("node") if node.get("package")}
    if packages != {VENDING}:
        return False
    for dialog in root.iter("node"):
        if dialog.get("package") != VENDING or dialog.get("class") != "android.app.Dialog":
            continue
        for node in dialog.iter("node"):
            if (node.get("package") == VENDING
                    and node.get("content-desc", "").casefold() == "close account menu"
                    and node.get("enabled") == "true" and node.get("clickable") == "true"):
                sh("shell", "input keyevent 4", timeout=10)
                return True
    return False


def ensure_vending(*, retry_startup: bool = False, restart: bool = False) -> bool:
    """Google Play Store must be running for BillingClient queries to complete."""
    if sh("shell", f"pidof {VENDING}"):
        if not restart:
            ok("Google Play Store process is running")
            return True
        note("Refreshing Google Play Store before checking offers.")
        if sys.platform == "darwin":
            # MuMu Pro on macOS strands the Play Store splash when the app is
            # force-stopped just before launch. Only dismiss a known account dialog.
            dismiss_play_account_dialog_on_mac()
        else:
            _force_stop(VENDING)
    else:
        warn("Google Play Store is not running; attempting to start it...")
    for attempt in range(2 if retry_startup else 1):
        if attempt:
            warn("Google Play Store did not start during the offer check; restarting it once.")
            if sys.platform != "darwin":
                sh("shell", f"/system/bin/timeout {ANDROID_CMD_TIMEOUT_S} "
                            f"/system/bin/am force-stop {VENDING}", timeout=15)
        try:
            sh("shell", f"monkey -p {VENDING} -c android.intent.category.LAUNCHER 1", timeout=30)
        except subprocess.TimeoutExpired:
            if not retry_startup:
                raise
            warn("Google Play Store launch command timed out; checking whether it started.")
        for _ in range(20):
            time.sleep(1)
            if sh("shell", f"pidof {VENDING}"):
                ok("Google Play Store started")
                time.sleep(2)
                return True
    warn("Google Play Store did not start. Open it manually or restart the emulator.")
    return False


def _staged_dir():
    """Directory holding host-staged module markers (overridable for tests)."""
    override = os.environ.get("EPLUS_STAGED_DIR")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent / HOST_STAGED_DIRNAME


def _host_staged_marker(remote_path):
    """Parse the host-staged marker for ``remote_path``; None if absent."""
    marker = _staged_dir() / (Path(remote_path).name + ".staged")
    try:
        text = marker.read_text(encoding="utf-8")
    except OSError:
        return None
    data = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            data[key.strip()] = value.strip()
    if data.get("name") != Path(remote_path).name:
        return None
    return data


def _module_host_staged(remote_path, local_source=None):
    """True when the module was staged onto the Android host.

    Trusts, in order: the EPLUS_MODULES_STAGED=1 flag set by run-termux.sh
    after successful staging, then the marker file written by
    scripts/stage-module-host.sh. When the local source is available its
    size/sha256 are compared against the marker; a mismatch means "not
    staged", so the push is attempted (and fails with the precise error).
    """
    if os.environ.get("EPLUS_MODULES_STAGED") == "1":
        return True
    marker = _host_staged_marker(remote_path)
    if marker is None:
        return False
    try:
        if local_source is None:
            blob = base64.b64decode(MODULE_B64)
        else:
            blob = Path(local_source).read_bytes()
    except Exception:
        return True
    if marker.get("sha256") and marker["sha256"] != hashlib.sha256(blob).hexdigest():
        return False
    if marker.get("size") and marker["size"] != str(len(blob)):
        return False
    return True


def ensure_module_apk(local_source=None, remote_path=MODULE_REMOTE):
    """Install the module and normalize permissions even on existing copies."""
    try:
        if on_device_mode() and _module_host_staged(remote_path, local_source):
            # Already on the host at remote_path with mode 644 (the host
            # script set it). Skip the push and the guest-side chmod: the
            # guest cannot see /data/local/tmp on the host at all.
            ok("Billing module already staged on the Android host")
            return
        path = shlex.quote(remote_path)
        # Reject links (including dangling ones) and non-regular files before
        # any push or permission change. Do not remove an unexpected path.
        state = sh("shell",
                   f"if [ -L {path} ]; then echo invalid; "
                   f"elif [ -f {path} ]; then echo present; "
                   f"elif [ -e {path} ]; then echo invalid; "
                   "else echo missing; fi", timeout=15, check=True).strip()
        if state not in ("present", "missing"):
            raise RuntimeError("Unexpected billing module file type")
        existing = state == "present"
        if not existing:
            note("Pushing billing module to Android (one-time setup)...")
            if local_source is None:
                with tempfile.TemporaryDirectory(prefix="eplus-module-") as directory:
                    tmp = Path(directory) / "module_521.apk"
                    tmp.write_bytes(base64.b64decode(MODULE_B64))
                    sh("push", str(tmp), remote_path, timeout=120, check=True)
            else:
                sh("push", str(local_source), remote_path, timeout=120, check=True)
        # The app loading the module must not have write access to it.
        # Repeat the file-type guard in both shell contexts, including after
        # a fresh push and before the privileged fallback.
        command = f"test ! -L {path} && test -f {path} && chmod 644 {path} && echo ok"
        try:
            changed = sh("shell", command, timeout=15, check=True).strip() == "ok"
        except RuntimeError:
            changed = False
        if not changed:
            # Some authorized rooted devices use a non-root ADB shell.
            changed = sh("shell", "su -c " + shlex.quote(command),
                         timeout=15, check=True).strip() == "ok"
        if not changed:
            raise RuntimeError("Permission change not confirmed")
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        print("EPLUS_ISSUE:billing_module_setup_failed", flush=True)
        if on_device_mode():
            warn(HOST_STAGE_HELP)
        else:
            warn("Billing module setup failed. Check authorized Android access and file permissions.")
        raise RuntimeError("Billing module setup failed") from None
    ok("Billing module is already installed" if existing else "Billing module installed")


def ensure_network():
    proxy = sh("shell", "settings get global http_proxy")
    if proxy and proxy != "null" and proxy != ":0":
        sh("shell", "settings put global http_proxy :0")
        warn(f"Cleared Android proxy (previous value: {proxy}) to restore network access")
    # Stop common VPN apps that may intercept Google Play network traffic.
    for p in ("com.github.metacubex.clash.meta", "com.github.kr328.clash"):
        if sh("shell", f"pm list packages | grep -q {p} && echo yes"):
            sh("shell", f"/system/bin/timeout {ANDROID_CMD_TIMEOUT_S} "
                        f"/system/bin/am force-stop {p}")
            warn(f"Temporarily stopped {p}, which may intercept Google Play traffic")


# ---------- UI ----------
class UICaptureError(RuntimeError):
    """Android UI capture failed; do not infer account or checkout state."""


def _redact_capture_detail(text: str) -> str:
    """Sanitize a UI-capture stderr snippet before it is printed.

    Dump stderr can contain the raw UI hierarchy (account emails, node
    text), which must never reach logs or diagnostics. Anything that
    looks like dumped XML is replaced wholesale; email addresses are
    masked. The snippet is truncated after redaction.
    """
    if "<hierarchy" in text or "<node" in text:
        return "[UI hierarchy omitted]"
    redacted = re.sub(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}",
                      "[account hidden]", text)
    return redacted.strip()[:300] or "(empty)"


def _capture_ui_once() -> str:
    """Read only a fresh, complete hierarchy from a successful or SIGSEGV dump."""
    path = f"/sdcard/eplus-ui-{uuid4().hex}.xml"
    base = [ADB] + (["-s", SERIAL] if SERIAL else [])
    def run(*args, timeout):
        # On-device the same shell commands run through the local transport;
        # results are normalised back to bytes so the parsing below is shared.
        if on_device_mode():
            res = get_transport().run(["shell", *args], timeout=timeout)
            return subprocess.CompletedProcess(
                res.args, res.returncode,
                (res.stdout or "").encode("utf-8", "ignore"),
                (res.stderr or "").encode("utf-8", "ignore"))
        return subprocess.run(base + ["shell", *args], capture_output=True, timeout=timeout)

    try:
        # Shell-level `timeout` guard (see ANDROID_CMD_TIMEOUT_S): the
        # Python timeout=20 below is only a backstop. A hung uiautomator
        # would otherwise hang this call forever — killing `su` leaves
        # the hung grandchild holding the pipes, so subprocess.run()
        # never returns and Ctrl-C cannot cancel it.
        dumped = run("/system/bin/timeout", str(ANDROID_CMD_TIMEOUT_S),
                     "/system/bin/uiautomator", "dump", path, timeout=20)
        code = dumped.returncode
        if code == 124:
            # The Android `timeout` utility killed the dump: uiautomator
            # hung (the UI is not ready, or UI automation is blocked on
            # this rooted device). Report it plainly and return "":
            # ui_xml() retries once, then fails closed — the terminal
            # never hangs.
            print(f"Android UI capture timed out after {ANDROID_CMD_TIMEOUT_S}s "
                  f"(uiautomator dump hung — the UI may not be ready); "
                  f"retrying once, then failing closed. "
                  f"Try again with Google Play open in the foreground.",
                  file=sys.stderr, flush=True)
            return ""
        # Android shell exit 139 is SIGSEGV. An arbitrary ADB error or a
        # crashed host ADB process is not evidence of a completed dump.
        if code not in (0, 139):
            if re.search(rb"segmentation fault|sigsegv", dumped.stderr, re.I):
                raise UICaptureError("Android UI capture failed")
            # Never hide the failure behind "diagnostic omitted": the exit
            # code and the dump's own stderr name the cause (e.g. exit 127
            # "command not found" when an Android binary is not on PATH).
            # The stderr snippet is redacted first: dump output can carry
            # the raw UI hierarchy (account emails, node text), which must
            # never reach logs. With EPLUS_DEBUG=1 the full streams are
            # printed as well, redacted the same way.
            err = (dumped.stderr or b"").decode("utf-8", "replace")
            print(f"Android UI capture failed: dump exit {code}; "
                  f"stderr: {_redact_capture_detail(err)}",
                  file=sys.stderr, flush=True)
            if os.environ.get("EPLUS_DEBUG") == "1":
                out = (dumped.stdout or b"").decode("utf-8", "replace")
                print(f"UI capture debug: uiautomator dump {path}; "
                      f"stdout: {_redact_capture_detail(out)[:500] or '(empty)'}; "
                      f"stderr: {_redact_capture_detail(err)}",
                      file=sys.stderr, flush=True)
            return ""
        read = run("cat", path, timeout=5)
        if read.returncode == 0:
            try:
                xml = read.stdout.decode("utf-8", "strict").strip()
                root = ElementTree.fromstring(xml)
                if root.tag == "hierarchy" and xml.endswith("</hierarchy>"):
                    return xml
            except (UnicodeError, ElementTree.ParseError):
                pass
        if code == 139:
            # The contributor observed complete XML before a crash. If the
            # file is missing, unreadable or malformed, preserve fail-closed recovery.
            raise UICaptureError("Android UI capture failed")
        err = (dumped.stderr or b"").decode("utf-8", "replace")
        print(f"Android UI capture failed: invalid hierarchy (dump exit {code}, read exit {read.returncode}); "
              f"stderr: {_redact_capture_detail(err)}",
              file=sys.stderr, flush=True)
        if os.environ.get("EPLUS_DEBUG") == "1":
            out = (dumped.stdout or b"").decode("utf-8", "replace")
            print(f"UI capture debug: uiautomator dump {path}; "
                  f"stdout: {_redact_capture_detail(out)[:500] or '(empty)'}; "
                  f"stderr: {_redact_capture_detail(err)}",
                  file=sys.stderr, flush=True)
        return ""
    finally:
        try:
            removed = run("rm", "-f", path, timeout=3)
            if removed.returncode:
                print("Android UI capture cleanup failed", file=sys.stderr, flush=True)
        except (OSError, subprocess.SubprocessError):
            # Never replace the original result or log raw device output.
            print("Android UI capture cleanup failed", file=sys.stderr, flush=True)


def ui_xml() -> str:
    for attempt in range(2):
        try:
            xml = _capture_ui_once()
        except (UICaptureError, OSError, subprocess.TimeoutExpired):
            xml = ""
        if xml:
            return xml
        if attempt == 0:
            time.sleep(1)
    raise UICaptureError("Android UI capture failed")


def nodes(xml: str):
    for m in re.finditer(r"<node[^>]*>", xml):
        s = m.group(0)
        t = re.search(r'text="([^"]*)"', s)
        d = re.search(r'content-desc="([^"]*)"', s)
        b = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', s)
        c = re.search(r'class="([^"]*)"', s)
        if not b:
            continue
        yield {
            "text": (t.group(1) if t else "") or "",
            "desc": (d.group(1) if d else "") or "",
            "cls": (c.group(1) if c else "") or "",
            "x": (int(b.group(1)) + int(b.group(3))) // 2,
            "y": (int(b.group(2)) + int(b.group(4))) // 2,
        }


def tap(x, y):
    sh("shell", f"input tap {x} {y}")


def tap_text(*needles, exact=False) -> bool:
    for n in nodes(ui_xml()):
        label = n["text"] or n["desc"]
        if not label:
            continue
        hit = (label == needles[0]) if exact and needles else any(k in label for k in needles)
        if hit and (n["x"] or n["y"]):
            tap(n["x"], n["y"])
            return True
    return False


def type_text(s: str):
    # Quote the full text for the Android shell so passwords/emails containing
    # quotes, semicolons or substitutions cannot become shell instructions.
    sh("shell", "input text " + shlex.quote(s.replace(" ", "%s")))


def find_edit():
    for n in nodes(ui_xml()):
        if "EditText" in n["cls"]:
            return n["x"], n["y"]
    return None


# ---------- TOTP ----------
def totp(secret: str, digits=6, period=30) -> str:
    if not secret:
        return ""
    s = re.sub(r"[^A-Za-z2-7]", "", secret).upper()
    s += "=" * ((8 - len(s) % 8) % 8)
    key = base64.b32decode(s)
    ctr = int(time.time()) // period
    mac = hmac.new(key, struct.pack(">Q", ctr), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


# ---------- Account management ----------
def accounts_on_device() -> list:
    out = sh("shell", "dumpsys account | grep 'type=com.google'")
    return out.splitlines()


def available_google_accounts() -> list[str]:
    """Read candidate accounts from Android. NOT proof of the active Play payer.

    Some Android versions redact AccountManager identities, so an empty list
    should prompt manual Play Store selection rather than guessing.
    """
    found = set()
    for line in accounts_on_device():
        if "type=com.google" not in line:
            continue
        for email in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
                                line, flags=re.I):
            if len(email) <= 254:
                found.add(email.lower())
    return sorted(found)


ACCOUNT_SETTINGS_LABELS = (
    "Account and settings",
    "\u8d26\u53f7\u548c\u8bbe\u7f6e",
    "\u0410\u043a\u043a\u0430\u0443\u043d\u0442 \u0438 \u043d\u0430\u0441\u0442\u0440\u043e\u0439\u043a\u0438",
    "T\u00e0i kho\u1ea3n v\u00e0 ch\u1ebf \u0111\u1ed9 c\u00e0i \u0111\u1eb7t",
)


def is_account_settings(description: str) -> bool:
    return any(label.casefold() in description.casefold() for label in ACCOUNT_SETTINGS_LABELS)


def current_play_account(*, restart: bool = False) -> str:
    """Read the visible account from Play Store; unknown is not an account mismatch."""
    if restart:
        note("Refreshing Google Play Store before verifying the account.")
        if sys.platform == "darwin":
            # MuMu Pro on macOS strands the Play Store splash when the app is
            # force-stopped just before launch. Never send BACK to an unknown UI.
            # The start below brings Play Store forward without killing it.
            dismiss_play_account_dialog_on_mac()
        else:
            _force_stop(VENDING)
        xml = ""
    else:
        xml = ui_xml()
    if f'package="{VENDING}"' not in xml:
        note("Opening Play Store to verify the account (Google One may be foreground)...")
        launcher = sh(
            "shell", "cmd package resolve-activity --brief -a android.intent.action.MAIN "
            f"-c android.intent.category.LAUNCHER -p {VENDING}", timeout=8)
        component = re.search(rf"^{re.escape(VENDING)}/[A-Za-z0-9_.$]+\s*$", launcher, re.MULTILINE)
        target = component.group().strip() if component else f"{VENDING}/com.google.android.finsky.activities.MainActivity"
        sh("shell", f"am start -n {shlex.quote(target)}", timeout=25)
        time.sleep(3)
        xml = ui_xml()
    if f'package="{VENDING}"' not in xml:
        warn("Cannot inspect Play Store UI. Open Play Store, tap the profile icon, and retry.")
        return ""

    opened_profile = False
    profile_nodes = list(nodes(xml))
    active = set()
    for n in profile_nodes:
        # Preserve the localized account button labels and accept the new
        # explicit English prefix, never an arbitrary email elsewhere.
        if re.match(r"^(?:(?:Google Account|T\u00e0i kho\u1ea3n Google|Google \u5e10\u53f7|Google \u8d26\u53f7)\s*[:\uff1a]|Signed in as\s+)", n["desc"], re.I):
            active.update(value.lower() for value in re.findall(
                r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", n["desc"]))
    if len(active) == 1:
        return next(iter(active))
    if len(active) > 1:
        warn("Conflicting active Play Store profiles. Select the intended profile manually and repeat Step 1.")
        return ""
    for n in profile_nodes:
        if is_account_settings(n["desc"]):
            tap(n["x"], n["y"])
            time.sleep(3)
            opened_profile = True
            break
    # The profile popup may show multiple signed-in Google accounts. Its
    # first email is NOT necessarily the account currently selected for
    # billing. Never infer identity from the first arbitrary UI node.
    emails = set()
    for n in nodes(ui_xml()):
        for email in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
                                n["desc"] + " " + n["text"]):
            emails.add(email.lower())
    if opened_profile:
        sh("shell", "input keyevent 4")
    if len(emails) > 1:
        warn("Multiple Google accounts are visible in Play Store; the active billing "
             "account cannot be identified safely. Select the intended account "
             "manually, then repeat the read-only check.")
        return ""
    if not emails:
        warn("Play account is not visible to UI automation; check the Play Store profile manually.")
        return ""
    if not opened_profile:
        warn("Play Store profile was not opened; a visible email does not prove "
             "which account is active for billing.")
        return ""
    return next(iter(emails))


def launch_app(restart: bool = True) -> int:
    """Start Google One and wait for a real PID; report launch failures clearly.

    With ``restart=False`` (the dashboard scan path), an already
    running Google One is reused as-is: no ``am force-stop`` and no
    relaunch, so its warm JVM — classes and the billing dex already
    loaded — is kept. A cold restart on a slow phone makes the Frida
    agent sync time out while the Java bridge is still initializing,
    and no amount of attach retrying fixes that, because every retry
    re-sends the same big script to the same cold runtime. The
    default (``restart=True``) keeps the old force-stop-and-relaunch
    behaviour for every other caller.
    """
    if not any(line.startswith("package:") for line in sh("shell", f"pm path {PKG}", timeout=15).splitlines()):
        warn(f"Google One is not installed or enabled ({PKG}). Install/open it from Play Store.")
        return 0
    if not restart:
        pid = sh("shell", f"pidof {PKG}").strip()
        if pid.isascii() and pid.isdecimal() and int(pid) > 0:
            note(f"Google One is already running (PID {pid}); reusing it without restart.")
            return int(pid)
        note("Google One is not running; starting it.")
    step("Restarting Google One before querying offers")
    sh("shell", f"am force-stop {PKG}", check=True)
    try:
        launch_output = sh("shell", f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1", timeout=30, check=True, include_stderr=True)
        launcher_failed = "No activities found" in launch_output
    except (RuntimeError, subprocess.TimeoutExpired):
        launcher_failed = True
    if launcher_failed:
        pid = sh("shell", f"pidof {PKG}").strip()
        if pid.isascii() and pid.isdecimal() and int(pid) > 0:
            return int(pid)
        note("Google One launcher was unavailable through monkey; trying the package launcher intent.")
        try:
            sh("shell", f"am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -p {PKG}", timeout=25)
        except subprocess.TimeoutExpired:
            warn("The launcher intent timed out; checking the Google One process.")
    for seconds in (7, 3, 3, 3):
        time.sleep(seconds)
        pid = sh("shell", f"pidof {PKG}").strip()
        if pid.isascii() and pid.isdecimal() and int(pid) > 0:
            return int(pid)
    warn("Google One stopped or did not launch after 16 seconds. Open it manually on the selected device.")
    warn(f"Diagnostics: adb shell pm path {PKG} ; adb shell monkey -p {PKG} -c android.intent.category.LAUNCHER 1")
    return 0


def build_js(plan: str = "auto", list_only: bool = True, stack: bool = False,
             old_token: str = "", stack_mode=None, activity_method="auto") -> str:
    """Build only a read-only product metadata query."""
    if not list_only or stack or old_token or stack_mode is not None:
        raise ValueError("Legacy checkout has been retired")
    if activity_method not in ("auto", "choose", "thread"):
        raise ValueError(f"Unsupported activity method: {activity_method}")
    js = FRIDA_JS.replace('var ACTIVITY_METHOD="auto";',
                          f'var ACTIVITY_METHOD="{activity_method}";', 1)
    if plan in ("plana", "inspect"):
        from multiline_ultra import STAGE_INSPECT, products_for_query
        js = set_products(js, products_for_query(STAGE_INSPECT))
        js = js.replace("var PLAN_A_CATALOG=false;", "var PLAN_A_CATALOG=true;", 1)
    elif plan == "pro":
        js = set_products(js, [SKUS.pro_reference_product])
    else:
        if plan == "direct-ultra":
            plan = "5x"
        if plan not in SKUS.legacy_queries:
            raise ValueError("Unsupported read-only diagnostic plan")
        js = set_products(js, SKUS.legacy_queries[plan])
    # Frida 17: prepend the Java bridge so the `Java` global exists in the
    # loaded script (see with_java_bridge below).
    return with_java_bridge(js)


_PRODUCTS_DECLARATION = re.compile(r'var PRODUCTS=\[[^\]\r\n]*\];')


def set_products(js: str, products) -> str:
    """Replace the Frida hook's product list; fail closed if the hook changed."""
    declaration = 'var PRODUCTS=%s;' % json.dumps(list(products), separators=(",", ":"))
    js, count = _PRODUCTS_DECLARATION.subn(lambda _match: declaration, js, count=1)
    if count != 1:
        raise RuntimeError("Frida hook product declaration not found.")
    return js


def verify_adb_target_pid(pid: int, serial: str) -> str:
    """Validate PID and process ownership on the EXACT ADB device.

    Frida get_process()/enumerate_processes() can fail independently of attach
    on certain ART/Android versions. ADB is the authoritative PID source.
    Never guess if PID was recycled or belongs to an unrelated process.
    """
    if not serial or not isinstance(pid, int) or pid <= 0:
        raise RuntimeError("ADB executable, device serial, or Google One PID is invalid.")
    if not on_device_mode() and not ADB:
        raise RuntimeError("ADB executable, device serial, or Google One PID is invalid.")

    def adb_shell(*command: str):
        # On-device the PID checks run through the local transport.
        if on_device_mode():
            result = get_transport().run(["shell", *command], timeout=12)
            if result.returncode != 0:
                raise RuntimeError(
                    "ADB process inspection failed on %s: %s" %
                    (serial, (result.stderr or "").strip()[:160]))
            return (result.stdout or "").strip()
        result = subprocess.run([ADB, "-s", serial, "shell", *command],
                                capture_output=True, timeout=12)
        if result.returncode != 0:
            raise RuntimeError(
                "ADB process inspection failed on %s: %s" %
                (serial, result.stderr.decode("utf-8", "replace").strip()[:160]))
        return result.stdout.decode("utf-8", "replace").strip()

    pids = adb_shell("pidof", PKG).split()
    if str(pid) not in pids:
        raise RuntimeError(
            f"Google One PID {pid} is no longer running on ADB device {serial}. "
            "Reopen Google One and retry read-only offer listing.")
    try:
        cmdline = adb_shell("cat", f"/proc/{pid}/cmdline")
    except (OSError, subprocess.TimeoutExpired, RuntimeError):
        # Some Android builds restrict /proc. A fresh, exact-package pidof
        # check is still sufficient to reject unrelated or stale PIDs.
        note("ADB /proc inspection is restricted; PID verified by package pidof.")
        return PKG

    name = cmdline.split("\x00", 1)[0].strip()
    if name and name != PKG and not name.startswith(PKG + ":"):
        raise RuntimeError(
            f"ADB PID {pid} is {name!r}, not {PKG!r}; refusing to attach.")
    return name or PKG


def get_target_frida_device(pid: int, serial: str):
    """Map Frida to the selected Android and validate the process.

    On-device the phone is the device: there is no USB Frida device, so the
    already-running frida-server is reached as a remote device on
    127.0.0.1:27042 (the pattern query_sku.py already uses). The Google One
    PID is still verified through the local transport first.

    On a PC the previous USB-enumeration mapping is kept unchanged.
    """
    import frida
    if on_device_mode():
        identity = verify_adb_target_pid(pid, serial)
        note(f"Verified Google One PID {pid} via local transport: {identity}")
        return frida.get_device_manager().add_remote_device("127.0.0.1:%d" % FRIDA_PORT)
    candidates = [dev for dev in frida.get_device_manager().enumerate_devices()
                  if getattr(dev, "type", None) == "usb"]
    exact = [dev for dev in candidates if getattr(dev, "id", None) == serial]
    if len(exact) == 1:
        selected = exact[0]
    elif len(candidates) == 1:
        # Frida may report another ADB alias for the same emulator. Require
        # a matching Android boot UUID before treating these as equivalent.
        from device_selector import boot_uuid, online_serials
        candidate = candidates[0]
        candidate_serial = str(candidate.id)
        online = online_serials(ADB)
        original_boot = boot_uuid(ADB, serial)
        frida_boot = boot_uuid(ADB, candidate_serial) if candidate_serial in online else ""
        if not original_boot or original_boot != frida_boot:
            raise RuntimeError(
                f"Frida device {candidate_serial!r} does not match ADB device {serial!r}. "
                "Select a matching --serial; refusing to attach to another emulator.")
        selected = candidate
    else:
        available = ", ".join(str(dev.id) for dev in candidates) or "none"
        raise RuntimeError(
            f"Cannot map ADB serial {serial!r} to a unique Frida device. "
            f"Frida USB devices: {available}. Check frida-ls-devices and use --serial.")

    # Frida's get_process(pid) may fail to enumerate Android processes even
    # though the process is running and attach(pid) works. Verify with ADB.
    identity = verify_adb_target_pid(pid, serial)
    note(f"Verified Google One PID {pid} via ADB: {identity}")
    return selected


def run_trial(pid: int, wait=90, plan="auto", list_only=False, stack=False, old_token="", stack_mode=None, activity_method="auto", post_launch=None) -> dict:
    if not list_only or stack or old_token or stack_mode is not None or post_launch is not None:
        raise ValueError("Legacy checkout has been retired")
    plan_a_catalog = plan in ("plana", "inspect")
    finished = threading.Event()
    step("Checking Plan A monthly plans" if plan_a_catalog
         else "Injecting billing module to inspect introductory offers")
    dev = get_target_frida_device(pid, SERIAL)
    note(f"Using Frida device: {dev.id} (ADB: {SERIAL})")
    sess = dev.attach(pid)
    res = {"offers": [], "launched": None, "purchase": None, "activity": None, "errors": []}

    lock = threading.Lock()

    def on_msg(m, _):
        with lock:
            diagnostic = collect(m)
        if diagnostic:
            writer, message = diagnostic
            writer(message)

    def collect(m):
        if finished.is_set():
            return
        if m.get("type") == "error":
            # Only retain a known exception class and numeric source location.
            # Free-form messages and stack frames can include account or billing data.
            error = {"ev": "frida_script_error"}
            detail = m.get("description") or m.get("stack")
            kind = re.match(r"^(?:Uncaught )?(TypeError|ReferenceError|SyntaxError|RangeError|Error)\b",
                            detail if isinstance(detail, str) else "")
            if kind:
                error["kind"] = kind.group(1)
            line = m.get("lineNumber")
            if type(line) is int and 0 < line <= 1000000:
                error["line"] = line
            res["errors"].append(error)
            finished.set()
            return warn, "Offer inspection failed. Check the selected device, open Google One and retry the read-only scan."
        p = m.get("payload") or {}
        if not isinstance(p, dict):
            return
        ev = p.get("ev")
        if ev == "offer":
            # Never store private offer tokens or product titles in exported reports.
            fields = ("product", "id", "micros", "period")
            if plan_a_catalog:
                fields += ("base_plan", "currency")
                message = f"Plan A monthly plan: {p.get('product')}"
            else:
                message = f"offer {p.get('id')} → {p.get('micros')} ({p.get('period','')})"
            res["offers"].append({key: p.get(key) for key in fields})
            return note, message
        elif ev in ("plan_a_catalog_done", "list_only"):
            finished.set()
        elif ev in ("disc", "boot_err", "boot_fail", "query_err", "invalid_details") or (
                ev in ("setup", "pd") and (type(p.get("code")) is not int or p["code"] != 0)):
            error = {"ev": ev}
            if ev in ("setup", "pd") and type(p.get("code")) is int:
                error["code"] = p["code"]
            res["errors"].append(error)
            finished.set()

    try:
        sc = sess.create_script(build_js(plan, list_only, stack, old_token, stack_mode, activity_method))
        sc.on("message", on_msg)
        sc.load()
        completed = finished.wait(wait)
        with lock:
            if not completed:
                finished.set()
                res["errors"].append({"ev": "query_timeout"})
            if res["errors"]:
                res["offers"].clear()
            res["query_complete"] = not res["errors"]
    finally:
        try:
            sess.detach()
        except Exception:
            pass  # The device may already have disconnected.
    return res


def query_offers_with_recovery(pid: int, **kwargs) -> dict:
    """Retry transient Frida connection failures once, only for read-only queries."""
    import frida
    transient = tuple(cls for name in ("TransportError", "ServerNotRunningError",
                                        "ProcessNotFoundError", "TimedOutError")
                      if isinstance((cls := getattr(frida, name, None)), type)
                      and issubclass(cls, Exception))
    try:
        return run_trial(pid, list_only=True, **kwargs)
    except transient:
        warn("Frida connection failed during the read-only check; reconnecting once.")
        ensure_frida_server()
        fresh_pid = launch_app()
        if not fresh_pid:
            raise RuntimeError("Google One could not be restarted for the read-only retry")
        return run_trial(fresh_pid, list_only=True, **kwargs)


def list_plan_a_catalog() -> dict:
    from multiline_ultra import DEFAULT_BILLING_MODULE_SOURCE, FridaBridge

    report = {"status": "offer_query_failed", "offers": [], "account_binding_verified": False}
    if not ensure_vending(retry_startup=True, restart=True):
        report["status"] = "play_store_not_started"
        return report
    pid = launch_app() or launch_app()
    if not pid:
        report["status"] = "app_not_started"
        return report

    module = "/data/local/tmp/eplus-plan-a-catalog-910.apk"
    try:
        ensure_module_apk(DEFAULT_BILLING_MODULE_SOURCE, module)
    except RuntimeError:
        report["status"] = "billing_module_setup_failed"
        return report
    try:
        target = get_target_frida_device(pid, SERIAL)
        report["offers"] = FridaBridge.read_catalog(target, pid, module, report=report)
    except Exception:
        warn("Plan A BillingClient 9.1.0 could not list monthly plans on the selected Android device.")
        return report
    if report["offers"] or not report.get("incomplete"):
        report["status"] = "listed"
    return report


def diagnose_launch_failure(fr: dict) -> tuple:
    """Explain why billing UI was not opened, without retrying purchases."""
    events = fr.get("errors") or []
    ev_names = {e.get("ev") for e in events if isinstance(e, dict)}
    if ev_names.intersection({"no_purchase", "no_matching_purchase", "stack_query_err", "stack_outer_err",
                              "stack_param_err", "mode_err"}):
        return ("subscription_update_unavailable",
                "Existing subscription token or replacement parameters were unavailable. "
                "No safe subscription update was launched. Inspect the Play subscription state.")
    if "choose_err" in ev_names and ("activity_thread_err" in ev_names or "no_activity" in ev_names):
        return ("activity_lookup_failed",
                "Both Java.choose and ActivityThread failed to locate a usable Activity. "
                "Check the recorded ART errors and the Android version; no checkout was opened.")
    if "choose_err" in ev_names:
        return ("activity_lookup_failed",
                "Java.choose failed; rerun with --activity-method thread to test the fallback.")
    if "activity_thread_err" in ev_names:
        return ("activity_lookup_failed",
                "ActivityThread lookup failed; try --activity-method choose on a compatible device.")
    if "no_activity" in ev_names:
        return ("no_activity",
                "Google One had no usable Android Activity; reopen the app in MuMu.")
    for event in events:
        if isinstance(event, dict) and event.get("ev") in (
                "launch_err", "launch_outer_err", "mode_err", "frida_script_error"):
            message = str(event.get("m") or event.get("message") or event["ev"])[:240]
            return ("billing_launch_error", message)
    result = fr.get("launched")
    if isinstance(result, dict):
        code = result.get("code")
        message = str(result.get("msg") or "")[:180]
        return ("billing_flow_error",
                f"BillingClient launchBillingFlow returned code={code}; message={message}.")
    return ("launch_failed",
            "No successful launchBillingFlow response was observed. "
            "Inspect the report's errors field; do not infer subscription success.")


def process(email, password="", totp_secret="", add=False, card=None,
            plan="auto", no_switch=False, list_only=False, stack=False,
            old_token="", stack_mode=None, activity_method="auto") -> dict:
    """Read metadata for the current Play profile; never mutate accounts or bill."""
    if not list_only or add or card or password or totp_secret or stack or old_token or stack_mode is not None:
        raise ValueError("Legacy checkout has been retired")
    rec = {"email": email, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "status": "unknown"}
    cur = current_play_account()
    rec["detected_play_account"] = cur or ""
    if email.lower() != "current@device" and (not cur or cur.lower() != email.lower()):
        rec["status"] = "wrong_account" if cur else "account_unverified"
        return rec
    pid = launch_app()
    if not pid:
        warn("Google One did not start during the offer check; restarting it once.")
        pid = launch_app()
    if not pid:
        rec["status"] = "app_not_started"
        return rec
    fr = query_offers_with_recovery(pid, plan=plan, activity_method=activity_method)
    rec.update(fr)
    rec["status"] = "listed" if fr["query_complete"] else "offer_query_failed"
    if not fr["query_complete"]:
        rec["error"] = "No offer data returned; inspect BillingClient and Frida errors."
    return rec


# ---------- CLI entrypoint ----------
def do_check(serial=None):
    global ADB
    ADB = find_adb()
    if on_device_mode():
        ok("on-device transport (local, no ADB)")
    else:
        ok(f"adb：{ADB}")
    pick_device(serial)
    ensure_root()
    ensure_network()
    ensure_frida_server()
    ensure_module_apk()
    ensure_vending()
    try:
        import frida
        ok(f"frida：{frida.__version__}")
    except Exception:
        warn("Frida is missing on this computer; install it with: pip3 install frida")
    ok("Environment preflight passed; ready for further diagnostics")
    return 0


def main():
    global ADB, SERIAL
    ap = argparse.ArgumentParser(description="Google AI Android offer diagnostics (legacy checkout retired)")
    ap.add_argument("accounts", nargs="?", help=argparse.SUPPRESS)
    ap.add_argument("--account", help="Expected active Play profile email")
    ap.add_argument("--check", action="store_true", help="Check the Android, ADB and Frida environment")
    ap.add_argument("--list", action="store_true", help="List offer metadata without opening checkout")
    ap.add_argument("--catalog-only", action="store_true", help="List the Plan A catalog through BillingClient 9.1.0")
    ap.add_argument("--result-file", type=Path, help="Write the Plan A catalog to a new local JSON file")
    ap.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--mode", type=int, default=None, help=argparse.SUPPRESS)
    ap.add_argument("--old-token", default="", help=argparse.SUPPRESS)
    ap.add_argument("--stack", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--serial", default=None, help="ADB serial; required if multiple devices are online")
    ap.add_argument("--activity-method", choices=["auto", "choose", "thread"], default="auto",
                    help="Android Activity lookup: auto=Java.choose then ActivityThread fallback")
    ap.add_argument("--no-add", action="store_true", help="Do not add the account to Android")
    ap.add_argument("--no-switch", action="store_true",
                    help="Verify the current Google Play account without switching automatically")
    ap.add_argument("--plan", choices=["auto", "5x", "20x", "pro", "direct-ultra", "plana"],
                    help="Defaults to Plan A in list mode; 5x=Ultra 20TB; 20x=Ultra 30TB")
    a = ap.parse_args()
    if (not (a.check or a.list or a.catalog_only) or a.accounts or a.force or a.stack
            or a.old_token or a.mode is not None or (a.account and ":" in a.account)):
        ap.error("Legacy checkout has been retired. Open the toolkit dashboard and choose Pro or Ultra. No checkout started.")
    if a.result_file is not None and not a.catalog_only:
        ap.error("--result-file requires --catalog-only")
    if a.catalog_only and (a.check or a.account or a.accounts or a.force or a.stack
                           or a.old_token or a.mode is not None or a.plan is not None):
        ap.error("--catalog-only cannot be combined with account or checkout options")
    if a.plan is None:
        a.plan = "plana" if a.list else "auto"

    ADB = find_adb()
    if a.check:
        return do_check(serial=a.serial)

    pick_device(preferred=a.serial)
    ensure_root()
    ensure_network()
    ensure_frida_server()
    if a.catalog_only:
        catalog = list_plan_a_catalog()
        result_file = a.result_file
        if result_file is None:
            REPORT_DIR.mkdir(exist_ok=True)
            (REPORT_DIR / "current.json").write_text(json.dumps(catalog), encoding="utf-8")
        else:
            with result_file.open("x", encoding="utf-8") as output:
                json.dump(catalog, output)
        if catalog["status"] == "listed":
            if catalog.get("incomplete"):
                print("Partial catalog: Google Play could not fetch all requested products.", flush=True)
            print(f"Plan A monthly plans returned: {len(catalog['offers'])}", flush=True)
        else:
            print(f"Plan A scan incomplete ({catalog['status']}).", flush=True)
        return 0
    ensure_module_apk()
    play_started = ensure_vending(retry_startup=a.list)

    REPORT_DIR.mkdir(exist_ok=True)
    email = a.account or "current@device"
    try:
        if not play_started:
            rec = {"email": email, "status": "play_store_not_started"}
        else:
            rec = process(email, add=False, plan=a.plan, no_switch=True,
                          list_only=True, activity_method=a.activity_method)
    except UICaptureError:
        rec = {"email": email, "status": "ui_capture_failed"}
        (REPORT_DIR / report_filename(email)).write_text(
            json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        warn("Android UI capture failed. Restart the Android device and repeat the read-only check.")
        return 23
    except Exception as e:
        warn(f"{type(e).__name__}: {str(e)[:320]}")
        rec = {"email": email, "status": "exception", "error": str(e)[:320],
               "exception_type": type(e).__name__}
    (REPORT_DIR / report_filename(email)).write_text(
        json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"   Result: {rec.get('status')}")
    return 0


entry = main


# The original BillingClient hook and embedded DEX archive are maintained as assets.
# Paths are relative to this file, not the process working directory.
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
FRIDA_JS = (ASSETS_DIR / "frida" / "billing.js").read_text(encoding="utf-8")
MODULE_B64 = (ASSETS_DIR / "modules" / "module_521.b64").read_text(encoding="ascii").strip()

# Frida 17 removed the bundled Java/ObjC/Swift bridges from GumJS (frida
# 17.0.0 release notes): a script loaded through the Python API
# (session.create_script) has no `Java` global and dies with
# `ReferenceError: Java is not defined`. Only the frida-tools REPL and
# frida-trace bundle the bridges. Both hooks below use the Java bridge, so
# every script is loaded with the bridge prepended (see with_java_bridge).
JAVA_BRIDGE_PATH = ASSETS_DIR / "frida" / "java-bridge.js"
JAVA_BRIDGE_GLOBAL = "Object.defineProperty(globalThis,'Java',{value:bridge,configurable:true});"


def _java_bridge_source() -> str:
    """Return the frida-java-bridge source for the pinned Frida 17.31.0.

    Prefers the vendored copy in assets/frida/java-bridge.js (taken from
    frida-tools 14.13.2, the companion of frida 17.31.0, file
    frida_tools/bridges/java.js); falls back to the copy shipped with an
    installed frida-tools package. Fails closed if neither exists instead
    of loading a hook that cannot see Java.
    """
    if JAVA_BRIDGE_PATH.is_file():
        return JAVA_BRIDGE_PATH.read_text(encoding="utf-8")
    try:
        import frida_tools
        installed = Path(frida_tools.__file__).resolve().parent / "bridges" / "java.js"
        if installed.is_file():
            return installed.read_text(encoding="utf-8")
    except Exception:
        pass
    raise RuntimeError(
        "frida-java-bridge is missing: assets/frida/java-bridge.js was not found "
        "and no frida-tools bridge is installed. Frida 17 scripts need the Java "
        "bridge; reinstall the toolkit or install frida-tools and retry.")


def with_java_bridge(js: str) -> str:
    """Prepend the Java bridge so the `Java` global exists in the script.

    The vendored bridge defines a top-level `bridge` object; it is published
    as the `Java` global before the hook runs. The hook source itself is
    appended unchanged.
    """
    return _java_bridge_source() + "\n" + JAVA_BRIDGE_GLOBAL + "\n" + js

if __name__ == "__main__":
    sys.exit(entry())





