# PC-less operation (phone + Muse Cloud Linux)

PC-less instructions for the ePlus port: run read-only diagnostics
with no Windows/Linux PC, from an Android 13 phone (not rooted) with
Termux + Wireless ADB, or on Muse Cloud Linux, with an optional
Mobile-to-Cloud bridge. See `PORTING-NOTE.md` for the port's origin
and scope. Diagnostics only: never starts a checkout, never bypasses
eligibility, and never handles credentials.


No PC is needed for read-only diagnostics. Run the PC-less port either on
Muse Cloud Linux (the Linux host for this repository) or directly on the
Android phone with Termux and Wireless ADB. Both paths are diagnostics
only: they never start a checkout, never bypass eligibility, and never
handle credentials.

> [!CAUTION]
> A detected offer does **not** prove eligibility, and a **$0 first phase
> proves nothing** about a free subscription. Only the official Google Play
> subscriptions screen confirms a subscription. Check the account, amount
> due and renewal date on Android before confirming anything.

### Run on Muse Cloud Linux

Mock mode needs no device and no ADB, and is the safe first check:

```sh
python3 eplus.py --read-only --mock --format json
```

Real mode inspects a connected device instead of mock data:

```sh
python3 eplus.py --read-only --format json
```

Real mode on the cloud host needs ADB to reach the phone, for example
through a reachable Wireless ADB port. Point it at ADB with `--adb-path`
or the `ADB_PATH` environment variable. Without ADB it exits with code 2.
Add `--dry-run` to print the planned commands without running them.

### Run on Android without a PC

1. Install **Termux** (from F-Droid) and install Python, Git and ADB
   inside it:
   ```sh
   pkg install python git android-tools
   ```
2. On the phone, open **Developer options > Wireless debugging** and turn
   it on. Pair and connect ADB over the loopback address using the ports
   shown on that screen:
   ```sh
   adb pair 127.0.0.1:<pairing-port>
   adb connect 127.0.0.1:<port>
   ```
   Confirm the phone shows as `device` (not `offline` or `unauthorized`)
   with `adb devices`.
3. Clone this repository in Termux and run the read-only launcher:
   ```sh
   git clone https://github.com/jorabase/google-ai.git
   cd google-ai
   sh run-termux.sh --read-only
   ```

### Mobile + Cloud bridge

The bridge lets the phone send a redacted diagnostics report to the cloud
host, where a dashboard shows it. Start the bridge server from the
repository root on the cloud host:

```sh
python3 -m bridge.server
```

Open the dashboard at the host and port the server prints on startup, and
check its health at `GET /api/v1/status`. To send a report from the phone
or the cloud host, point the diagnostics run at the bridge:

```sh
python3 eplus.py --read-only --bridge-url http://<cloud-host>:<port>
```

Set `EPLUS_BRIDGE_TOKEN` on the server to require a bearer token for
uploads; the client then sends the same token, and uploads without it are
rejected with `401`. Never put a real token, email, or device identifier
in a report, a log, or a shared file.

### Troubleshooting

- **Exit code 2:** no ADB found or no device connected. Check `adb
  devices`, reconnect Wireless ADB, and accept the authorization prompt
  on the phone.
- **Device shows `unauthorized`:** accept the debugging prompt on the
  phone, then run `adb devices` again.
- **Device shows `offline`:** turn Wireless debugging off and on again,
  then reconnect.
- **Frida is reported unavailable:** diagnostics continue without it.
  Frida is optional for the read-only checks.
- **Mock mode works but real mode finds nothing:** the cloud host cannot
  reach the phone's ADB port. Use mock mode, or run on the phone in
  Termux instead.

### Limitations

- **Android 13, non-rooted phone: diagnostics only.** There is no billing
  path from the PC-less port: no checkout, no subscription change, and no
  eligibility bypass.
- **What needs root or local Android:** Frida injection and on-device
  Google Play queries need a rooted or local Android environment. The
  cloud host only runs mock diagnostics, remote-ADB diagnostics, and the
  bridge dashboard.
- **Frida 16.5.9 is blocked on Android 16+.** On Android 16 and later,
  Frida-based checks are unavailable even on a rooted device.
- Passing CI does not prove hardware compatibility or subscription
  eligibility.

### GitHub Actions

The **Diagnostics** workflow (`.github/workflows/diagnostics.yml`) runs
on push to `main` and on manual dispatch. It lints the PC-less port with
Ruff, runs the offline pytest suite, runs mock diagnostics, verifies that
real mode fails without ADB, and uploads only the redacted mock JSON as an
artifact (kept 7 days). It never connects to a device, never checks out,
and uses no secrets.

*Translators: this section is new in the English source. The nine
localized READMEs will be updated in a follow-up, because
`tests/test_readme_source_parity.py` requires them to track `README.md`.*
