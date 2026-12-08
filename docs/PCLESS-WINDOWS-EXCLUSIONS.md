# Windows-only files excluded from the on-device path (PC-less Step 4)

On the phone there is no Windows host, no MuMu emulator and no PowerShell:
the phone itself is the device, reached on-device via root (`su -c`) and the
pseudo-serial `local` (`eplus_transport.py`, `EPLUS_ON_DEVICE=1`). The files
below are therefore **excluded from the on-device path** — never imported,
executed, or offered by any on-device entry point.

## Decision: leave in place, exclude by guard — do not delete

Every file below was deliberately **left in the repository**, not deleted.
Each one is still used on Windows (or macOS) and/or is required by the
offline test suite, so deleting it would break other platforms and the
suite itself:

- `tests/test_repository_layout.py` requires `run-all.ps1`,
  `setup_env.py`, `legacy/windows/*.bat` and
  `tools/windows/setup-environment.bat` to exist.
- `tests/test_runtime_lookup.py` imports `setup_env`.
- `tests/test_tui.py` exercises the MuMu and `setup_env` flows.
- `tests/test_author_steps.py` reads `scripts/user-errors.ps1`.
- `run-all.ps1` dot-sources `scripts/user-errors.ps1`.
- `tests/test_maintainer_docs.py` requires the PowerShell tests to be
  mentioned in the docs.

Exclusion is therefore enforced by the platform guards and by
`tests/test_pcless_step4.py`, not by deletion. Verified clean: the
on-device entry points `eplus.py`, `eplus_transport.py` and `run-termux.sh`
contain no reference to any file in this table (no `mumu_remote`,
`setup_env`, `run-all`, `.ps1`, `.bat`, or `os.startfile`).

## Per-file decisions

| File | Why it is Windows-only (evidence) | On-device replacement |
|---|---|---|
| `setup_env.py` | Hardcoded MuMu `C:\Program Files\Netease\...` adb paths, downloads `platform-tools-latest-windows.zip`, uses `%LOCALAPPDATA%`. Whole file is Windows setup. | Never run on-device. On-device setup is `run-termux.sh` + proot Ubuntu (system python3 directly, no `.venv`; frida-tools already installed globally in proot). Its Frida pin is already `17.31.0` (Step 3). The TUI runs it only when `not native_mode` (`tui.py:2579`); on Linux/macOS `native_mode` is True, so it is never reached there. |
| `mumu_remote.py` | Drives `MuMuManager.exe` under `ProgramFiles` / `D:/Program Files`. MuMu is a Windows emulator. | Nothing: the phone *is* the device, no emulator. The TUI "Start MuMu" button renders only on `win32` (`tui.py:410`) and its worker import lives behind that button. |
| `run-all.ps1` | Windows PowerShell entrypoint (`#Requires -Version 5.1`, `-Step` / `-StartMumu` flags). | `run-termux.sh` (on-device) / `run-linux.sh` (Linux). The TUI reaches it only through the PowerShell bridge in `tui_core.py`, which is now unreachable on Linux/macOS (see below). |
| `legacy/windows/00-environment-check.bat`, `01-list-offers.bat`, `02-pro-12-months.bat`, `03-pro-add-6-months.bat`, `04-pro-add-6-months-again.bat`, `05-pro-alternative-6-months.bat` (+ `README.md`) | Retired Windows paid shortcuts; the `02`-`05` checkouts are retired upstream and refuse to run. | None; never executed on-device. |
| `tools/windows/setup-environment.bat` | Windows setup wrapper that calls `setup_env.py`. | `run-termux.sh` (see `setup_env.py` row). |
| `scripts/user-errors.ps1` | PowerShell error catalog, dot-sourced by `run-all.ps1`. | Not used on-device; the Python `tui_core.py` messages cover the same failures. |
| `tests/test_report_identity.ps1`, `tests/test_terminal_prompts.ps1`, `tests/test_user_errors.ps1` | PowerShell tests for Windows CI. (Note: a fourth file, `test_windows_encoding.ps1`, named in the Phase 1 report does not exist in this repo.) | Python equivalents exist under `tests/` (e.g. `test_report_identity.py`). |
| `ePlus-AI-Toolkit.command` | macOS Finder launcher that opens `run-macos.sh`. | `run-termux.sh` on-device; `run-linux.sh` on Linux. Harmless on-device (a macOS-only launcher is never executed by the toolkit). |

## TUI guards verified (no change needed)

- `tui.py:410` — "Start MuMu" button yielded only when
  `sys.platform == "win32"`.
- `tui.py:481` — `setup_env.connect_emulator` imported only inside a
  `sys.platform == "win32"` branch of the retry worker.
- `tui.py:1046` — account "remove" offered only when
  `sys.platform == "win32"` (`can_remove`).
- `tui.py:1106` — `_manage_android_accounts` returns early unless
  `sys.platform == "win32"`.
- `tui.py:2579` — `setup_env.py` runs only when `not native_mode`;
  `native_mode` is True on Linux and macOS (`tui.py:718`).

## PowerShell bridge fall-through fixed (`tui_core.py`)

`command_for_step()` routed Linux/macOS to `macos_runner.py` only when
`shell is None`; a caller passing an explicit `shell=` on Linux fell
through to the `powershell.exe`/`pwsh` + `run-all.ps1` branch. That path
was latent — the only production caller (`tui.py:2604`, `run_stage`)
never passes `shell` — but it was a real fall-through in the code. Step 4
makes the POSIX branch unconditional: Linux and macOS always use
`macos_runner.py`, and the PowerShell branch is reachable only on
Windows. `tests/test_pcless_step4.py` pins this for all steps 0-4.

## `plan_a_launcher.py` fixes (Step 4)

- **Removed stages `menu`, `envcheck`, `docs`.** They referenced
  `plan_a_menu.py`, `plan_a_envcheck.py` and the Chinese-language guide
  file, none of which exists in any commit in this repo's history
  (`git log --all` and `git ls-tree -r 0319f0e` return nothing for them),
  so they could not be restored — only removed. The stages are now
  rejected by `argparse` with a clear message.
- **`os.startfile()` removed** with `stage_docs` (Windows-only API).
- **`stage_cleanup` rewritten onto `LocalTransport`.** The old code
  imported the never-existent `plan_a_envcheck` and killed frida
  processes over `adb` (line 195). It now goes through
  `plan_a_device.sh()` / `kill_frida_processes()`, asks for explicit
  confirmation first, and on-device the frida kill is **disabled**:
  only `/data/local/tmp/plan_a_library_live.db` is removed, because the
  running frida-server 17.31.0 is never touched (Step 3 rule). On a PC
  the kill still runs after confirmation.
- **Stale `.bat` pointers fixed.** Messages pointed at Chinese-named
  `.bat` launchers that do not exist in the repo; they now point at
  `python plan_a_launcher.py --stage <stage>`. `stage_selftest` now
  compiles the three remaining files instead of five.
- Untouched: `inspect` / `auto` / `initial` / `add-ultra` /
  `strip-base`, the alias/state handling, and all approval gates,
  `wait_human()`, checkout flow and offer parsing (those live in
  `multiline_ultra.py` / `ultra0.py`, not in this launcher).
