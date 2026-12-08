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
# 1 when the billing modules were staged onto the Android host by
# scripts/stage-module-host.sh below (Termux branch only); passed into
# proot so ultra0.py can trust the host-staged markers.
STAGING_OK=0
# Toolkit script to run inside proot (default eplus.py diagnostics).
# --script <file> runs another repo script instead, e.g. --script
# pro_trial_stack.py --scan --serial local --account <email>.
SCRIPT="eplus.py"

# Print $1 single-quoted for safe embedding in a `su -c "..."` string.
_sq() {
    _v=$1
    _v=$(printf '%s' "$_v" | sed "s/'/'\\\\''/g")
    printf "'%s'" "$_v"
}

# True when the proot session can be launched as real Android root:
# host `su` exists in Termux and a trivial proot login under it works.
# Without this, the guest runs as the Termux app user (proot fakes uid 0
# and sets NO_NEW_PRIVS, so setuid elevation is impossible inside proot)
# and Android system commands that need real root (am force-stop,
# uiautomator dump, dumpsys, input) fail even with /system/bin paths.
# The probe uses the ABSOLUTE proot-distro path under su: Android root's
# $PATH does not include Termux's usr/bin, so a bare `proot-distro`
# lookup under su can fail even though the probe below (which tested a
# different invocation) once passed. The probe must test exactly what
# the launcher will run.
_host_root_available() {
    command -v su >/dev/null 2>&1 || return 1
    _pd=/data/data/com.termux/files/usr/bin/proot-distro
    [ -x "$_pd" ] || _pd=proot-distro
    su -c "$_pd login ubuntu -- true" >/dev/null 2>&1
}

# Parse launcher-only flags out of "$@"; the rest is rebuilt into "$@"
# and passed through to the toolkit script inside proot.
# Consumed here, never forwarded to the script:
#   --on-device    on-device mode (already selected by EPLUS_ON_DEVICE=1,
#                  exported in the Termux branch below; eplus.py would
#                  set the same variable from the flag).
#   --script <file>  selects the toolkit script (default eplus.py).
# eplus.py-only flags (--dry-run, --read-only) are forwarded ONLY when
# the selected script is eplus.py: other toolkit scripts (e.g.
# pro_trial_stack.py) reject them in argparse ("unrecognized arguments")
# and crash. They are collected in _eplus_only and appended below.
STAGE_ARGS=""
_rest=""
_eplus_only=""
while [ $# -gt 0 ]; do
    case "$1" in
        --on-device)
            # Launcher-only: drop it.
            shift
            ;;
        --dry-run)
            # Launcher flag AND eplus.py flag: staging honours it, and
            # eplus.py must still receive it (it prints the on-device
            # commands without running them).
            STAGE_ARGS="--dry-run"
            _eplus_only="$_eplus_only $(_sq "$1")"
            shift
            ;;
        --read-only)
            # eplus.py-only flag (read-only is its default); other
            # toolkit scripts reject it in argparse.
            _eplus_only="$_eplus_only $(_sq "$1")"
            shift
            ;;
        --script)
            if [ $# -lt 2 ]; then
                echo "run-termux.sh: --script needs a script file argument." >&2
                exit 2
            fi
            SCRIPT="$2"
            shift 2
            ;;
        *)
            _rest="$_rest $(_sq "$1")"
            shift
            ;;
    esac
done
# eplus.py-only flags reach the script only when it is eplus.py.
if [ "$SCRIPT" = "eplus.py" ]; then
    _rest="$_rest $_eplus_only"
fi
# shellcheck disable=SC2086
eval "set -- $_rest"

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

    # Stage the billing module APKs onto the Android host with real su.
    # This MUST happen here, in Termux outside proot: inside proot the
    # guest /data/local/tmp is the Ubuntu rootfs's own directory, not the
    # host's, so no push from inside proot can ever reach it. Best-effort:
    # if staging fails, ultra0.py will report the precise fix when the
    # module is needed.
    # (--dry-run was already parsed out of "$@" above, into STAGE_ARGS.)
    # A user-asserted EPLUS_MODULES_STAGED=1 means the modules are
    # already on the host (e.g. manually copied with `su -c cp`) — but
    # it does not prove they are. A missing module_910.apk makes the
    # Frida DexClassLoader silently empty, so BillingClient is
    # unresolvable (ClassNotFoundException with an empty DexPathList).
    # The staging script is idempotent: it verifies each host file
    # (size/sha) and skips copying when correct, so re-running it here
    # only repairs a genuinely missing or wrong file. Best-effort: if
    # staging fails, the user-asserted flag still stands (STAGING_OK=1)
    # and the run continues; the hook reports the precise fix if a
    # module is actually needed.
    if [ "${EPLUS_MODULES_STAGED:-}" = "1" ]; then
        echo "note: EPLUS_MODULES_STAGED=1 is set; verifying the billing modules are on the host."
        STAGING_OK=1
        if [ -f "$SCRIPT_DIR/scripts/stage-module-host.sh" ]; then
            if ! sh "$SCRIPT_DIR/scripts/stage-module-host.sh" $STAGE_ARGS; then
                echo "WARNING: host-side module verification failed (see above); continuing with the user-asserted flag."
            fi
        fi
    elif [ -f "$SCRIPT_DIR/scripts/stage-module-host.sh" ]; then
        if sh "$SCRIPT_DIR/scripts/stage-module-host.sh" $STAGE_ARGS; then
            if [ -z "$STAGE_ARGS" ]; then
                STAGING_OK=1
            fi
        else
            echo "WARNING: host-side module staging failed (see above); continuing."
            echo "If ultra0.py later reports the billing module is not staged, run in Termux:"
            echo "  sh $SCRIPT_DIR/scripts/stage-module-host.sh"
        fi
    else
        echo "WARNING: scripts/stage-module-host.sh not found; billing module staging skipped."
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
    if _host_root_available; then
        # Launch proot as real Android root: the guest then runs as uid 0
        # with the su SELinux context, so Android system commands (am,
        # uiautomator dump, dumpsys, input) work with full permissions.
        # Without this the guest runs as the Termux app user and those
        # commands fail even with /system/bin paths (proot fakes uid 0
        # and sets NO_NEW_PRIVS, so setuid elevation is impossible
        # inside proot).
        echo "Root available: launching proot as real Android root (su)."
        # Absolute Termux sh: under su the shell is Android root, whose
        # $PATH has no Termux usr/bin — a bare `sh` resolves to
        # /system/bin/sh (mksh), which is fine for POSIX but differs
        # from the Termux sh the unprivileged path uses. Prefer the
        # Termux sh; fall back to bare `sh` if it is ever missing.
        _termux_sh=/data/data/com.termux/files/usr/bin/sh
        [ -x "$_termux_sh" ] || _termux_sh=sh
        _su_cmd="$_termux_sh $(_sq "$SCRIPT_DIR/scripts/enter-proot.sh") $(_sq "$SCRIPT_DIR") $(_sq "$STAGING_OK") $(_sq "$SCRIPT")"
        for _a in "$@"; do
            _su_cmd="$_su_cmd $(_sq "$_a")"
        done
        su -c "$_su_cmd"
        _rc=$?
        # Best-effort: files the root guest created in the repo (caches,
        # reports) belong to root afterwards; hand them back to
        # the Termux user so later non-root git/python work keeps working.
        su -c "chown -R $(id -u):$(id -g) $(_sq "$SCRIPT_DIR")" >/dev/null 2>&1 || true
        exit $_rc
    fi
    echo "WARNING: 'su' is not available (or a root proot login failed); launching proot unprivileged."
    echo "Android system commands (am, uiautomator, dumpsys, input) will fail;"
    echo "enable root for Termux and re-run this script."
    sh "$SCRIPT_DIR/scripts/enter-proot.sh" "$SCRIPT_DIR" "$STAGING_OK" "$SCRIPT" "$@"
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

exec python3 "$SCRIPT_DIR/$SCRIPT" "$@"
