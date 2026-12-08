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

LOCAL_SERIAL = "local"
DEFAULT_LOCAL_SHELL = "/system/bin/sh"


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
    as root through ``su -c`` using the configured shell binary
    (``$EPLUS_LOCAL_SHELL``, default ``/system/bin/sh``).
    """

    def __init__(self, serial=LOCAL_SERIAL):
        self.serial = serial

    def _shell_binary(self):
        return os.environ.get("EPLUS_LOCAL_SHELL") or DEFAULT_LOCAL_SHELL

    def shell(self, cmd, timeout=60):
        """Run ``cmd`` as root: ``su -c '<shell> -c <cmd>'``."""
        shell = self._shell_binary()
        argv = ["su", "-c", "%s -c %s" % (shlex.quote(shell), shlex.quote(cmd))]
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

    def push(self, src, dst, timeout=120):
        """Copy a file on-device (``adb push`` replacement)."""
        return self.shell("cp %s %s" % (shlex.quote(str(src)),
                                         shlex.quote(str(dst))),
                          timeout=timeout)

    def pull(self, src, dst, timeout=120):
        """Copy a file on-device (``adb pull`` replacement)."""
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
