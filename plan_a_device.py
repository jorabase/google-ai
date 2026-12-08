"""ADB, root, Frida and Google One helpers for Plan A."""

import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from eplus_transport import LOCAL_SERIAL, get_transport, on_device_mode

PKG = "com.google.android.apps.subscriptions.red"
VENDING = "com.android.vending"
ADB = None
SERIAL = None
FRIDA_PROCESS = None

ADB_CANDIDATES = [
    os.environ.get("ADB_PATH", ""),
    r"C:\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe",
    r"C:\Program Files\Netease\MuMuPlayerGlobal-12.0\shell\adb.exe",
    r"C:\Program Files\Netease\MuMu\emulator\nemu\vmonitor\bin\adb_server.exe",
    r"C:\Program Files\Netease\MuMu\nx_main\adb.exe",
    r"C:\Program Files (x86)\Netease\MuMuPlayer-12.0\shell\adb.exe",
    "adb.exe", "adb",
    os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
    "/opt/homebrew/bin/adb", "/usr/local/bin/adb", "/usr/bin/adb",
]


def find_adb():
    for candidate in ADB_CANDIDATES:
        if not candidate:
            continue
        if candidate in ("adb", "adb.exe") or Path(candidate).exists():
            try:
                subprocess.run([candidate, "version"], capture_output=True, timeout=5)
                return candidate
            except Exception:
                continue
    sys.exit("ADB was not found. Install Android Platform-Tools and add them to PATH.")


def sh(*args, timeout=60, check=False):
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
    return (result.stdout or "").strip()


def note(message):
    print("   %s" % message, flush=True)


def ok(message):
    print("   [OK] %s" % message, flush=True)


def warn(message):
    print("   [!] %s" % message, flush=True)


def pick_device():
    global SERIAL
    output = sh("devices")
    lines = [line for line in output.splitlines()[1:] if "\tdevice" in line]
    if not lines:
        for port in ("16384", "7555", "16416", "62001", "21503"):
            try:
                sh("connect", "127.0.0.1:%s" % port, timeout=10)
            except Exception:
                pass
            output = sh("devices")
            lines = [line for line in output.splitlines()[1:] if "\tdevice" in line]
            if lines:
                note("Connected to the local emulator on port %s." % port)
                break
    if not lines:
        sys.exit("No Android device was detected. Start MuMu and enable ADB debugging.")
    SERIAL = lines[0].split("\t")[0]
    ok("Android connected via %s." % SERIAL)


def ensure_root():
    def current_id():
        try:
            return sh("shell", "id", timeout=15)
        except Exception:
            return ""

    uid = current_id()
    if "uid=0" not in uid:
        try:
            sh("root", timeout=20)
            time.sleep(2)
            uid = current_id()
        except Exception:
            pass
    if "uid=0" not in uid:
        try:
            uid = sh("shell", "su -c id", timeout=15)
        except Exception:
            uid = ""
    if "uid=0" not in uid:
        sys.exit("Android root access is unavailable. Enable root in MuMu settings and restart the emulator.")


def kill_frida_processes():
    if on_device_mode():
        raise RuntimeError(
            "Refusing to kill frida processes on-device: the running "
            "frida-server is never touched by the toolkit.")
    sh("shell", "ps -A | grep frida | awk '{print $2}' | xargs -r kill -9")


def stop_frida_server():
    global FRIDA_PROCESS
    if on_device_mode():
        raise RuntimeError(
            "Refusing to stop frida-server on-device: the running server "
            "is never touched by the toolkit.")
    if FRIDA_PROCESS and FRIDA_PROCESS.poll() is None:
        try:
            FRIDA_PROCESS.terminate()
            FRIDA_PROCESS.wait(timeout=3)
        except Exception:
            try:
                FRIDA_PROCESS.kill()
            except Exception:
                pass
    FRIDA_PROCESS = None
    kill_frida_processes()


def ensure_frida_server(port=27042):
    """Match the host Frida version and keep the server running through an ADB session.

    On-device (Step 3): if frida-server is already listening on
    127.0.0.1:<port>, return at once — the running server is never touched,
    killed, or replaced. If it is not listening, fail closed with a clear
    message instead of starting, downloading, or replacing anything
    on-device. On a PC the previous behaviour is kept: a missing server is
    downloaded (if needed) and started bound to 127.0.0.1, never 0.0.0.0.
    """
    global FRIDA_PROCESS
    if on_device_mode():
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=3):
                pass
        except OSError:
            sys.exit(
                "frida-server is not listening on 127.0.0.1:%d on-device. "
                "Start frida-server manually (as root) and retry; the toolkit "
                "does not start or replace it on-device." % port
            )
        ok("frida-server is already listening on 127.0.0.1:%d (on-device; left untouched)." % port)
        return
    stop_frida_server()
    try:
        import frida
        version = frida.__version__
    except Exception:
        sys.exit("Frida was not found. Install it with pip install -r requirements.txt.")
    remote = "/data/local/tmp/frida-server-%s" % version
    if not sh("shell", "ls %s 2>/dev/null" % remote):
        abi = sh("shell", "getprop ro.product.cpu.abi") or "arm64-v8a"
        arch = {
            "arm64-v8a": "arm64", "armeabi-v7a": "arm", "armeabi": "arm",
            "x86_64": "x86_64", "x86": "x86",
        }.get(abi, "arm64")
        import lzma
        import urllib.request
        url = (
            "https://github.com/frida/frida/releases/download/%s/"
            "frida-server-%s-android-%s.xz" % (version, version, arch)
        )
        note("Downloading %s" % url)
        packed = Path(tempfile.gettempdir()) / "plan-a-frida-server.xz"
        raw = Path(tempfile.gettempdir()) / "plan-a-frida-server"
        with urllib.request.urlopen(url, timeout=120) as response, open(packed, "wb") as target:
            target.write(response.read())
        with lzma.open(packed, "rb") as source, open(raw, "wb") as target:
            target.write(source.read())
        sh("push", str(raw), remote, timeout=180, check=True)
        sh("shell", "chmod 755 %s" % remote, check=True)
    command = [ADB] + (["-s", SERIAL] if SERIAL else []) + [
        "shell", "%s -l 127.0.0.1:%d" % (remote, port),
    ]
    FRIDA_PROCESS = subprocess.Popen(
        command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(30):
        if ":%d" % port in sh("shell", "ss -ltnp | grep %d" % port):
            ok("frida-server %s is listening on port %d." % (version, port))
            return
        if FRIDA_PROCESS.poll() is not None:
            break
        time.sleep(0.5)
    stop_frida_server()
    sys.exit("Could not start frida-server. Check Android root access and the forwarded port.")


def ensure_vending():
    if sh("shell", "pidof %s" % VENDING):
        return
    sh("shell", "monkey -p %s -c android.intent.category.LAUNCHER 1" % VENDING, timeout=30)
    for _ in range(20):
        time.sleep(1)
        if sh("shell", "pidof %s" % VENDING):
            time.sleep(2)
            return
    warn("Google Play Store did not start. Open it on Android and retry.")


def ensure_network():
    proxy = sh("shell", "settings get global http_proxy")
    if proxy and proxy not in ("null", ":0"):
        sh("shell", "settings put global http_proxy :0")
        warn("Cleared the Android proxy (previous value: %s)." % proxy)
    for package in ("com.github.metacubex.clash.meta", "com.github.kr328.clash"):
        if sh("shell", "pm list packages | grep -q %s && echo yes" % package):
            sh("shell", "am force-stop %s" % package)
            warn("Temporarily stopped %s." % package)


def launch_app():
    sh("shell", "am force-stop %s" % PKG)
    time.sleep(1)
    sh("shell", "monkey -p %s -c android.intent.category.LAUNCHER 1" % PKG)
    for attempt in range(25):
        time.sleep(1)
        pid = sh("shell", "pidof %s" % PKG)
        if pid.strip().isdigit():
            if attempt >= 3:
                time.sleep(2)
            return int(pid)
    sh("shell", "am start -n %s/%s.LauncherActivity" % (PKG, PKG))
    for _ in range(10):
        time.sleep(1)
        pid = sh("shell", "pidof %s" % PKG)
        if pid.strip().isdigit():
            time.sleep(2)
            return int(pid)
    return 0
