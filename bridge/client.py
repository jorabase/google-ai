"""HTTP client for pushing diagnostics to the bridge server.

Read-only diagnostics only: no checkout, no eligibility bypass, and
no credential, token, cookie, or card handling. Stored reports are
redacted server-side (see :mod:`bridge.store`). No credentials are
ever logged here.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

__all__ = ["fetch_status", "post_report"]


def post_report(base_url: str, report: dict, token: str | None = None,
                timeout: int = 10) -> dict:
    """POST *report* as JSON and return the server's JSON response.

    Raises ``RuntimeError`` on a non-2xx response or a network failure.
    The caller decides how to handle the failure.
    """
    url = f"{base_url.rstrip('/')}/api/v1/diagnostics"
    payload = json.dumps(report).encode("utf-8")
    request = urllib.request.Request(url, data=payload, method="POST")
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"request failed with HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise RuntimeError(f"request failed: {exc}") from exc
    if status < 200 or status >= 300:
        raise RuntimeError(f"request failed with HTTP {status}")
    if not body:
        return {}
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError("request failed: invalid JSON response") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("request failed: JSON response is not an object")
    return parsed


def fetch_status(base_url: str, timeout: int = 10) -> dict:
    """GET the bridge status and return the server's JSON response.

    Raises ``RuntimeError`` on a non-2xx response or a network failure.
    """
    url = f"{base_url.rstrip('/')}/api/v1/status"
    request = urllib.request.Request(url, method="GET")
    request.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"request failed with HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise RuntimeError(f"request failed: {exc}") from exc
    if status < 200 or status >= 300:
        raise RuntimeError(f"request failed with HTTP {status}")
    if not body:
        return {}
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError("request failed: invalid JSON response") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("request failed: JSON response is not an object")
    return parsed
