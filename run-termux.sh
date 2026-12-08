#!/bin/sh
# ePlus PC-less Termux launcher (on-device).
# POSIX sh. Runs the read-only eplus.py diagnostics ON the phone itself:
# rooted Android 10, Termux + Ubuntu proot (Python 3.12). There is no PC
# host and no ADB link — the phone IS the device — so this script never
# uses any ADB pairing or connection step. ADB-over-TCP is blocked on
# this phone and no over-the-air debugging mode exists on it.
# On-device commands run via root (`su -c`); see EPLUS_ON_DEVICE=1.
# Never performs a checkout or handles credentials, tokens, cookies,
# or card details.

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

is_termux() {
    case "${PREFIX:-}" in
        /data/data/com.termux*) return 0 ;;
    esac
    [ -n "${TERMUX_VERSION:-}" ]
}

if is_termux; then
    echo "Termux detected."
    # On-device mode: no ADB, pseudo-serial `local`, root via `su -c`.
    export EPLUS_ON_DEVICE=1
    if command -v pkg >/dev/null 2>&1; then
        command -v python3 >/dev/null 2>&1 || pkg install -y python
        command -v git >/dev/null 2>&1 || pkg install -y git
        # android-tools is kept only as a harmless fallback: adb itself
        # is NOT required on-device (on-device mode uses `su -c`).
        command -v adb >/dev/null 2>&1 || pkg install -y android-tools
    else
        echo "pkg not found; cannot install python/git/android-tools automatically."
        echo "Install them yourself, then re-run this script."
    fi
else
    echo "Not running under Termux/Android."
    if ! command -v python3 >/dev/null 2>&1; then
        echo "python3 is missing and this is not Termux, so dependencies"
        echo "cannot be installed here. Install Python 3.10+ and then"
        echo "run: python3 eplus.py"
        exit 2
    fi
    echo "Continuing with system python3 (not Termux)."
fi

# Preferred path: run everything inside Ubuntu proot (Python 3.12).
# Termux Python 3.14 cannot pip-install frida-tools, so all Python work
# belongs in proot Ubuntu, not in Termux Python.
if command -v proot-distro >/dev/null 2>&1; then
    echo "Ubuntu proot found; running diagnostics inside proot Ubuntu (Python 3.12)."
    proot-distro login ubuntu -- bash -c '
        set -eu
        export EPLUS_ON_DEVICE=1
        cd "$1"
        shift
        if ! command -v python3 >/dev/null 2>&1 || ! python3 -m venv --help >/dev/null 2>&1; then
            echo "Installing python3-venv and python3-pip in proot Ubuntu..."
            apt install -y python3-venv python3-pip
        fi
        if [ ! -d .venv ]; then
            python3 -m venv .venv
            . .venv/bin/activate
            if [ -f requirements.txt ]; then
                pip install -r requirements.txt
            fi
        else
            . .venv/bin/activate
        fi
        exec python3 eplus.py "$@"
    ' _ "$SCRIPT_DIR" "$@"
    exit $?
fi

echo "proot-distro not found; falling back to Termux python3."
echo "Note: frida-tools needs proot Ubuntu (Termux Python 3.14 cannot"
echo "pip-install it), so install proot-distro + Ubuntu for full checks:"
echo "  pkg install proot-distro && proot-distro install ubuntu"

if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 is still missing after setup; install it and re-run this script." >&2
    exit 2
fi

exec python3 "$SCRIPT_DIR/eplus.py" "$@"
