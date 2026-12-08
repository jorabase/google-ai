#!/bin/sh
# Stage the billing module APKs onto the Android host /data/local/tmp.
#
# Runs in Termux, OUTSIDE proot, with real Android root (su). This is the
# only supported way to get the modules onto the host path on-device:
#
#   * Inside proot the guest /data/local/tmp is the Ubuntu rootfs's own
#     directory, NOT the host's, and proot fakes uid 0 — so a push from
#     inside proot can never reach the host path (see ultra0.py
#     ensure_module_apk and eplus_transport.LocalTransport).
#   * run-termux.sh calls this script before entering proot; ultra0.py
#     trusts the marker files it writes (see below).
#
# Usage (from the repo dir in Termux, outside proot):
#   sh ./scripts/stage-module-host.sh            # stage all modules
#   sh ./scripts/stage-module-host.sh --dry-run  # print what would be done
#
# Modules staged (source -> host target):
#   module_521.apk                 <- assets/modules/module_521.b64 (decoded)
#   module_910.apk                 <- modules/module_910.apk
#   eplus-plan-a-catalog-910.apk   <- modules/module_910.apk
# (module_910.apk is the FridaBridge default remote name in
# multiline_ultra.py; eplus-plan-a-catalog-910.apk is the name
# ultra0.list_plan_a_catalog uses. Same source file, both names.)
#
# Idempotent: a module whose host copy already matches the local source
# (size, and SHA-256 when sha256sum is available under su) is skipped.
# When no hash tool exists under su, verification falls back to size
# only and says so. After copying, the host file is verified with
# `su -c 'ls -l ...'` and the script fails loudly if it is not visible
# from the host.
#
# Marker files: <repo>/.staged/<name>.staged (name/size/sha256). The repo
# dir in Termux home is shared with the proot guest, so ultra0.py can
# trust them. Markers are per-phone runtime state (see .gitignore).
#
# Read-only-safe: no checkout, no Frida interaction, no network.
# Environment overrides (tests only): EPLUS_TERMUX_HOME.
#
# NOTE: this script is invoked via `sh` (not ./) by run-termux.sh, so it
# works even if the executable bit is lost on upload.

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
TERMUX_HOME=${EPLUS_TERMUX_HOME:-/data/data/com.termux/files/home}
STAGE_DIR="$TERMUX_HOME/.eplus-module-stage"
STAGED_DIR="$REPO_DIR/.staged"
DRY_RUN=0

if [ "${1:-}" = "--dry-run" ]; then
    DRY_RUN=1
elif [ $# -gt 0 ]; then
    echo "Usage: sh $0 [--dry-run]" >&2
    exit 2
fi

# --- Refuse to run inside proot (guest rootfs, fake root) -----------------
if [ -n "${PROOT_TMP_DIR:-}" ] || env | grep -q '^PROOT_' || [ -e /.proot ]; then
    echo "ERROR: scripts/stage-module-host.sh must run in Termux, not inside proot." >&2
    echo "You are inside the Ubuntu proot guest (proot fake root cannot reach the host /data)." >&2
    echo "Exit proot and run this script from Termux instead." >&2
    exit 2
fi
if [ ! -d "$TERMUX_HOME" ]; then
    echo "ERROR: Termux home ($TERMUX_HOME) is not visible." >&2
    echo "Run this script in Termux on the phone, outside proot." >&2
    exit 2
fi
if [ "$DRY_RUN" -eq 0 ] && ! command -v su >/dev/null 2>&1; then
    echo "ERROR: 'su' not found — the phone must be rooted for host-side staging." >&2
    exit 2
fi

# --- Helpers ---------------------------------------------------------------
# Print "<size> <sha256-or-empty>" for a local file.
file_size_sha() {
    _size=$(stat -c %s "$1" 2>/dev/null || stat -f %z "$1" 2>/dev/null || echo "")
    if command -v sha256sum >/dev/null 2>&1; then
        _sha=$(sha256sum "$1" | cut -d' ' -f1)
    else
        _sha=""
    fi
    echo "$_size $_sha"
}

# True when the marker file matches this module (name/size/sha256).
marker_matches() {
    _marker=$1; _name=$2; _size=$3; _sha=$4
    [ -f "$_marker" ] || return 1
    _m_name=$(sed -n 's/^name=//p' "$_marker" | head -n 1)
    _m_size=$(sed -n 's/^size=//p' "$_marker" | head -n 1)
    _m_sha=$(sed -n 's/^sha256=//p' "$_marker" | head -n 1)
    [ "$_m_name" = "$_name" ] || return 1
    [ "$_m_size" = "$_size" ] || return 1
    if [ -n "$_sha" ] && [ -n "$_m_sha" ]; then
        [ "$_m_sha" = "$_sha" ] || return 1
    fi
    return 0
}

write_marker() {
    _marker=$1; _name=$2; _size=$3; _sha=$4
    mkdir -p "$STAGED_DIR"
    {
        echo "name=$_name"
        echo "size=$_size"
        echo "sha256=$_sha"
    } > "$_marker"
}

# True when the host file already matches (size, and SHA-256 when a hash
# tool is available under su). Never fails the script: an unreadable
# host file just means "not staged".
#
# The size/hash checks run UNDER su, so their tools must be resolved
# there: Android root's $PATH has no Termux usr/bin, and a hash tool
# must be probed under su — checking `command -v sha256sum` in the
# Termux shell (as before) is not enough, because sha256sum may be
# absent from the root shell even when it exists in Termux. A
# missing/unusable tool is NOT a content mismatch: it falls back to
# size-only verification with a printed note, instead of failing the
# whole staging right after a fresh copy of the same bytes.
host_matches() {
    _target=$1; _size=$2; _sha=$3
    # Size: toybox stat first (absolute, then bare), then wc -c as a
    # fallback. Keep only digits so a stray su banner cannot corrupt it.
    _h_size=$(su -c "/system/bin/stat -c %s $_target 2>/dev/null || stat -c %s $_target 2>/dev/null || /system/bin/wc -c < $_target 2>/dev/null || wc -c < $_target 2>/dev/null" 2>/dev/null | tr -dc '0-9' || true)
    case "$_h_size" in
        '') return 1 ;;
    esac
    [ "$_h_size" = "$_size" ] || return 1
    if [ -n "$_sha" ]; then
        _h_sha=$(su -c "/system/bin/sha256sum $_target 2>/dev/null || sha256sum $_target 2>/dev/null" 2>/dev/null | cut -d' ' -f1 || true)
        case "$_h_sha" in
            '')
                echo "note: sha256sum is not available under su; verifying $_target by size only"
                ;;
            *[!0-9a-f]*)
                echo "note: could not read a hash for $_target under su; verifying by size only"
                ;;
            *)
                [ "$_h_sha" = "$_sha" ] || return 1
                ;;
        esac
    fi
    return 0
}

# Stage one module. $1 = remote name, $2 = source kind (b64|file), $3 = source path.
stage_one() {
    _name=$1; _kind=$2; _src=$3
    _target="/data/local/tmp/$_name"
    _staged="$STAGE_DIR/$_name"
    _marker="$STAGED_DIR/$_name.staged"

    if [ ! -f "$_src" ]; then
        echo "ERROR: module source not found: $_src" >&2
        exit 1
    fi

    # Local size/sha of the bytes that will be staged.
    if [ "$_kind" = "b64" ]; then
        _tmp=$(mktemp "${TMPDIR:-/tmp}/eplus-stage.XXXXXX")
        base64 -d "$_src" > "$_tmp"
        _info=$(file_size_sha "$_tmp")
        rm -f "$_tmp"
    else
        _info=$(file_size_sha "$_src")
    fi
    _size=${_info%% *}
    _sha=${_info#* }

    if marker_matches "$_marker" "$_name" "$_size" "$_sha"; then
        echo "already staged, skipping: $_name ($_target, $_size bytes)"
        return 0
    fi

    if [ "$DRY_RUN" -eq 1 ]; then
        echo "would stage $_name from $_src to $_target ($_size bytes)"
        echo "  su -c 'mkdir -p /data/local/tmp && cp $_staged $_target && chmod 644 $_target'"
        return 0
    fi

    if host_matches "$_target" "$_size" "$_sha"; then
        echo "already staged on host, skipping copy: $_name ($_target, $_size bytes)"
        write_marker "$_marker" "$_name" "$_size" "$_sha"
        return 0
    fi

    mkdir -p "$STAGE_DIR"
    if [ "$_kind" = "b64" ]; then
        base64 -d "$_src" > "$_staged"
    else
        cp "$_src" "$_staged"
    fi
    su -c "mkdir -p /data/local/tmp && cp $_staged $_target && chmod 644 $_target"

    # Verify from the host side; fail loudly if the file is not visible.
    if ! su -c "ls -l $_target" >/dev/null 2>&1; then
        echo "ERROR: $_target is not visible on the host after staging." >&2
        echo "Check root access (su) and re-run this script." >&2
        exit 1
    fi
    if ! host_matches "$_target" "$_size" "$_sha"; then
        echo "ERROR: $_target on the host does not match the staged source." >&2
        exit 1
    fi
    write_marker "$_marker" "$_name" "$_size" "$_sha"
    echo "staged: $_name -> $_target ($_size bytes)"
}

stage_one "module_521.apk" "b64" "$REPO_DIR/assets/modules/module_521.b64"
stage_one "module_910.apk" "file" "$REPO_DIR/modules/module_910.apk"
stage_one "eplus-plan-a-catalog-910.apk" "file" "$REPO_DIR/modules/module_910.apk"

echo "Host staging complete."
