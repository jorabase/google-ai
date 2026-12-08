"""Offline tests for the PC-less port (``eplus.py`` + ``bridge/``).

No network, no real adb, no real device. Everything here runs against
mocks, a temporary SQLite file, or a bridge server bound to 127.0.0.1
on an ephemeral port. The sibling modules are imported from the repo
root (``tests/`` lives one level below it).

On-device mode (``--on-device`` / ``EPLUS_ON_DEVICE=1``) is tested
through dry-run output only: the printed commands must use ``su -c``
with the pseudo-serial ``local``, the root check must be ``su -c id``,
and the output must never contain ``adb pair``. Real on-device runs
need root on the phone and are validated on-device (Phase 3, Step 5),
not in CI.
"""

import json
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import eplus  # noqa: E402
from bridge import client as bridge_client  # noqa: E402
from bridge import dashboard as bridge_dashboard  # noqa: E402
from bridge import server as bridge_server  # noqa: E402
from bridge import store as bridge_store  # noqa: E402

REPORT_KEYS = (
    "generated_at",
    "mode",
    "environment",
    "devices",
    "offers",
    "status_summary",
    "warnings",
)
OFFER_KEYS = ("product", "offer_id", "first_phase_micros", "status", "note")

ADB_SAMPLE = (
    "List of devices attached\n"
    "emulator-5554\tdevice\n"
    "192.168.1.10:5555\tdevice\n"
    "ABCDEF123456\tunauthorized\n"
    "deadbeef\t\toffline\n"
    "\n"
)

PROPS_SAMPLE = (
    "[ro.build.version.release]: [13]\n"
    "[ro.product.model]: [Pixel 7]\n"
    "[ro.build.version.sdk]: [33]\n"
    "not a property line\n"
)


def _products(catalog):
    """Collect product ids from a catalog dict, whatever its shape."""
    found = []
    if isinstance(catalog.get("products"), list):
        found.extend(catalog["products"])
    stack = [catalog]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            stack.extend(node.values())
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    stack.append(item)
                elif isinstance(item, str) and item.startswith("g1."):
                    found.append(item)
    return sorted(set(found))


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_port(port, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            time.sleep(0.1)
    pytest.fail("bridge server did not start")


def _start_server(monkeypatch, tmp_path, token=None):
    """Start the bridge server in a daemon thread; return its base URL."""
    port = _free_port()
    if token is not None:
        monkeypatch.setenv("EPLUS_BRIDGE_TOKEN", token)
    else:
        monkeypatch.delenv("EPLUS_BRIDGE_TOKEN", raising=False)
    thread = threading.Thread(
        target=bridge_server.run,
        args=("127.0.0.1", port, str(tmp_path / "bridge.db")),
        daemon=True,
    )
    thread.start()
    _wait_for_port(port)
    return f"http://127.0.0.1:{port}"


def _mock_report():
    env = eplus.detect_environment()
    offers = eplus.mock_offers(eplus.load_sku_catalog())
    return eplus.build_report(env, [], offers, "mock")


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


def test_exit_and_status_constants():
    assert (eplus.EXIT_OK, eplus.EXIT_ERROR, eplus.EXIT_MISSING) == (0, 1, 2)
    assert eplus.STATUS_OFFER_DETECTED == "OFFER_DETECTED"
    assert eplus.STATUS_ELIGIBILITY_INDICATED == "ELIGIBILITY_INDICATED"
    assert eplus.STATUS_CHECKOUT_AVAILABLE == "CHECKOUT_AVAILABLE"
    assert eplus.STATUS_SUBSCRIPTION_CONFIRMED == "SUBSCRIPTION_CONFIRMED"


# ---------------------------------------------------------------------------
# Environment detection
# ---------------------------------------------------------------------------


def test_detect_environment_keys(monkeypatch):
    monkeypatch.delenv("TERMUX_VERSION", raising=False)
    monkeypatch.delenv("ANDROID_ROOT", raising=False)
    monkeypatch.delenv("PREFIX", raising=False)
    monkeypatch.setattr(sys, "prefix", "/usr")
    env = eplus.detect_environment()
    for key in (
        "python_version",
        "platform",
        "machine",
        "is_termux",
        "is_android",
        "adb_path",
        "adb_found",
        "frida_available",
        "frida_version",
        "network_reachable",
        "root_status",
    ):
        assert key in env, "missing key: " + key
    assert env["is_termux"] is False
    assert isinstance(env["adb_found"], bool)
    assert isinstance(env["frida_available"], bool)


def test_detect_environment_termux(monkeypatch):
    # Detection may look at the Termux env vars or the install prefix,
    # so set all of them to cover either implementation.
    monkeypatch.setenv("TERMUX_VERSION", "0.118.0")
    monkeypatch.setenv("PREFIX", "/data/data/com.termux/files/usr")
    monkeypatch.setattr(sys, "prefix", "/data/data/com.termux/files/usr")
    env = eplus.detect_environment()
    assert env["is_termux"] is True
    assert str(env["python_version"]).startswith("3.")


# ---------------------------------------------------------------------------
# ADB output parsing
# ---------------------------------------------------------------------------


def test_parse_adb_devices_only_device_state():
    devices = eplus.parse_adb_devices(ADB_SAMPLE)
    assert [d["serial"] for d in devices] == ["emulator-5554", "192.168.1.10:5555"]
    assert all(d["state"] == "device" for d in devices)


def test_parse_adb_devices_empty():
    assert eplus.parse_adb_devices("") == []
    assert eplus.parse_adb_devices("List of devices attached\n") == []
    assert eplus.parse_adb_devices("List of devices attached\n\n") == []


def test_parse_adb_devices_ignores_non_device_states():
    text = "List of devices attached\none\tunauthorized\ntwo\toffline\n"
    assert eplus.parse_adb_devices(text) == []


def test_parse_device_props():
    props = eplus.parse_device_props(PROPS_SAMPLE)
    assert props["ro.build.version.release"] == "13"
    assert props["ro.product.model"] == "Pixel 7"
    assert props["ro.build.version.sdk"] == "33"
    assert len(props) == 3


# ---------------------------------------------------------------------------
# run_cmd
# ---------------------------------------------------------------------------


def test_run_cmd_missing_binary_returns_none():
    assert eplus.run_cmd(["eplus-definitely-not-a-real-binary"]) is None


def test_run_cmd_timeout_returns_none():
    result = eplus.run_cmd([sys.executable, "-c", "import time; time.sleep(10)"], timeout=0.2)
    assert result is None


def test_run_cmd_success():
    result = eplus.run_cmd([sys.executable, "-c", "print('hello')"])
    assert result is not None
    assert result.returncode == 0
    assert result.stdout is None or "hello" in result.stdout


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def test_mask_email_hides_local_part():
    masked = eplus.mask_email("fahim@example.com")
    assert masked
    assert masked != "fahim@example.com"
    assert "fahim" not in masked


def test_redact_text_hides_email():
    text = "Contact fahim@example.com for details."
    redacted = eplus.redact_text(text)
    assert "fahim@example.com" not in redacted
    assert "Contact" in redacted
    assert "details" in redacted


def test_redact_text_hides_phone_like_digits():
    redacted = eplus.redact_text("Call me on 01712345678 tomorrow.")
    assert "01712345678" not in redacted
    assert "Call me" in redacted


def test_redact_text_hides_long_token():
    token = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"
    redacted = eplus.redact_text("Token " + token + " expired.")
    assert token not in redacted
    assert "Token" in redacted


def test_redact_text_keeps_termux_adb_path():
    # Regression: the old token regex matched the whole 38-char Termux
    # path and hid it as "[token hidden]". Paths must survive redaction.
    path = "/data/data/com.termux/files/usr/bin/adb"
    assert eplus.redact_text(path) == path
    text = f"ADB found at {path} and ready."
    assert eplus.redact_text(text) == text


def test_redact_text_still_hides_real_token_next_to_path():
    # A real-looking standalone token is still redacted even when a
    # Termux path appears in the same line.
    token = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"
    path = "/data/data/com.termux/files/usr/bin/adb"
    redacted = eplus.redact_text(f"ADB {path} token {token} done.")
    assert token not in redacted
    assert "[token hidden]" in redacted
    assert path in redacted


def test_redact_text_hides_cookie_value():
    redacted = eplus.redact_text("Cookie sessionid=9f8e7d6c5b4a3f2e1d0c sent.")
    assert "9f8e7d6c5b4a3f2e1d0c" not in redacted
    assert "Cookie" in redacted


def test_redact_text_hides_card_like_digits():
    redacted = eplus.redact_text("Card 4111111111111111 charged.")
    assert "4111111111111111" not in redacted
    assert "charged" in redacted


# ---------------------------------------------------------------------------
# SKU catalog, mock offers, classification, report
# ---------------------------------------------------------------------------


def test_load_sku_catalog_real_file():
    catalog = eplus.load_sku_catalog(str(ROOT / "assets/catalog/sku_catalog.json"))
    assert isinstance(catalog, dict)
    assert _products(catalog)


def test_load_sku_catalog_default_path():
    catalog = eplus.load_sku_catalog()
    assert isinstance(catalog, dict)
    assert _products(catalog)


def test_load_sku_catalog_missing_path_returns_empty():
    assert eplus.load_sku_catalog("/nonexistent/sku_catalog.json") == {}


def test_mock_offers_and_classify_never_confirm():
    catalog = eplus.load_sku_catalog()
    offers = eplus.mock_offers(catalog)
    assert offers
    allowed = {eplus.STATUS_OFFER_DETECTED, eplus.STATUS_ELIGIBILITY_INDICATED}
    for offer in offers:
        for key in OFFER_KEYS:
            assert key in offer, "missing key: " + key
        assert offer["status"] in allowed
        assert eplus.classify_offer(offer) in allowed
        assert eplus.classify_offer(offer) != eplus.STATUS_SUBSCRIPTION_CONFIRMED


def test_classify_offer_synthetic_zero_phase():
    offer = {
        "product": "g1.ai.pro",
        "offer_id": "g1.ai.pro:synthetic",
        "first_phase_micros": 0,
        "status": eplus.STATUS_OFFER_DETECTED,
        "note": "synthetic",
    }
    result = eplus.classify_offer(offer)
    assert result in {
        eplus.STATUS_OFFER_DETECTED,
        eplus.STATUS_ELIGIBILITY_INDICATED,
    }
    assert result != eplus.STATUS_SUBSCRIPTION_CONFIRMED


def test_build_report_keys():
    report = _mock_report()
    for key in REPORT_KEYS:
        assert key in report, "missing key: " + key
    assert report["mode"] == "mock"
    assert report["offers"]
    assert eplus.STATUS_SUBSCRIPTION_CONFIRMED not in report["status_summary"]


def test_build_report_keeps_adb_path():
    # Regression: build_report redacted every string env value, so a
    # Termux adb path was hidden as "[token hidden]".
    path = "/data/data/com.termux/files/usr/bin/adb"
    env = {
        "python_version": "3.12.0",
        "platform": "linux",
        "machine": "aarch64",
        "is_termux": True,
        "is_android": True,
        "adb_path": path,
        "adb_found": True,
        "frida_available": False,
        "frida_version": None,
        "network_reachable": False,
        "root_status": "unknown",
    }
    report = eplus.build_report(env, [], [], "mock")
    assert report["environment"]["adb_path"] == path


# ---------------------------------------------------------------------------
# CLI (main entry point)
# ---------------------------------------------------------------------------


def test_cli_mock_json_via_main(capsys):
    code = eplus.main(["--read-only", "--mock", "--format", "json"])
    assert code == eplus.EXIT_OK
    parsed = json.loads(capsys.readouterr().out)
    for key in REPORT_KEYS:
        assert key in parsed, "missing key: " + key
    assert parsed["mode"] == "mock"
    assert eplus.STATUS_SUBSCRIPTION_CONFIRMED not in json.dumps(parsed)


def test_cli_mock_text_via_main(capsys):
    code = eplus.main(["--read-only", "--mock"])
    assert code == eplus.EXIT_OK
    assert capsys.readouterr().out.strip()


def test_cli_mock_json_via_subprocess():
    proc = subprocess.run(
        [sys.executable, "-m", "eplus", "--read-only", "--mock", "--format", "json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == eplus.EXIT_OK
    parsed = json.loads(proc.stdout)
    assert parsed["mode"] == "mock"
    assert eplus.STATUS_SUBSCRIPTION_CONFIRMED not in proc.stdout


def test_cli_dry_run_exits_zero(monkeypatch, capsys):
    # Default mode: on-device must be off, so dry-run still prints adb.
    monkeypatch.delenv("EPLUS_ON_DEVICE", raising=False)
    code = eplus.main(["--read-only", "--dry-run"])
    assert code == eplus.EXIT_OK
    assert "adb" in capsys.readouterr().out.lower()


def test_cli_real_mode_without_adb_exits_missing(monkeypatch):
    # Default mode: on-device must be off, so missing adb still exits 2.
    monkeypatch.delenv("EPLUS_ON_DEVICE", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("ADB_PATH", raising=False)
    monkeypatch.delenv("ANDROID_HOME", raising=False)
    monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    code = eplus.main(["--read-only", "--adb-path", "/nonexistent/adb", "--format", "json"])
    assert code == eplus.EXIT_MISSING


def test_cli_version(capsys):
    try:
        code = eplus.main(["--version"])
    except SystemExit as exc:  # argparse --version exits instead of returning
        code = exc.code
    assert code == eplus.EXIT_OK
    assert capsys.readouterr().out.strip()


def test_frida_status_without_frida(monkeypatch):
    monkeypatch.setitem(sys.modules, "frida", None)
    status = eplus.frida_status()
    assert status["available"] is False
    assert "version" in status
    assert "note" in status


# ---------------------------------------------------------------------------
# Bridge store
# ---------------------------------------------------------------------------


def test_bridge_store_roundtrip(tmp_path):
    conn = bridge_store.init_db(str(tmp_path / "bridge.db"))
    try:
        report = {
            "mode": "mock",
            "generated_at": "2026-12-08T00:00:00Z",
            "status_summary": {"OFFER_DETECTED": 1},
        }
        row_id = bridge_store.insert_report(conn, report)
        assert isinstance(row_id, int)
        rows = bridge_store.list_reports(conn)
        assert any(row["id"] == row_id for row in rows)
        fetched = bridge_store.get_report(conn, row_id)
        assert fetched is not None
        assert fetched["id"] == row_id
        assert "mock" in json.dumps(fetched)
        assert bridge_store.get_report(conn, row_id + 1000) is None
    finally:
        conn.close()


def test_bridge_store_list_limit(tmp_path):
    conn = bridge_store.init_db(str(tmp_path / "bridge.db"))
    try:
        for _ in range(3):
            bridge_store.insert_report(conn, {"mode": "mock"})
        assert len(bridge_store.list_reports(conn, limit=2)) == 2
        assert len(bridge_store.list_reports(conn)) == 3
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Bridge client + server
# ---------------------------------------------------------------------------


def test_bridge_client_server_roundtrip(monkeypatch, tmp_path):
    base_url = _start_server(monkeypatch, tmp_path)
    status = bridge_client.fetch_status(base_url)
    assert isinstance(status, dict)
    report = _mock_report()
    posted = bridge_client.post_report(base_url, report)
    assert isinstance(posted, dict)
    with urllib.request.urlopen(base_url + "/api/v1/diagnostics", timeout=5) as resp:
        payload = json.loads(resp.read())
    items = payload["reports"] if isinstance(payload, dict) else payload
    assert items
    assert "mock" in json.dumps(items)
    report_id = posted.get("id")
    if report_id is None and items and isinstance(items[0], dict):
        report_id = items[0].get("id")
    assert report_id is not None
    with urllib.request.urlopen(f"{base_url}/api/v1/diagnostics/{report_id}", timeout=5) as resp:
        single = json.loads(resp.read())
    assert "mock" in json.dumps(single)
    with urllib.request.urlopen(base_url + "/", timeout=5) as resp:
        assert resp.status == 200
        assert resp.read()


def test_bridge_server_requires_token_when_set(monkeypatch, tmp_path):
    base_url = _start_server(monkeypatch, tmp_path, token="test-token-123")
    report = {"mode": "mock", "status_summary": {}}
    with pytest.raises(RuntimeError):
        bridge_client.post_report(base_url, report)
    posted = bridge_client.post_report(base_url, report, token="test-token-123")
    assert isinstance(posted, dict)


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


def test_dashboard_contains_all_statuses():
    reports = [
        {"mode": "mock", "status_summary": {"OFFER_DETECTED": 1}},
        {"mode": "mock", "status_summary": {"ELIGIBILITY_INDICATED": 1}},
    ]
    html = bridge_dashboard.render_dashboard(reports)
    assert isinstance(html, str)
    assert "<" in html
    for name in (
        eplus.STATUS_OFFER_DETECTED,
        eplus.STATUS_ELIGIBILITY_INDICATED,
        eplus.STATUS_CHECKOUT_AVAILABLE,
        eplus.STATUS_SUBSCRIPTION_CONFIRMED,
    ):
        assert name in html, "dashboard is missing status: " + name


# ---------------------------------------------------------------------------
# On-device mode (--on-device / EPLUS_ON_DEVICE=1)
#
# Contract (Step 2 implements eplus.py to the same contract): the flag
# or the env var selects on-device mode; in on-device dry-run mode the
# printed commands use `su -c` and the pseudo-serial `local`, never
# contain `adb pair`, and the root check is `su -c id`. No test here
# asserts Wireless ADB behaviour; none did before either.
# ---------------------------------------------------------------------------


def test_cli_on_device_flag_dry_run_uses_su_and_local(capsys):
    code = eplus.main(["--read-only", "--dry-run", "--on-device"])
    assert code == eplus.EXIT_OK
    out = capsys.readouterr().out
    assert "su -c" in out
    assert "local" in out
    assert "adb pair" not in out.lower()


def test_cli_on_device_env_dry_run_uses_su_and_local(monkeypatch, capsys):
    monkeypatch.setenv("EPLUS_ON_DEVICE", "1")
    code = eplus.main(["--read-only", "--dry-run"])
    assert code == eplus.EXIT_OK
    out = capsys.readouterr().out
    assert "su -c" in out
    assert "local" in out
    assert "adb pair" not in out.lower()


def test_cli_on_device_dry_run_root_check_is_su_id(capsys):
    code = eplus.main(["--read-only", "--dry-run", "--on-device"])
    assert code == eplus.EXIT_OK
    out = capsys.readouterr().out
    # Quoting around `id` is an implementation detail; allow `su -c id`
    # or `su -c 'id'` / `su -c "id"`.
    assert re.search(r"su -c\s+['\"]?id['\"]?", out), out


def test_cli_on_device_dry_run_needs_no_adb(monkeypatch, capsys):
    # On-device dry-run must not need adb at all: no adb on PATH, no
    # ADB_PATH, and it still exits 0 printing su -c commands.
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("ADB_PATH", raising=False)
    monkeypatch.setenv("EPLUS_ON_DEVICE", "1")
    code = eplus.main(["--read-only", "--dry-run"])
    assert code == eplus.EXIT_OK
    out = capsys.readouterr().out
    assert "su -c" in out
    assert "adb pair" not in out.lower()


def test_cli_on_device_off_by_default(monkeypatch, capsys):
    # Without the flag or the env var, dry-run keeps the old adb output
    # and prints no on-device commands.
    monkeypatch.delenv("EPLUS_ON_DEVICE", raising=False)
    code = eplus.main(["--read-only", "--dry-run"])
    assert code == eplus.EXIT_OK
    out = capsys.readouterr().out
    assert "adb" in out.lower()
    assert "su -c" not in out
