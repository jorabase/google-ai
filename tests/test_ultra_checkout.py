"""Offline regression tests; no real billing or Android interaction."""
import io
import unittest
from contextlib import redirect_stdout
from ultra_checkout import (ULTRA, ULTRA_LABELS, TRIAL_PRODUCTS, query_products, run,
                            parse_scan, approval_digest, LAUNCHED, CHANGED, review_text, AFTER_LAUNCH)
from sku_catalog import CATALOG

ULTRA20 = "g1.20tb.v2"  # listed in the archive notes but never bought by its flow
TRIAL_2M = "g1.2tb.ai.2months_eft"
TRIAL_12M = "g1.2tb.ai.12months_eft"

def trial(product, period, micros=0, token="PRIVATE-TRIAL"):
    return {"product": product, "id": "eft", "token": token,
            "phases": [{"micros": micros, "formatted": "$0.00", "currency": "USD", "period": period},
                       {"micros": 19990000, "formatted": "$19.99", "currency": "USD", "period": "P1M"}]}

def offer(micros=199990000, token="PRIVATE", currency="USD", product=ULTRA):
    return {"product": product, "id": "monthly", "token": token,
            "phases": [{"micros": micros, "formatted": f"${micros / 1000000:.2f}", "currency": currency, "period": "P1M"}]}

class Bridge:
    def __init__(self, rows, code=0):
        self.rows, self.code, self.launched = rows, code, []
        self.queried = []
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def query(self, products):
        self.queried.append(products)
        return self.rows
    def launch(self, message):
        self.launched.append(message)
        return {"code": self.code}

def invoke(bridge, **kwargs):
    with redirect_stdout(io.StringIO()) as out:
        code = run("emulator-5554", "tester@example.com", bridge_factory=lambda *_: bridge, **kwargs)
    return code, out.getvalue()

class UltraCheckoutTests(unittest.TestCase):
    def test_scan_and_approval(self):
        bridge = Bridge([offer()])
        code, output = invoke(bridge)
        self.assertEqual(code, 0)
        self.assertNotIn("PRIVATE", output)
        self.assertEqual(bridge.launched, [])
        rows = parse_scan(output)
        self.assertIsNotNone(rows)
        code, output = invoke(bridge, approved=approval_digest(rows))
        self.assertEqual(code, 0)
        self.assertIn(LAUNCHED, output)
        self.assertEqual(bridge.launched[0]["expectedProducts"], [ULTRA])

    def test_price_change_refuses_checkout(self):
        _, output = invoke(Bridge([offer()]))
        bridge = Bridge([offer(299990000)])
        code, output = invoke(bridge, approved=approval_digest(parse_scan(output)))
        self.assertEqual(code, 2)
        self.assertIn(CHANGED, output)
        self.assertEqual(bridge.launched, [])

    def test_billing_cycles_and_non_month_review(self):
        original = trial(TRIAL_2M, "P1W")
        original["phases"][1]["cycles"] = 3
        code, output = invoke(Bridge([original, offer()]))
        self.assertEqual(code, 0)
        rows = parse_scan(output)
        self.assertEqual(rows[0]["phases"][1]["cycles"], 3)
        review = review_text(rows, "masked")
        self.assertIn("1 week", review)
        self.assertNotIn("0 months", review)
        self.assertIn("$19.99 (USD) / 1 month × 3", review)
        self.assertIn("Estimated due today", review)
        self.assertLess(review.index("Ultra 30 TB:"), review.index("Pro free trials"))
        changed = trial(TRIAL_2M, "P1W")
        changed["phases"][1]["cycles"] = 1
        self.assertNotEqual(approval_digest(rows), approval_digest(parse_scan(invoke(Bridge([changed, offer()]))[1])))

    def test_invalid_price(self):
        for rows in ([], [offer(0)], [offer(currency="")]):
            bridge = Bridge(rows)
            self.assertEqual(invoke(bridge)[0], 1)
            self.assertEqual(bridge.launched, [])

    def test_first_paid_ultra_offer_is_used_like_archive(self):
        bridge = Bridge([offer(token="PRIVATE-FIRST"), offer(299990000, token="PRIVATE-SECOND")])
        code, output = invoke(bridge)
        self.assertEqual(code, 0)
        rows = parse_scan(output)
        self.assertEqual(rows[-1]["phases"][0]["micros"], 199990000)
        invoke(bridge, approved=approval_digest(rows))
        self.assertEqual([item["offerToken"] for item in bridge.launched[0]["items"]], ["PRIVATE-FIRST"])

    def test_non_monthly_ultra_offer_is_never_selected(self):
        intro = {"product": ULTRA, "id": "intro", "token": "PRIVATE-INTRO",
                 "phases": [{"micros": 0, "formatted": "$0.00", "currency": "USD", "period": "P1M"},
                            {"micros": 199990000, "formatted": "$199.99", "currency": "USD", "period": "P1M"}]}
        bridge = Bridge([intro])
        self.assertEqual(invoke(bridge)[0], 1)
        bridge = Bridge([intro, offer()])
        code, output = invoke(bridge)
        self.assertEqual(code, 0)
        self.assertEqual(parse_scan(output)[-1]["offer"], "monthly")

    def test_equal_durations_keep_play_order_like_archive(self):
        student, ai2tb = "g1.play.2tb.ai.student", "g1.ai.2tb.12months_eft"
        bridge = Bridge([trial(student, "P12M"), trial(ai2tb, "P12M"), trial(TRIAL_2M, "P2M"), offer()])
        code, output = invoke(bridge)
        self.assertEqual(code, 0)
        self.assertEqual([row["product"] for row in parse_scan(output)], [TRIAL_2M, student, ai2tb, ULTRA])

    def test_only_first_offer_per_trial_product_counts_like_archive(self):
        paid_first = {"product": TRIAL_2M, "id": "(base)", "token": "PRIVATE-BASE",
                      "phases": [{"micros": 19990000, "formatted": "$19.99", "currency": "USD", "period": "P1M"}]}
        bridge = Bridge([paid_first, trial(TRIAL_2M, "P2M"), trial(TRIAL_12M, "P12M"), offer()])
        code, output = invoke(bridge)
        self.assertEqual(code, 0)
        self.assertEqual([row["product"] for row in parse_scan(output)], [TRIAL_12M, ULTRA])

    def test_after_launch_guidance_matches_archive_steps(self):
        for phrase in ("nothing is confirmed", "Ultra is the last item", "payment method",
                       "Subscribe again", "Processing", "Google AI Ultra", "full price"):
            self.assertIn(phrase, AFTER_LAUNCH)

    def test_failed_launch_not_reported_success(self):
        _, output = invoke(Bridge([offer()]))
        bridge = Bridge([offer()], code=6)
        code, output = invoke(bridge, approved=approval_digest(parse_scan(output)))
        self.assertEqual(code, 1)
        self.assertNotIn(LAUNCHED, output)

    def test_20tb_scan_review_and_separate_checkout(self):
        self.assertEqual(ULTRA_LABELS, {ULTRA: "30 TB", ULTRA20: "20 TB"})
        self.assertEqual(ULTRA, CATALOG.plan_a_ultra)
        bridge = Bridge([trial(TRIAL_2M, "P2M"), offer(product=ULTRA), offer(product=ULTRA20, micros=99990000)])
        code, output = invoke(bridge, product=ULTRA20)
        self.assertEqual(code, 0)
        rows = parse_scan(output)
        self.assertEqual([row["product"] for row in rows], [TRIAL_2M, ULTRA20])
        self.assertIn("Ultra 20 TB: $99.99 (USD) per month — added last.", review_text(rows, "masked"))
        code, output = invoke(bridge, product=ULTRA20, approved=approval_digest(rows))
        self.assertEqual(code, 0)
        self.assertIn(LAUNCHED, output)
        self.assertEqual(bridge.queried, [list(TRIAL_PRODUCTS) + [ULTRA20], list(TRIAL_PRODUCTS) + [ULTRA20]])
        self.assertEqual(bridge.launched[0]["expectedProducts"], [TRIAL_2M, ULTRA20])
        self.assertEqual([item["product"] for item in bridge.launched[0]["items"]], [TRIAL_2M, ULTRA20])

    def test_approval_for_other_ultra_sku_is_rejected(self):
        _, output = invoke(Bridge([offer()]))
        bridge = Bridge([offer(product=ULTRA20, micros=99990000)])
        code, _ = invoke(bridge, product=ULTRA20, approved=approval_digest(parse_scan(output)))
        self.assertEqual(code, 2)
        self.assertEqual(bridge.launched, [])

    def test_bundle_trials_sorted_with_ultra_last(self):
        bridge = Bridge([trial(TRIAL_12M, "P12M"), offer(), trial(TRIAL_2M, "P2M")])
        code, output = invoke(bridge)
        self.assertEqual(code, 0)
        self.assertNotIn("PRIVATE", output)
        rows = parse_scan(output)
        self.assertEqual([row["product"] for row in rows], [TRIAL_2M, TRIAL_12M, ULTRA])
        text = review_text(rows, "masked")
        self.assertIn("Pro free trials in this checkout (2, $0 today)", text)
        self.assertIn("Ultra 30 TB: $199.99 (USD) per month — added last.", text)
        code, output = invoke(bridge, approved=approval_digest(rows))
        self.assertEqual(code, 0)
        launched = bridge.launched[0]
        self.assertEqual(launched["stage"], "ultra-stack")
        self.assertEqual(launched["expectedProducts"], [TRIAL_2M, TRIAL_12M, ULTRA])
        self.assertEqual([item["product"] for item in launched["items"]],
                         [TRIAL_2M, TRIAL_12M, ULTRA])

    def test_bundle_excludes_15_and_18_month_trials(self):
        rows = [trial("g1.2tb.ai.15months_eft", "P15M"),
                trial("g1.2tb.ai.18months_eft", "P18M"),
                trial(TRIAL_12M, "P15M"), trial(TRIAL_2M, "P18M"), offer()]
        bridge = Bridge(rows)
        code, output = invoke(bridge)
        self.assertEqual(code, 0)
        self.assertEqual([row["product"] for row in parse_scan(output)], [ULTRA])
        self.assertNotIn("g1.2tb.ai.15months_eft", TRIAL_PRODUCTS)
        self.assertNotIn("g1.2tb.ai.18months_eft", TRIAL_PRODUCTS)
        self.assertEqual(len(TRIAL_PRODUCTS), 17)

    def test_bundle_excludes_paid_or_duplicate_trials(self):
        rows = [trial(TRIAL_2M, "P2M", micros=100), trial(TRIAL_12M, "P12M"),
                trial(TRIAL_12M, "P12M", token="PRIVATE-DUP"), offer()]
        bridge = Bridge(rows)
        code, output = invoke(bridge)
        self.assertEqual(code, 0)
        self.assertEqual([row["product"] for row in parse_scan(output)], [TRIAL_12M, ULTRA])

    def test_bundle_change_refuses_checkout(self):
        _, output = invoke(Bridge([trial(TRIAL_2M, "P2M"), offer()]))
        bridge = Bridge([trial(TRIAL_2M, "P2M"), trial(TRIAL_12M, "P12M"), offer()])
        code, output = invoke(bridge, approved=approval_digest(parse_scan(output)))
        self.assertEqual(code, 2)
        self.assertIn(CHANGED, output)
        self.assertEqual(bridge.launched, [])

    def test_other_ultra_sku_never_leaks_into_selected_bundle(self):
        bridge = Bridge([offer(product=ULTRA20, micros=99990000)])
        code, output = invoke(bridge)
        self.assertEqual(code, 1)
        self.assertIn("No paid monthly Ultra 30 TB offer", output)
        bridge = Bridge([offer(product=ULTRA20, micros=99990000, token="PRIVATE-20"), offer()])
        code, output = invoke(bridge)
        self.assertEqual(code, 0)
        rows = parse_scan(output)
        self.assertEqual([row["product"] for row in rows], [ULTRA])
        invoke(bridge, approved=approval_digest(rows))
        self.assertEqual(bridge.launched[0]["expectedProducts"], [ULTRA])
        self.assertNotIn("PRIVATE-20", [item["offerToken"] for item in bridge.launched[0]["items"]])
        bridge20 = Bridge([offer()])
        code20, output20 = invoke(bridge20, product=ULTRA20)
        self.assertEqual(code20, 1)
        self.assertIn("No paid monthly Ultra 20 TB offer", output20)
        self.assertIsNone(parse_scan(output.replace(ULTRA, "g1.unknown")))

    def test_unknown_product_is_rejected(self):
        bridge = Bridge([offer()])
        self.assertEqual(invoke(bridge, product="g1.unknown")[0], 1)
        self.assertEqual(bridge.queried, [])

    def test_ensure_pinned_frida_avoids_execv_and_handles_failure(self):
        import importlib.metadata
        from unittest.mock import patch
        import ultra_checkout

        with patch("ultra_checkout.importlib.metadata.version", return_value="17.31.0"), \
             patch("ultra_checkout.subprocess.run") as run_pip:
            ultra_checkout._ensure_pinned_frida()
        run_pip.assert_not_called()

        with patch.dict("sys.modules", {}, clear=False) as modules:
            modules.pop("frida", None)
            with patch("ultra_checkout.importlib.metadata.version",
                       side_effect=[importlib.metadata.PackageNotFoundError, "17.31.0"]), \
                 patch("ultra_checkout.subprocess.run", return_value=type("R", (), {"returncode": 0})()) as run_pip, \
                 patch("ultra_checkout.importlib.invalidate_caches") as inv:
                ultra_checkout._ensure_pinned_frida()
        run_pip.assert_called_once()
        self.assertIn("frida==17.31.0", run_pip.call_args.args[0])
        inv.assert_called_once()

        with patch.dict("sys.modules", {}, clear=False) as modules:
            modules.pop("frida", None)
            with patch("ultra_checkout.importlib.metadata.version",
                       side_effect=importlib.metadata.PackageNotFoundError), \
                 patch("ultra_checkout.subprocess.run", return_value=type("R", (), {"returncode": 1})()):
                with redirect_stdout(io.StringIO()) as out:
                    code = ultra_checkout.run("emulator-5554", "tester@example.com")
        self.assertEqual(code, 1)
        self.assertIn("Frida 17.31.0 could not be installed", out.getvalue())

    def test_safe_error_reporting_for_root_state_and_launch_failures(self):
        from unittest.mock import patch

        class StateError(RuntimeError):
            pass

        class RootExitBridge(Bridge):
            def __enter__(self):
                raise SystemExit("Root is unavailable")

        class StateErrorBridge(Bridge):
            def __enter__(self):
                raise StateError("Google One did not start.")

        class PrivateStateErrorBridge(Bridge):
            def __enter__(self):
                raise StateError("PRIVATE_EMAIL@example.com token=RAW_BRIDGE_TOKEN")

        class UnexpectedErrorBridge(Bridge):
            def __enter__(self):
                raise RuntimeError("SECRET_PATH token=RAW_TOKEN")

        code, out = invoke(RootExitBridge([]))
        self.assertEqual(code, 1)
        self.assertIn("Android root access is unavailable", out)

        code, out = invoke(StateErrorBridge([]))
        self.assertEqual(code, 1)
        self.assertIn("[X] Google One did not start.", out)

        code, out = invoke(PrivateStateErrorBridge([]))
        self.assertEqual(code, 1)
        self.assertNotIn("PRIVATE_EMAIL", out)
        self.assertNotIn("RAW_BRIDGE_TOKEN", out)
        self.assertIn("Ultra offer or checkout could not be verified", out)

        code, out = invoke(UnexpectedErrorBridge([]))
        self.assertEqual(code, 1)
        self.assertNotIn("RAW_TOKEN", out)
        self.assertNotIn("SECRET_PATH", out)
        self.assertIn("Ultra offer or checkout could not be verified", out)

        code, out = invoke(Bridge([]))
        self.assertEqual(code, 1)
        self.assertIn("No paid monthly Ultra 30 TB offer", out)

        _, scan_out = invoke(Bridge([offer()]))
        with patch.object(Bridge, "launch", return_value={"code": 6, "message": "PRIVATE_RAW"}):
            code, out = invoke(Bridge([offer()]), approved=approval_digest(parse_scan(scan_out)))
        self.assertEqual(code, 1)
        self.assertIn("EPLUS_ISSUE:billing_flow_error", out)
        self.assertIn("(code=6)", out)
        self.assertNotIn("PRIVATE_RAW", out)
