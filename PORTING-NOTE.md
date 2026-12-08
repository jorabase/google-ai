# Porting Note — ePlus PC-less Port

This workspace is a **port** derived from the public repository
[`hoangsvit/google-ai`](https://github.com/hoangsvit/google-ai) (ePlus AI
Toolkit), audited at branch `main`, commit
`a495d5b7436ec50b9e7818f5dc773d84e63a593e` (merge PR #158).

- Original attribution is preserved; see `THIRD_PARTY_NOTICES.md` for the
  upstream original (`gylive/google-ultra`) and third-party notices.
- **No `LICENSE` file existed upstream** at the audited commit, so none is
  reproduced here. Do not assume a license for the upstream code; the port's
  new files are documented in `README.md`.
- **No closed-source software is bundled** (no MuMuPlayer, no emulator
  binaries, no prebuilt APKs beyond the upstream tree itself, which is
  unchanged in the baseline commit).
- Target: a PC-less workflow for a user with **no Windows/Linux PC** —
  a **rooted Android 10 cloud phone** (ePhone "Cloud Phone 1"), running
  the toolkit **on-device** in Termux + Ubuntu proot (Python 3.12),
  with Frida 17.31.0 already running on `127.0.0.1:27042`. There is no
  PC host and no ADB link: **the phone IS the device**. On-device
  commands run via root (`su -c`), file transfers use `cp`, and the
  device is addressed by the fixed pseudo-serial `local`.
  ADB-over-TCP is blocked on this phone (adbd never listens on 5555)
  and there is no Wireless debugging, so no Wireless ADB flow is used
  anywhere in the port. An earlier draft of this note described a
  non-rooted Android 13 phone + Wireless ADB; that assumption was wrong
  for this device and has been removed.
- The baseline commit is the audited upstream tree exactly as-is. All
  port changes are uncommitted on top of it, so `git diff` shows exactly
  what the port adds or changes. Nothing in this workspace has been
  committed or pushed to any remote; there is no remote configured.
- PC-less instructions live in `README-PCLESS.md` (kept separate so the
  upstream `README.md` stays byte-identical to the audited tree and the
  README parity tests keep passing).
- Safety: the port is **read-only diagnostics only**. It performs no
  checkout, no purchase, no eligibility bypass, and handles no
  credentials, tokens, cookies, or payment details. An offer being
  visible never proves eligibility — Google determines eligibility, and
  only the official Google Play subscriptions UI confirms a subscription.
