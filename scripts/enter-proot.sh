#!/bin/sh
# Enter the Ubuntu proot and run one toolkit script inside it.
# Usage: enter-proot.sh <repo_dir> <staging_ok 0|1> <script> [script args...]
#
# This is the proot half of run-termux.sh, kept in its own file so the
# Termux half can launch it either directly (unprivileged proot) or via
# host `su -c` (proot as real Android root — see run-termux.sh). The
# guest half is unchanged apart from the script name: it uses the
# system python3 in proot Ubuntu directly (no virtual environment —
# creating one hung inside proot) after a frida pre-flight check,
# and exports EPLUS_ON_DEVICE=1, EPLUS_IN_PROOT=1 and, when staging
# succeeded, EPLUS_MODULES_STAGED=1.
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
    # No virtual environment: the toolkit runs on the system python3
    # in proot Ubuntu, where frida 17.31.0 is already installed
    # globally. (A virtual environment was created here before;
    # creating one hangs or fails inside proot, and the missing
    # environment then made the activation step fail — so the
    # virtual-environment setup was removed entirely. Do not
    # reintroduce it.)
    if ! command -v python3 >/dev/null 2>&1; then
        echo "python3 is missing in proot Ubuntu; install python3 there and retry" >&2
        exit 1
    fi
    # Pre-flight: the scan path needs the frida client (17.31.0) from
    # the system python3. Fail closed with the exact fix instead of
    # failing obscurely later inside the toolkit.
    _frida_version=$(python3 -c "import frida; print(frida.__version__)" 2>/dev/null || true)
    if [ -z "$_frida_version" ]; then
        echo "frida is not importable from the system python3 in proot Ubuntu." >&2
        echo "Fix inside proot Ubuntu, then re-run:" >&2
        echo "  pip3 install --break-system-packages frida==17.31.0" >&2
        exit 1
    fi
    if [ "$_frida_version" != "17.31.0" ]; then
        echo "frida $_frida_version is installed in proot Ubuntu; the toolkit needs 17.31.0." >&2
        echo "Fix inside proot Ubuntu, then re-run:" >&2
        echo "  pip3 install --break-system-packages frida==17.31.0" >&2
        exit 1
    fi
    echo "frida $_frida_version OK (system python3 in proot Ubuntu)."
    exec python3 "$_script" "$@"
' _ "$REPO_DIR" "$STAGING_OK" "$SCRIPT" "$@"
