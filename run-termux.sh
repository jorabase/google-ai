#!/bin/sh
# ePlus PC-less Termux launcher.
# POSIX sh. Detects Termux, installs missing python/git/android-tools via
# pkg when available, prints the Wireless Debugging steps, then runs the
# read-only eplus.py diagnostics. Never performs a checkout or handles
# credentials, tokens, cookies, or card details.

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
    if command -v pkg >/dev/null 2>&1; then
        command -v python3 >/dev/null 2>&1 || pkg install -y python
        command -v git >/dev/null 2>&1 || pkg install -y git
        command -v adb >/dev/null 2>&1 || pkg install -y android-tools
    else
        echo "pkg not found; cannot install python/git/android-tools automatically."
        echo "Install them yourself, then re-run this script."
    fi
else
    echo "Not running under Termux/Android."
    if ! command -v python3 >/dev/null 2>&1; then
        echo "python3 is missing and this is not Termux, so dependencies"
        echo "cannot be installed here. Install Python 3.10+ and Android"
        echo "platform tools, then run: python3 eplus.py"
        exit 2
    fi
    echo "Continuing with system python3 (not Termux)."
fi

cat <<'EOF'
Wireless Debugging steps (Android 13):
  1. Settings > Developer options > Wireless debugging (turn on).
  2. Tap "Pair device with pairing code" and run: adb pair <ip>:<port>
  3. Then connect: adb connect <ip>:<port>
  4. Verify with: adb devices
EOF

if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 is still missing after setup; install it and re-run this script." >&2
    exit 2
fi

exec python3 "$SCRIPT_DIR/eplus.py" "$@"
