"""SQLite storage for bridge diagnostics.

Read-only diagnostics only: no checkout, no eligibility bypass, and
no credential, token, cookie, or card handling. Stored reports are
redacted: device serials are masked, email-like values are replaced,
and values under sensitive keys are never stored.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone

__all__ = ["get_report", "init_db", "insert_report", "list_reports"]

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

_SENSITIVE_SUBSTRINGS = (
    "token",
    "password",
    "secret",
    "credential",
    "cookie",
    "card",
    "auth",
    "api_key",
    "apikey",
    "private",
    "billing",
)

_CREATE_TABLE = """CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY,
    received_at TEXT,
    device TEXT,
    status_summary TEXT,
    report_json TEXT
)"""


def _mask_serial(value: str) -> str:
    """Mask a device serial, keeping only a short hint for grouping."""
    text = str(value).strip()
    if not text or text.lower() == "unknown":
        return "unknown"
    if len(text) < 6:
        return "***"
    return f"{text[:2]}***{text[-2:]}"


def _is_sensitive_key(key: str) -> bool:
    lowered = str(key).lower()
    return any(part in lowered for part in _SENSITIVE_SUBSTRINGS)


def _redact_value(value: object, key: str = "") -> object:
    """Return a redacted copy of *value* (never mutating the input)."""
    if isinstance(value, dict):
        redacted: dict[str, object] = {}
        for item_key, item_value in value.items():
            name = str(item_key)
            if _is_sensitive_key(name):
                redacted[name] = "[redacted]"
            elif "serial" in name.lower() and isinstance(item_value, str):
                redacted[name] = _mask_serial(item_value)
            else:
                redacted[name] = _redact_value(item_value, name)
        return redacted
    if isinstance(value, list):
        return [_redact_value(item, key) for item in value]
    if isinstance(value, str):
        return _EMAIL_RE.sub("[account hidden]", value)
    return value


def _device_from_report(report: dict) -> str:
    """Take the first device serial from ``report["devices"]``, masked."""
    devices = report.get("devices")
    if not isinstance(devices, list) or not devices:
        return "unknown"
    first = devices[0]
    if isinstance(first, dict):
        raw = first.get("serial") or first.get("id") or first.get("name") or ""
    elif isinstance(first, str):
        raw = first
    else:
        raw = ""
    if not isinstance(raw, str) or not raw.strip():
        return "unknown"
    return _mask_serial(raw)


def _status_summary(report: dict) -> str:
    """Derive a short status summary without claiming eligibility."""
    for key in ("status_summary", "status", "summary"):
        value = report.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    counts = report.get("status_counts")
    if isinstance(counts, dict) and counts:
        parts = [f"{key}: {value}" for key, value in sorted(counts.items())]
        return ", ".join(parts)
    statuses = report.get("statuses")
    if isinstance(statuses, list) and statuses:
        return ", ".join(str(item) for item in statuses)
    return "unknown"


def init_db(path: str) -> sqlite3.Connection:
    """Create the reports table if needed and return the connection."""
    conn = sqlite3.connect(path)
    conn.execute(_CREATE_TABLE)
    conn.commit()
    return conn


def insert_report(conn: sqlite3.Connection, report: dict) -> int:
    """Store a redacted report and return its row id.

    The device column holds the masked first serial from
    ``report["devices"]`` (or ``"unknown"``), and the stored JSON is
    the redacted copy of the report.
    """
    if not isinstance(report, dict):
        raise TypeError("report must be a dict")
    redacted = _redact_value(report)
    if not isinstance(redacted, dict):
        raise TypeError("report must be a dict")
    device = _device_from_report(report)
    summary = _status_summary(report)
    received_at = datetime.now(timezone.utc).isoformat()
    cursor = conn.execute(
        "INSERT INTO reports (received_at, device, status_summary,"
        " report_json) VALUES (?, ?, ?, ?)",
        (received_at, device, summary, json.dumps(redacted, sort_keys=True)),
    )
    conn.commit()
    return int(cursor.lastrowid)


def _row_to_report(row: tuple) -> dict:
    report_id, received_at, device, status_summary, report_json = row
    try:
        parsed = json.loads(report_json) if report_json else {}
    except (TypeError, ValueError):
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    return {
        "id": report_id,
        "received_at": received_at,
        "device": device,
        "status_summary": status_summary,
        "report": parsed,
    }


def list_reports(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    """Return stored reports newest first, up to *limit* rows."""
    if limit < 1:
        limit = 1
    cursor = conn.execute(
        "SELECT id, received_at, device, status_summary, report_json"
        " FROM reports ORDER BY id DESC LIMIT ?",
        (limit,),
    )
    return [_row_to_report(row) for row in cursor.fetchall()]


def get_report(conn: sqlite3.Connection, report_id: int) -> dict | None:
    """Return one stored report by id, or ``None`` if it is missing."""
    cursor = conn.execute(
        "SELECT id, received_at, device, status_summary, report_json"
        " FROM reports WHERE id = ?",
        (report_id,),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return _row_to_report(row)
