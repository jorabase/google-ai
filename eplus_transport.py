"""On-device / ADB transport abstraction for the ePlus AI toolkit.

Two backends share one call shape so the engine never branches on the
transport itself:

* :class:`AdbTransport` — the current PC behaviour: every call goes through
  the ``adb`` binary (``adb [-s <serial>] shell ...`` and friends).
* :class:`LocalTransport` — on-device mode (rooted phone, Termux + proot):
  shell commands run directly as root via ``su -c ...``, ``push``/``pull``
  become ``cp``, and ``devices`` reports a single pseudo-device ``local``.
  There is no host<->device ADB link on-device, so ``connect``/``root``/
  ``forward`` are no-ops that report success.

On-device mode is selected with the ``EPLUS_ON_DEVICE=1`` environment
variable (or the ``--on-device`` flag of the CLIs, which sets it). Both
transports return :class:`subprocess.CompletedProcess`-compatible results
(``returncode``/``stdout``/``stderr`` as text) so callers do not change
shape. No credentials, no network calls.
"""
from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

LOCAL_SERIAL = "local"

# Android host paths that do not exist inside the proot guest rootfs.
# A copy to one of these from inside proot silently lands in the guest
# rootfs instead of on the host — see is_proot() / _is_host_only_path().
HOST_PATH_PREFIXES = ("/data/", "/system/", "/sdcard/", "/storage/", "/mnt/")
# The one /data subtree shared with the guest: proot-distro bind-mounts
# Termux home, so copies there really land on the host.
TERMUX_HOME_PREFIX = "/data/data/com.termux/files/home"


def is_proot() -> bool:
    """True when running inside a proot guest (e.g. Ubuntu via proot-distro).

    run-termux.sh sets EPLUS_IN_PROOT=1 deterministically; proot itself
    exposes PROOT_* variables; a mountinfo entry mentioning proot covers
    a plain proot call. Inside proot, ``su`` is the guest Ubuntu su and
    uid 0 is faked — real Android root is only available outside proot.
    """
    if os.environ.get("EPLUS_IN_PROOT") == "1":
        return True
    if any(key.startswith("PROOT_") for key in os.environ):
        return True
    try:
        mountinfo = Path("/proc/self/mountinfo").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "proot" in mountinfo


def _is_host_only_path(path) -> bool:
    """True for an Android host path the proot guest cannot reach."""
    text = str(path)
    if text == TERMUX_HOME_PREFIX or text.startswith(TERMUX_HOME_PREFIX + "/"):
        return False
    return text.startswith(HOST_PATH_PREFIXES)


def on_device_mode() -> bool:
    """True when the toolkit runs on the phone itself (no ADB link)."""
    return os.environ.get("EPLUS_ON_DEVICE") == "1"


def get_transport(adb=None, serial=None):
    """Return the transport for the current mode.

    On-device mode returns :class:`LocalTransport`; otherwise an
    :class:`AdbTransport` wrapping ``adb`` (default ``$ADB_PATH`` or
    ``"adb"``) and the given serial.
    """
    if on_device_mode():
        return LocalTransport()
    return AdbTransport(adb, serial)


def _completed(argv, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


class AdbTransport:
    """Current PC behaviour: every device call goes through the adb binary."""

    def __init__(self, adb=None, serial=None):
        self.adb = adb or os.environ.get("ADB_PATH") or "adb"
        self.serial = serial

    def _base(self):
        return [self.adb] + (["-s", self.serial] if self.serial else [])

    def _run_raw(self, argv, timeout=60):
        return subprocess.run(
            list(argv), capture_output=True, text=True,
            errors="replace", timeout=timeout,
        )

    def shell(self, cmd, timeout=60):
        """Run ``adb [-s <serial>] shell <cmd>``."""
        return self._run_raw(self._base() + ["shell", cmd], timeout=timeout)

    def run(self, argv, timeout=60):
        """Run an adb subcommand argv list verbatim: ``adb <argv>``."""
        return self._run_raw([self.adb, *argv], timeout=timeout)

    def push(self, src, dst, timeout=120):
        """Run ``adb [-s <serial>] push <src> <dst>``."""
        return self._run_raw(self._base() + ["push", str(src), str(dst)],
                             timeout=timeout)

    def pull(self, src, dst, timeout=120):
        """Run ``adb [-s <serial>] pull <src> <dst>``."""
        return self._run_raw(self._base() + ["pull", str(src), str(dst)],
                             timeout=timeout)

    def devices(self, timeout=30):
        """Run ``adb devices``."""
        return self._run_raw([self.adb, "devices"], timeout=timeout)

    def forward(self, args, timeout=30):
        """Run ``adb [-s <serial>] forward <args>``."""
        if isinstance(args, str):
            args = [args]
        return self._run_raw(self._base() + ["forward", *args], timeout=timeout)

    def root(self, timeout=30):
        """Run ``adb [-s <serial>] root``."""
        return self._run_raw(self._base() + ["root"], timeout=timeout)

    def connect(self, args, timeout=30):
        """Run ``adb connect <args>``."""
        if isinstance(args, str):
            args = [args]
        return self._run_raw([self.adb, "connect", *args], timeout=timeout)


class LocalTransport:
    """On-device transport: root shell + ``cp``; no ADB link exists.

    ``shell(cmd)`` is the single choke point: every on-device command runs
    as root through plain ``su -c '<cmd>'`` (``$EPLUS_LOCAL_SHELL``, when
    set, wraps it as ``su -c '<shell> -c <cmd>'``). Copies to Android
    host paths (``/data/...``, ``/system/...``, ...) are refused under
    proot: the guest rootfs is not the host, so they would silently land
    in the wrong place — stage such files from Termux instead
    (``scripts/stage-module-host.sh``).
    """

    def __init__(self, serial=LOCAL_SERIAL):
        self.serial = serial

    def shell(self, cmd, timeout=60):
        """Run ``cmd`` as root: ``su -c '<cmd>'``.

        The plain form is the default: the old nested
        ``su -c '<shell> -c <cmd>'`` wrapper is fragile quoting on some
        su implementations. When $EPLUS_LOCAL_SHELL is set, the command
        is wrapped as ``su -c '<shell> -c <cmd>'`` so a specific shell
        binary is still honoured.
        """
        shell = os.environ.get("EPLUS_LOCAL_SHELL")
        if shell:
            payload = "%s -c %s" % (shlex.quote(shell), shlex.quote(cmd))
        else:
            payload = cmd
        argv = ["su", "-c", payload]
        return subprocess.run(
            argv, capture_output=True, text=True,
            errors="replace", timeout=timeout,
        )

    def run(self, argv, timeout=60):
        """Map an adb subcommand argv list onto the local transport.

        ``adb shell ...`` becomes a root shell call and ``adb push``/``pull``
        become ``cp``; a leading ``-s <serial>`` is stripped. Anything else
        raises a clear error naming the unsupported adb subcommand.
        """
        argv = list(argv)
        if argv[:1] == ["-s"]:
            argv = argv[2:]
        if not argv:
            raise ValueError("Empty adb subcommand is unsupported on-device.")
        subcommand = argv[0]
        if subcommand == "devices":
            return self.devices(timeout=timeout)
        if subcommand == "shell":
            return self.shell(" ".join(argv[1:]), timeout=timeout)
        if subcommand == "push":
            if len(argv) != 3:
                raise ValueError("adb push needs <src> <dst>; "
                                 "got: %s" % " ".join(argv))
            return self.push(argv[1], argv[2], timeout=timeout)
        if subcommand == "pull":
            if len(argv) != 3:
                raise ValueError("adb pull needs <src> <dst>; "
                                 "got: %s" % " ".join(argv))
            return self.pull(argv[1], argv[2], timeout=timeout)
        if subcommand == "connect":
            return self.connect(argv[1:], timeout=timeout)
        if subcommand == "root":
            return self.root(timeout=timeout)
        if subcommand == "forward":
            return self.forward(argv[1:], timeout=timeout)
        raise ValueError(
            "Unsupported adb subcommand on-device: %r "
            "(no ADB link exists on the phone itself)" % subcommand)

    def _host_path_refusal(self, op, src, dst):
        """Failed result for a host-path copy refused under proot.

        Returning a failure (instead of running the guest ``cp``) keeps
        callers from believing the file reached the Android host.
        """
        target = dst if op == "push" else src
        return _completed(
            [op, str(src), str(dst)], 1, "",
            "Refusing %s to %s from inside proot: the guest path is not "
            "the Android host path (proot fake root; guest /data is not "
            "the host /data). Stage the file from Termux (outside proot) "
            "with scripts/stage-module-host.sh instead."
            % (op, target))

    def push(self, src, dst, timeout=120):
        """Copy a file on-device (``adb push`` replacement).

        Under proot, a copy to an Android host path would silently land
        in the guest rootfs instead of on the host — refuse it.
        """
        if is_proot() and _is_host_only_path(dst):
            return self._host_path_refusal("push", src, dst)
        return self.shell("cp %s %s" % (shlex.quote(str(src)),
                                         shlex.quote(str(dst))),
                          timeout=timeout)

    def pull(self, src, dst, timeout=120):
        """Copy a file on-device (``adb pull`` replacement).

        Under proot, a copy from an Android host path would silently read
        the guest rootfs instead of the host — refuse it.
        """
        if is_proot() and _is_host_only_path(src):
            return self._host_path_refusal("pull", src, dst)
        return self.shell("cp %s %s" % (shlex.quote(str(src)),
                                         shlex.quote(str(dst))),
                          timeout=timeout)

    def devices(self, timeout=30):
        """Fake ``adb devices`` output listing the single local device."""
        return _completed(["devices"], 0,
                          "List of devices attached\n%s\tdevice\n" % LOCAL_SERIAL,
                          "")

    def forward(self, args, timeout=30):
        """No-op: no ADB forwarding is needed on-device."""
        return _completed(["forward"], 0, "", "")

    def root(self, timeout=30):
        """No-op: the on-device shell already runs as root."""
        return _completed(["root"], 0, "", "")

    def connect(self, args, timeout=30):
        """No-op: there is nothing to connect to on-device."""
        return _completed(["connect"], 0, "", "")
