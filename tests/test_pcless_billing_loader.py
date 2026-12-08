"""Offline regressions for the Frida BillingClient classloader fix.

`pro_trial_stack --scan` died at the Frida boot stage with::

    StateError: boot: Error: java.lang.ClassNotFoundException:
    Didn't find class "com.android.billingclient.api.BillingClient"
    on path: DexPathList[[], nativeLibraryDirectories=[...]]

Root cause, verified from the repo (not from the phone): the staged
``modules/module_910.apk`` DOES contain BillingClient 9.1.0 (dex
parse shows ``Lcom/android/billingclient/api/BillingClient;`` and the
9.1.0 ``SubscriptionProductReplacementParams``), and the identical
DexClassLoader pattern works for ``module_521.apk`` in the same
Google One process via ``query_sku.py``. An empty DexPathList is what
ART reports when the DexClassLoader's dex file is missing on the host:
``DexPathList`` skips missing files silently. The file was never
verified on the host because host-side staging had failed earlier and
``EPLUS_MODULES_STAGED=1`` made ``run-termux.sh`` skip staging (and
verification) entirely.

Fix (two parts, both covered here):

1. ``multiline_ultra.py`` FRIDA_JS boot resolves BillingClient with a
   fallback chain: the staged module_910 dex first, then the host
   app's own classloader (Google One bundles Play Billing). Every
   later ``L(...)`` uses the resolved ``billingLoader``, and a boot
   failure names the host module files and whether each is present,
   with the staging command to repair it.
2. ``run-termux.sh`` no longer skips staging under
   ``EPLUS_MODULES_STAGED=1``: the staging script is idempotent (it
   verifies each host file and only copies when missing or wrong), so
   re-running it repairs a missing module_910.apk. A staging failure
   still never clears the user-asserted flag.

The Node tests run the real FRIDA_JS against a mocked Java bridge
(skip when ``node`` is unavailable). Nothing here connects to a
device, Frida or Google Play.
"""
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import multiline_ultra

FRIDA_JS = multiline_ultra.FRIDA_JS

_NODE_DRIVER = r"""
// Mock Frida Java bridge + driver for the FRIDA_JS loader-resolution
// scenarios. Env: DEX_HAS_BILLING, APP_HAS_BILLING, FILE_910, FILE_521,
// SIZE_910, SIZE_521, FRIDA_JS_PATH.
const DEX_HAS_BILLING = process.env.DEX_HAS_BILLING === "1";
const APP_HAS_BILLING = process.env.APP_HAS_BILLING === "1";
const FILE_EXISTS = {
  "/data/local/tmp/module_910.apk": process.env.FILE_910 === "1",
  "/data/local/tmp/module_521.apk": process.env.FILE_521 === "1",
};
const FILE_SIZE = {
  "/data/local/tmp/module_910.apk": Number(process.env.SIZE_910 || 0),
  "/data/local/tmp/module_521.apk": Number(process.env.SIZE_521 || 0),
};
const events = [];
const handlers = {};
let dexLoaderObj = null;
const appLoaderObj = { kind: "app" };

function classNotFound(name) {
  return new Error("java.lang.ClassNotFoundException: Didn't find class \"" + name +
    "\" on path: DexPathList[[], nativeLibraryDirectories=[/system/lib64, /system_ext/lib64]]");
}
function loaderHasBilling(loader) {
  if (!loader) return false;
  if (loader === dexLoaderObj) return DEX_HAS_BILLING;
  if (loader === appLoaderObj) return APP_HAS_BILLING;
  return false;
}
function chainable() {
  return new Proxy({}, { get(t, p) {
    if (p === "then") return undefined;
    if (p === "getResponseCode") return () => 0;
    if (p === "getDebugMessage") return () => "";
    if (p === "size") return () => 0;
    return (...a) => chainable();
  }});
}
const billingClientInstance = {
  startConnection(listener) {
    listener.onBillingSetupFinished({ getResponseCode: () => 0, getDebugMessage: () => "" });
  },
  queryProductDetailsAsync(params, cb) {
    const list = [];
    list.size = () => 0;
    cb.onProductDetailsResponse({ getResponseCode: () => 0, getDebugMessage: () => "" }, list);
  },
  queryPurchasesAsync(params, cb) {
    cb.onQueryPurchasesResponse({ getResponseCode: () => 0, getDebugMessage: () => "" }, []);
  },
  launchBillingFlow(activity, params) {
    return { getResponseCode: () => 0, getDebugMessage: () => "" };
  },
};
const billingClientClass = {
  newBuilder(ctx) {
    const builder = {
      setListener(l) { return builder; },
      enablePendingPurchases(...a) { return builder; },
      build() { return billingClientInstance; },
    };
    return builder;
  },
};
const appObj = {
  getApplicationContext() { return ctxObj; },
};
const ctxObj = {
  getCodeCacheDir() { return { getAbsolutePath: () => "/data/data/com.google.android.apps.subscriptions.red/cache" }; },
  getClassLoader() { return appLoaderObj; },
};
const BILLING_PREFIX = "com.android.billingclient.api.";
const FRAMEWORK = {
  "android.app.ActivityThread": {
    currentActivityThread: () => ({ mActivities: { value: null } }),
    currentApplication: () => appObj,
  },
  "dalvik.system.DexClassLoader": {
    $new(dexPath, codeCache, _n, parent) {
      const l = { kind: "dex", path: dexPath, parent };
      if (dexPath.indexOf("module_910") !== -1) dexLoaderObj = l;
      return l;
    },
  },
  "java.io.File": {
    $new(p) { return { exists: () => !!FILE_EXISTS[p], length: () => FILE_SIZE[p] || 0 }; },
  },
  "java.util.ArrayList": {
    $new() { const a = []; a.add = () => {}; a.size = () => 0; return a; },
  },
  "android.app.Activity": {},
  "android.os.Handler": { $new: () => ({ post: (r) => r.run() }) },
  "android.os.Looper": { getMainLooper: () => ({}) },
  "java.lang.Runnable": {},
};
function useClass(name) {
  if (FRAMEWORK[name]) return FRAMEWORK[name];
  if (name.indexOf(BILLING_PREFIX) === 0) {
    if (!loaderHasBilling(global.Java.classFactory.loader)) throw classNotFound(name);
    if (name === "com.android.billingclient.api.BillingClient") return billingClientClass;
    if (name === "com.android.billingclient.api.QueryProductDetailsParams$Product") {
      return { newBuilder: () => ({ setProductId() { return this; }, setProductType() { return this; }, build() { return {}; } }) };
    }
    if (name === "com.android.billingclient.api.QueryProductDetailsParams") {
      return { newBuilder: () => ({ setProductList() { return this; }, build() { return {}; } }) };
    }
    if (name === "com.android.billingclient.api.PendingPurchasesParams") {
      return { newBuilder: () => ({ enableOneTimeProducts() { return this; }, build() { return {}; } }) };
    }
    return { $new: () => chainable() };
  }
  if (name === "android.app.ActivityThread$ActivityClientRecord") return {};
  throw classNotFound(name);
}
global.send = (o) => { events.push(o); };
global.recv = (name, fn) => { handlers[name] = fn; };
global.Java = {
  perform(fn) { fn(); },
  performNow(fn) { fn(); },
  choose(name, cbs) { if (cbs.onComplete) cbs.onComplete(); },
  registerClass(spec) {
    const methods = spec.methods || {};
    return { $new: () => { const inst = {}; for (const k of Object.keys(methods)) inst[k] = methods[k]; return inst; } };
  },
  cast(x) { return x; },
  classFactory: { loader: null },
  use: useClass,
};
require(process.env.FRIDA_JS_PATH);
setTimeout(() => {
  const hasReady = events.some((e) => e.ev === "ready");
  if (hasReady && handlers.command) {
    handlers.command({ action: "query", products: ["g1.2tb.ai.subs_variant"] });
  }
  setTimeout(() => {
    console.log("EVENTS:" + JSON.stringify(events));
    process.exit(0);
  }, 400);
}, 1200);
"""


def _module_sizes():
    decoded_521 = base64.b64decode(
        "".join((ROOT / "assets/modules/module_521.b64").read_text(
            encoding="ascii").split()))
    return {
        "910": (ROOT / "modules/module_910.apk").stat().st_size,
        "521": len(decoded_521),
    }


class BillingLoaderStaticTests(unittest.TestCase):
    def test_resolver_and_fallback_present(self):
        self.assertIn("function resolveBillingClient()", FRIDA_JS)
        self.assertIn("billing_loader_fallback", FRIDA_JS)
        self.assertIn("billingLoader = ctxRef.getClassLoader()", FRIDA_JS)
        self.assertIn("function moduleStatus()", FRIDA_JS)

    def test_no_bare_dex_loader_use_remains(self):
        # Every billing-class use must go through the resolved loader,
        # or a boot fallback would be undone by the next query/launch.
        self.assertNotIn("L(dexLoader)", FRIDA_JS)
        self.assertIn("L(billingLoader)", FRIDA_JS)

    def test_boot_error_names_missing_module_and_fix(self):
        self.assertIn("module_910.apk", FRIDA_JS)
        self.assertIn("MISSING", FRIDA_JS)
        self.assertIn("stage-module-host.sh", FRIDA_JS)

    def test_launcher_verifies_under_bypass(self):
        text = (ROOT / "run-termux.sh").read_text(encoding="utf-8")
        self.assertIn("verifying the billing modules", text)
        flag_branch = text.split('EPLUS_MODULES_STAGED:-}" = "1"')[1]
        flag_branch = flag_branch.split("elif")[0]
        self.assertIn('sh "$SCRIPT_DIR/scripts/stage-module-host.sh"',
                      flag_branch)
        self.assertIn("STAGING_OK=1", flag_branch)


class BillingLoaderNodeTests(unittest.TestCase):
    def _run_scenario(self, *, dex, app, file_910, file_521):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not available for the FRIDA_JS mock run")
        sizes = _module_sizes()
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            js_path = tmp / "frida.js"
            js_path.write_text(FRIDA_JS, encoding="utf-8")
            driver = tmp / "driver.js"
            driver.write_text(_NODE_DRIVER, encoding="utf-8")
            env = dict(os.environ)
            env.update({
                "DEX_HAS_BILLING": "1" if dex else "0",
                "APP_HAS_BILLING": "1" if app else "0",
                "FILE_910": "1" if file_910 else "0",
                "FILE_521": "1" if file_521 else "0",
                "SIZE_910": str(sizes["910"]),
                "SIZE_521": str(sizes["521"]),
                "FRIDA_JS_PATH": str(js_path),
            })
            result = subprocess.run(
                [node, str(driver)], capture_output=True, text=True,
                timeout=30, env=env)
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            line = next((ln for ln in result.stdout.splitlines()
                         if ln.startswith("EVENTS:")), None)
            self.assertIsNotNone(line, result.stdout)
            return json.loads(line[len("EVENTS:"):])

    def _evs(self, events, name):
        return [e for e in events if e.get("ev") == name]

    def test_dex_missing_falls_back_to_app_loader(self):
        events = self._run_scenario(dex=False, app=True,
                                    file_910=False, file_521=True)
        self.assertTrue(self._evs(events, "billing_loader_fallback"),
                        events)
        self.assertTrue(self._evs(events, "ready"), events)
        self.assertFalse(self._evs(events, "error"), events)
        # The resolved loader is used downstream too: the query works
        # and returns an (empty) offers event.
        offers = self._evs(events, "offers")
        self.assertTrue(offers, events)
        self.assertEqual(offers[0].get("rows"), [])
        self.assertFalse(offers[0].get("incomplete"))

    def test_dex_present_no_fallback(self):
        events = self._run_scenario(dex=True, app=True,
                                    file_910=True, file_521=True)
        self.assertFalse(self._evs(events, "billing_loader_fallback"),
                         events)
        self.assertTrue(self._evs(events, "ready"), events)
        offers = self._evs(events, "offers")
        self.assertTrue(offers, events)
        self.assertEqual(offers[0].get("rows"), [])

    def test_neither_loader_fails_with_clear_module_message(self):
        events = self._run_scenario(dex=False, app=False,
                                    file_910=False, file_521=True)
        self.assertFalse(self._evs(events, "ready"), events)
        errors = self._evs(events, "error")
        self.assertTrue(errors, events)
        boot_errors = [e for e in errors if e.get("where") == "boot"]
        self.assertTrue(boot_errors, events)
        message = boot_errors[0].get("message", "")
        self.assertIn("module_910.apk MISSING", message)
        self.assertIn("stage-module-host.sh", message)


if __name__ == "__main__":
    unittest.main()
