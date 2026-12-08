# PC-less operation (on-device, rooted Android 10 phone)

PC-less instructions for the ePlus port: run read-only diagnostics
with no Windows/Linux PC, directly on a rooted Android 10 cloud phone
(ePhone "Cloud Phone 1") in Termux + Ubuntu proot (Python 3.12), with
Frida 17.31.0 already running on `127.0.0.1:27042`. There is no PC host
and no ADB link: the phone IS the device. On-device commands run via
root (`su -c`), and the device is addressed by the pseudo-serial
`local`. See `PORTING-NOTE.md` for the port's origin and scope.
Windows-only files (`setup_env.py`, MuMu, `.ps1`/`.bat` launchers) are
excluded from the on-device path; see
`docs/PCLESS-WINDOWS-EXCLUSIONS.md` for the per-file decisions.
Diagnostics only: never starts a checkout, never bypasses
eligibility, and never handles credentials.

No PC is needed for read-only diagnostics, and no ADB connection is
needed either. Run the PC-less port on the phone itself, in Termux with
the Ubuntu proot environment. That path is diagnostics only: it never
starts a checkout, never bypasses eligibility, and never handles
credentials.

> [!CAUTION]
> A detected offer does **not** prove eligibility, and a **$0 first phase
> proves nothing** about a free subscription. Only the official Google Play
> subscriptions screen confirms a subscription. Check the account, amount
> due and renewal date on Android before confirming anything.

### Run on Muse Cloud Linux (mock mode only)

Mock mode needs no device and no ADB, and is the safe first check:

```sh
python3 eplus.py --read-only --mock --format json
```

Real-device diagnostics do **not** run from the cloud host: ADB-over-TCP
is blocked on this phone, so the cloud host cannot reach it over ADB.
Run real mode on the phone itself (next section) instead.

### Run on the phone (on-device, no PC, no ADB)

1. Install **Termux** (from F-Droid) and install Python, Git and ADB
   inside it:
   ```sh
   pkg install python git android-tools
   ```
   `android-tools` is only a harmless fallback here: `adb` itself is
   **not** required on-device. All Python work runs inside Ubuntu proot
   (Python 3.12), because Termux Python 3.14 cannot pip-install
   `frida-tools`.
2. Clone this repository in Termux and run the read-only launcher:
   ```sh
   git clone https://github.com/jorabase/google-ai.git
   cd google-ai
   sh run-termux.sh --read-only
   ```
   `run-termux.sh` detects Termux, delegates into Ubuntu proot when
   `proot-distro` is available (installing `python3-venv` /
   `python3-pip`, creating a `.venv`, and installing the pinned
   dependencies), and runs `eplus.py` there with on-device mode on
   (`EPLUS_ON_DEVICE=1`). If proot is absent it falls back to Termux
   `python3` and says so.
3. Or run the diagnostics directly, once the proot environment exists:
   ```sh
   EPLUS_ON_DEVICE=1 python3 eplus.py --read-only --format json
   ```
   Add `--dry-run` to print the planned commands without running them.
   In on-device mode the planned commands use `su -c` with the
   pseudo-serial `local`, and the root check is `su -c id`.

### Mobile + Cloud bridge

The bridge lets the phone send a redacted diagnostics report to the cloud
host, where a dashboard shows it. The bridge is optional: diagnostics
work fully on-device without it. Start the bridge server from the
repository root on the cloud host:

```sh
python3 -m bridge.server
```

Open the dashboard at the host and port the server prints on startup, and
check its health at `GET /api/v1/status`. To send a report from the phone,
point the diagnostics run at the bridge:

```sh
python3 eplus.py --read-only --bridge-url http://<cloud-host>:<port>
```

Set `EPLUS_BRIDGE_TOKEN` on the server to require a bearer token for
uploads; the client then sends the same token, and uploads without it are
rejected with `401`. Never put a real token, email, or device identifier
in a report, a log, or a shared file.

### Troubleshooting

- **Exit code 2:** on-device, no root access (`su -c id` failed) or no
  device found. Check that root is enabled on the phone and that
  `su -c id` prints `uid=0(root)`.
- **Real mode finds nothing:** you are probably not in on-device mode.
  Make sure `EPLUS_ON_DEVICE=1` is set (or pass `--on-device`), and run
  from Termux / proot on the phone itself.
- **Frida is reported unavailable:** diagnostics continue without it.
  Frida is optional for the read-only checks. The working on-device
  setup is frida-server 17.31.0 on `127.0.0.1:27042`; never let the
  toolkit kill or replace that running server.
- **Mock mode works but real mode finds nothing:** real mode only works
  on the phone. The cloud host cannot reach the phone over ADB.

### Limitations

- **Rooted Android 10 phone: diagnostics only.** There is no billing
  path from the PC-less port: no checkout, no subscription change, and no
  eligibility bypass.
- **What needs root or local Android:** Frida injection and on-device
  Google Play queries need the rooted on-device environment. Mock
  diagnostics and the bridge dashboard are all the cloud host runs.
- **Frida 17.31.0 is the version used on-device.** The Frida client and
  server major versions must match: do not mix a 16.x client with the
  17.31.0 server (or the reverse).
- Passing CI does not prove hardware compatibility or subscription
  eligibility.

### GitHub Actions

The **Diagnostics** workflow (`.github/workflows/diagnostics.yml`) runs
on push to `main` and on manual dispatch. It lints the PC-less port with
Ruff, runs the offline pytest suite, runs mock diagnostics, verifies that
real mode fails without ADB in default (non-on-device) mode, and uploads
only the redacted mock JSON as an artifact (kept 7 days). It never
connects to a device, never checks out, and uses no secrets.

*Translators: this section is new in the English source. The nine
localized READMEs will be updated in a follow-up, because
`tests/test_readme_source_parity.py` requires them to track `README.md`.*
