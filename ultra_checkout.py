"""Ultra one-shot bundle checkout: Pro free trials + one paid Ultra, reviewed.

Mirrors the source archive's ``ultra_stack.py`` flow:

* query the 17 Pro trial candidates plus the selected Ultra product (30 TB
  ``g1.ai.pro`` or 20 TB ``g1.20tb.v2``);
* consider only the FIRST offer Google Play returns for each product (the
  archive marks a product as seen on its first offer, even if that offer is
  not a free trial);
* keep trials whose FIRST pricing phase is $0, excluding 15/18-month offers
  both by product ID and by computed period (either would fail the whole
  Play checkout);
* sort trials shortest-first with a stable sort, so equal durations keep
  the order Google Play returned, and append the single paid Ultra offer LAST;
* open ONE Google Play checkout with every item, in that order.

Scan opens no checkout. Continue re-queries everything and only launches
when the freshly observed bundle matches the reviewed digest exactly.
No automatic Subscribe action: the user confirms in Google Play.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.metadata
import json
import os
import re
import subprocess
import sys
import traceback

from eplus_transport import on_device_mode
from sku_catalog import CATALOG
from pro_trial_stack import _open_bridge, _close_blocking_apps, period_to_months

FRIDA_REQUIRED = "17.31.0"

ULTRA = CATALOG.plan_a_ultra
ULTRA_LABELS = {sku: label for label, sku in CATALOG.ultra_monthly_products.items()}
# The archive never queries the 15/18-month trial products, and also drops
# any offer whose computed period is 15 or 18 months as a second safeguard.
EXCLUDED_TRIAL_PRODUCTS = frozenset({
    "g1.2tb.ai.15months_eft",
    "g1.2tb.ai.18months_eft",
})
EXCLUDED_MONTHS = frozenset({15.0, 18.0})
TRIAL_PRODUCTS = tuple(product for product in CATALOG.pro_trial_products
                       if product not in EXCLUDED_TRIAL_PRODUCTS)
# The refunds phrase comes first so it stays on one rendered line in the
# approval modal; the terminal preview checks for it verbatim.
WARNING = ("Refunds are not guaranteed. EXPERIMENTAL · PAID Ultra (not free). "
           "Google Play may reject offers or charge the full local price. "
           "Review price and renewal; use only offers you are eligible for.")
# Manual steps after checkout opens, following the archive's instructions.
# Opening checkout is not a purchase; Google Play stays authoritative.
AFTER_LAUNCH = ("Checkout is open on Android; nothing is confirmed yet. Check that every Pro trial "
                "shows a zero price, Ultra is the last item and today's total equals the Ultra price. "
                "Tap Subscribe; if Google Play asks for a payment method, add it first. "
                "Tap Subscribe again on the final confirmation and keep the network connected "
                "until Processing finishes. Then check Google One: the plan should show "
                "Google AI Ultra with a Manage button. Ultra renews monthly at full price.")
SCAN = "EPLUS_ULTRA_SCAN:"
LAUNCHED = "EPLUS_ULTRA_LAUNCHED"
CHANGED = "EPLUS_ULTRA_CHANGED"
ACCOUNT = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,89}")


def phases(row):
    """Require real numeric price, local display price, currency, and period."""
    result = []
    values = row.get("phases")
    if not isinstance(values, list) or not 1 <= len(values) <= 10:
        raise ValueError("Invalid price phases")
    for phase in values:
        amount = phase.get("micros")
        if isinstance(amount, bool) or not re.fullmatch(r"[0-9]{1,20}", str(amount)):
            raise ValueError("Invalid price")
        formatted, currency, period = (phase.get(k) for k in ("formatted", "currency", "period"))
        if (not isinstance(formatted, str) or not 1 <= len(formatted) <= 64
                or any(ord(c) < 32 for c in formatted)
                or not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency)
                or not isinstance(period, str) or not re.fullmatch(r"P[0-9YMWD]{1,20}", period)):
            raise ValueError("Missing local price or period")
        normalized = {"micros": int(amount), "formatted": formatted, "currency": currency, "period": period}
        # Missing cycle information remains unknown; do not invent recurrence.
        if "cycles" in phase:
            cycles = phase["cycles"]
            if type(cycles) is not int or cycles < 0:
                raise ValueError("Invalid billing cycle count")
            normalized["cycles"] = cycles
        result.append(normalized)
    return result


def _safe_offer(row):
    """Return a normalized row with validated phases, or None."""
    if not isinstance(row, dict):
        return None
    if not isinstance(row.get("token"), str) or not row["token"]:
        return None
    try:
        price = phases(row)
    except (ValueError, TypeError, AttributeError):
        return None
    offer = row.get("id") or "(base)"
    if not isinstance(offer, str) or len(offer) > 80 or any(ord(c) < 32 for c in offer):
        return None
    return {"product": row.get("product"), "id": offer, "token": row["token"], "phases": price}


def _archive_first_offer(row):
    """True when the archive would treat ``row`` as a product's first offer.

    ``ultra_stack.scan`` skips rows without a product, token or price phases,
    or whose first-phase price is not numeric; every other row marks its
    product as seen, whether or not it is later used.
    """
    if not isinstance(row, dict) or not row.get("product") or not row.get("token"):
        return False
    values = row.get("phases")
    if not isinstance(values, list) or not values or not isinstance(values[0], dict):
        return False
    try:
        int(values[0].get("micros") or -1)
    except (TypeError, ValueError):
        return False
    return True


def select_offers(rows, product=ULTRA):
    """Build the archive bundle: $0-first-phase trials sorted shortest-first,
    then one paid monthly Ultra offer, last.

    Like the archive, only the first offer Google Play returns for each
    product is considered. Trials are dropped when that offer's first phase
    is not $0, its period is unknown, or its period is 15/18 months. Ultra
    must be the first valid one-phase paid P1M offer of the selected product.
    Raises ValueError when no such Ultra offer is observed.
    """
    if product not in ULTRA_LABELS or not isinstance(rows, list):
        raise ValueError("Invalid catalog")
    trials, ultra, seen = [], None, set()
    for row in rows:
        if not _archive_first_offer(row):
            continue
        prod = row["product"]
        if prod == product:
            # Fail closed on unexpected Ultra pricing: take the first offer
            # that is a regular paid monthly plan and ignore the rest.
            safe = _safe_offer(row)
            if ultra is None and safe is not None and len(safe["phases"]) == 1 \
                    and safe["phases"][0]["period"] == "P1M" and safe["phases"][0]["micros"] > 0:
                ultra = {**safe, "months": 1.0}
            continue
        if prod not in TRIAL_PRODUCTS or prod in seen:
            continue
        seen.add(prod)
        safe = _safe_offer(row)
        if safe is None:
            continue
        first = safe["phases"][0]
        months = period_to_months(first["period"])
        if first["micros"] != 0 or months <= 0:
            continue
        if any(abs(months - excluded) < 0.01 for excluded in EXCLUDED_MONTHS):
            continue
        trials.append({**safe, "months": months})
    if ultra is None:
        raise ValueError("No paid Ultra monthly offer")
    # Stable sort, as in the archive: equal durations keep Google Play's order.
    trials.sort(key=lambda item: item["months"])
    return trials + [ultra]


# Descriptive alias: this selector returns the full bundle.
select_bundle = select_offers


def query_products(product=ULTRA):
    """Products queried for one bundle scan, in the archive's order."""
    return list(TRIAL_PRODUCTS) + [product]


def public_rows(rows):
    return [{"product": r["product"], "offer": r["id"], "phases": r["phases"],
             "months": round(r["months"], 2)} for r in rows]


def approval_digest(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _validate_public(row, *, ultra):
    if not isinstance(row, dict) or not isinstance(row.get("offer"), str):
        return None
    try:
        price = phases(row)
    except (ValueError, TypeError, AttributeError):
        return None
    months = period_to_months(price[0]["period"])
    if ultra:
        if len(price) != 1 or price[0]["period"] != "P1M" or price[0]["micros"] <= 0:
            return None
        months = 1.0
    else:
        if price[0]["micros"] != 0 or months <= 0:
            return None
        if any(abs(months - excluded) < 0.01 for excluded in EXCLUDED_MONTHS):
            return None
    return {"product": row["product"], "offer": row["offer"], "phases": price,
            "months": round(months, 2)}


def parse_scan(output):
    for line in reversed(str(output).splitlines()):
        if line.startswith(SCAN):
            try:
                data = json.loads(line[len(SCAN):])
                if not isinstance(data, list) or not 1 <= len(data) <= len(TRIAL_PRODUCTS) + 1:
                    return None
                ultra_row = data[-1]
                if not isinstance(ultra_row, dict) or ultra_row.get("product") not in ULTRA_LABELS:
                    return None
                ultra = _validate_public(ultra_row, ultra=True)
                if ultra is None:
                    return None
                trials, seen, last_months = [], set(), 0.0
                for raw in data[:-1]:
                    if not isinstance(raw, dict) or raw.get("product") not in TRIAL_PRODUCTS \
                            or raw.get("product") in seen:
                        return None
                    trial = _validate_public(raw, ultra=False)
                    if trial is None or trial["months"] < last_months:
                        return None
                    seen.add(trial["product"])
                    last_months = trial["months"]
                    trials.append(trial)
                return trials + [ultra]
            except (ValueError, TypeError, AttributeError):
                return None
    return None


def _review_period(period):
    units = {"Y": "year", "M": "month", "W": "week", "D": "day"}
    parts = re.findall(r"(\d+)([YMWD])", period)
    if not parts or "P" + "".join(n + unit for n, unit in parts) != period:
        return period
    return " ".join(f"{int(n)} {units[unit]}{'s' if int(n) != 1 else ''}" for n, unit in parts)


def review_text(rows, account):
    ultra = rows[-1]
    trials = rows[:-1]
    price = ultra["phases"][0]
    label = ULTRA_LABELS[ultra["product"]]
    # Keep this short: the approval modal only shows the first screenful
    # before scrolling, and the terminal preview checks the warning is visible.
    lines = [WARNING, f"Account: {account}",
             f"Ultra {label}: {price['formatted']} ({price['currency']}) per month — added last.",
             f"Estimated due today: {price['formatted']} ({price['currency']}). Confirm actual total in Google Play."]
    if trials:
        lines.append(f"Pro free trials in this checkout ({len(trials)}, $0 today):")
        for trial in trials:
            first = trial["phases"][0]
            line = f"- {trial['product']}: {_review_period(first['period'])} · {first['formatted']}"
            for phase in trial["phases"][1:]:
                cycles = phase.get("cycles")
                recurrence = f" × {cycles}" if cycles else ""
                line += f"; then {phase['formatted']} ({phase['currency']}) / {_review_period(phase['period'])}{recurrence}"
            lines.append(line)
    else:
        lines.append("Ultra only; no eligible Pro trials observed.")
    lines.append("Confirm in Google Play: its total and renewal date are authoritative. "
                 "Continue only opens checkout.")
    return "\n".join(lines)


def _ensure_pinned_frida() -> None:
    """Require Frida 17.31.0 before importing frida.

    On-device the installed client is never reinstalled or downgraded: the
    phone already runs frida 17.31.0 in proot Ubuntu, and a pip reinstall
    could replace it with a build that no longer matches the running
    frida-server. A mismatch fails closed with a manual-fix message.
    On a PC the previous behaviour is kept (pip-install the pin so Windows
    never os.execv()s mid-pipe).
    """
    try:
        installed = importlib.metadata.version("frida")
    except importlib.metadata.PackageNotFoundError:
        installed = ""
    if installed == FRIDA_REQUIRED:
        return
    if on_device_mode():
        raise RuntimeError(
            "Frida client mismatch on-device: installed is "
            f"{installed or 'not installed'}; expected {FRIDA_REQUIRED}. "
            "The toolkit never reinstalls Frida on-device. Install the matching "
            f"client in proot Ubuntu yourself and retry: "
            f"python3 -m pip install frida=={FRIDA_REQUIRED}")
    if "frida" in sys.modules:
        return
    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
         "--no-cache-dir", f"frida=={FRIDA_REQUIRED}"],
        capture_output=True, text=True, errors="replace", timeout=240, check=False,
    )
    importlib.invalidate_caches()
    try:
        installed = importlib.metadata.version("frida")
    except importlib.metadata.PackageNotFoundError:
        installed = ""
    if result.returncode or installed != FRIDA_REQUIRED:
        raise RuntimeError("Frida 17.31.0 installation failed.")


def run(serial, account, *, product=ULTRA, approved=None, bridge_factory=_open_bridge, prepare=None):
    if product not in ULTRA_LABELS or not SERIAL.fullmatch(serial) or not ACCOUNT.fullmatch(account):
        print("[X] A valid Android device, Google Play account and Ultra plan are required.")
        return 1
    try:
        if bridge_factory is _open_bridge:
            _ensure_pinned_frida()
        if prepare:
            prepare(serial)
        with bridge_factory(serial, account) as bridge:
            rows = select_offers(bridge.query(query_products(product)), product)
            public = public_rows(rows)
            if approved is None:
                print(SCAN + json.dumps(public, ensure_ascii=True))
                return 0
            if approved != approval_digest(public):
                print(CHANGED)
                return 2
            result = bridge.launch({"action": "launch", "stage": "ultra-stack",
                                    "oldToken": "", "items": [{"product": r["product"],
                                    "offerToken": r["token"], "keep": False} for r in rows],
                                    "expectedProducts": [r["product"] for r in rows]}) or {}
            if type(result.get("code")) not in (int, str) or result["code"] not in (0, "0"):
                print("EPLUS_ISSUE:billing_flow_error", flush=True)
                raw_code = result.get("code")
                code_text = (str(raw_code) if type(raw_code) in (int, str)
                             and re.fullmatch(r"-?[0-9]{1,6}", str(raw_code)) else "unknown")
                print(f"[X] Google Play did not open the checkout (code={code_text}).")
                return 1
            print(LAUNCHED)
            return 0
    except SystemExit as exc:
        if "root" in str(exc).lower():
            print("[X] Android root access is unavailable. Enable root in emulator settings and restart.")
        else:
            print("[X] Android preflight stopped before checking offers.")
        return 1
    except Exception as exc:
        # Never print raw bridge exceptions or offer tokens.
        name = type(exc).__name__
        if name == "StateError":
            safe_messages = {
                "Google One did not start.",
                "ADB is unavailable.",
                "The selected Android device is no longer connected.",
                "A selected Google Play account and Android device are required.",
                "Could not read the active Google Play account.",
                "Could not verify the active Google Play account.",
                "Play Store is using a different account than the one selected.",
            }
            message = str(exc)
            if message not in safe_messages:
                message = "Ultra offer or checkout could not be verified. Check Google Play before retrying."
            print(f"[X] {message}")
        elif name == "UserAborted":
            print("[X] The operation was cancelled. Check Google Play before retrying.")
        elif isinstance(exc, ValueError) and str(exc) == "No paid Ultra monthly offer":
            label = ULTRA_LABELS.get(product, "").strip()
            plan = f"Ultra {label}" if label else "Ultra"
            print(f"[X] No paid monthly {plan} offer was returned by Google Play.")
        elif isinstance(exc, RuntimeError) and str(exc).startswith("Frida client mismatch on-device"):
            print(f"[X] {exc}")
        elif isinstance(exc, RuntimeError) and str(exc) == "Frida 17.31.0 installation failed.":
            print("[X] Frida 17.31.0 could not be installed. Check pip/network or run: python -m pip install frida==17.31.0")
        else:
            # Never print raw bridge exceptions or offer tokens: the type
            # names the failing step without leaking private text.
            print(f"[X] Ultra offer or checkout could not be verified "
                  f"({type(exc).__name__}).")
            if os.environ.get("EPLUS_DEBUG") == "1":
                traceback.print_exc()
        return 1


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description=WARNING)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--account", required=True)
    parser.add_argument("--product", choices=tuple(ULTRA_LABELS), default=ULTRA)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--scan", action="store_true")
    mode.add_argument("--approve", metavar="REVIEW_DIGEST")
    args = parser.parse_args()
    if args.approve is not None and not re.fullmatch(r"[0-9a-f]{64}", args.approve):
        parser.error("Invalid review digest")
    return run(args.serial, args.account, product=args.product, approved=args.approve, prepare=_close_blocking_apps)


if __name__ == "__main__":
    raise SystemExit(main())
