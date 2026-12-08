#!/bin/sh
# Enter the Ubuntu proot and run one toolkit script inside it.
# Usage: enter-proot.sh <repo_dir> <staging_ok 0|1> <script> [script args...]
#
# This is the proot half of run-termux.sh, kept in its own file so the
# Termux half can launch it either directly (unprivileged proot) or via
# host `su -c` (proot as real Android root — see run-termux.sh). The
# guest half is unchanged apart from the script name: it still sets up
# the Python 3.12 venv and exports EPLUS_ON_DEVICE=1, EPLUS_IN_PROOT=1
# and, when staging succeeded, EPLUS_MODULES_STAGED=1.
#
# POSIX sh. Never performs a checkout or handles credentials, tokens,
# cookies, or card details.
set -eu

# Termux binaries must resolve even when this script is launched under
# host `su -c`: Android root's $PATH does not include Termux's
# /data/data/com.termux/files/usr/bin, so a bare `proot-distro` fails
# with "proot-distro: inaccessible or not found" (run-termux.sh's root
# probe passed because it tested a different invocation). Export the
# Termux PATH first, and use the absolute proot-distro path below.
export PATH="/data/data/com.termux/files/usr/bin:$PATH"
PROOT_DISTRO=/data/data/com.termux/files/usr/bin/proot-distro
[ -x "$PROOT_DISTRO" ] || PROOT_DISTRO=proot-distro

REPO_DIR=$1
STAGING_OK=$2
SCRIPT=$3
shift 3

"$PROOT_DISTRO" login ubuntu -- bash -c '
    set -eu
    export EPLUS_ON_DEVICE=1
    export EPLUS_IN_PROOT=1
    cd "$1"
    if [ "$2" = 1 ]; then
        export EPLUS_MODULES_STAGED=1
    fi
    _script=$3
    shift 3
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
    exec python3 "$_script" "$@"
' _ "$REPO_DIR" "$STAGING_OK" "$SCRIPT" "$@"
