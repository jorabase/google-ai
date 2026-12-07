"""Mobile-friendly status dashboard for bridge diagnostics.

Read-only diagnostics only: no checkout, no eligibility bypass, and
no credential, token, cookie, or card handling. Stored reports are
redacted (see :mod:`bridge.store`).
"""

from __future__ import annotations

import html
from collections import Counter

__all__ = ["render_dashboard"]

_TAXONOMY = (
    ("OFFER_DETECTED",
     "offer metadata visible"),
    ("ELIGIBILITY_INDICATED",
     "preliminary signal only, Google determines actual eligibility"),
    ("CHECKOUT_AVAILABLE",
     "official checkout reachable for manual user review"),
    ("SUBSCRIPTION_CONFIRMED",
     "verified only in the official Google account/Play UI"),
)

_WARNING = "Offer visibility does not prove eligibility or a subscription."


def _inner_report(item: dict) -> dict:
    report = item.get("report")
    return report if isinstance(report, dict) else item


def _status_counts(reports: list[dict]) -> Counter:
    """Count taxonomy statuses across reports (single or per-offer)."""
    counts: Counter = Counter()
    for item in reports:
        if not isinstance(item, dict):
            continue
        report = _inner_report(item)
        status_counts = report.get("status_counts")
        if isinstance(status_counts, dict):
            for key, value in status_counts.items():
                if isinstance(value, int) and str(key) in dict(_TAXONOMY):
                    counts[str(key)] += value
            continue
        statuses = report.get("statuses")
        if isinstance(statuses, list):
            for status in statuses:
                if str(status) in dict(_TAXONOMY):
                    counts[str(status)] += 1
            continue
        offers = report.get("offers")
        if isinstance(offers, list):
            found = False
            for offer in offers:
                offer_status = offer.get("status") if isinstance(offer, dict) else None
                if str(offer_status) in dict(_TAXONOMY):
                    counts[str(offer_status)] += 1
                    found = True
            if found:
                continue
        status = report.get("status")
        if isinstance(status, str) and status in dict(_TAXONOMY):
            counts[status] += 1
            continue
        summary = item.get("status_summary")
        if isinstance(summary, str) and summary in dict(_TAXONOMY):
            counts[summary] += 1
    return counts


def _report_status_text(item: dict) -> str:
    report = _inner_report(item)
    counts = report.get("status_counts")
    if isinstance(counts, dict) and counts:
        return ", ".join(f"{key}: {value}" for key, value in sorted(counts.items()))
    summary = item.get("status_summary")
    if isinstance(summary, str) and summary:
        return summary
    status = report.get("status")
    if isinstance(status, str) and status:
        return status
    return "unknown"


def render_dashboard(reports: list[dict]) -> str:
    """Render one mobile-friendly HTML page listing *reports*.

    Reports are shown newest first. The page uses inline CSS only,
    with no external resources, and large tap targets.
    """
    counts = _status_counts(reports)
    taxonomy_rows = "".join(
        "<tr><td>"
        f"{html.escape(name)} \u2014 {html.escape(meaning)}"
        f"</td><td>{counts.get(name, 0)}</td></tr>"
        for name, meaning in _TAXONOMY
    )
    if reports:
        report_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('device', 'unknown')))}</td>"
            f"<td>{html.escape(str(item.get('received_at', '')))}</td>"
            f"<td>{html.escape(_report_status_text(item))}</td>"
            "</tr>"
            for item in reports
            if isinstance(item, dict)
        )
    else:
        report_rows = (
            "<tr><td colspan=\"3\">No reports received yet.</td></tr>"
        )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ePlus Bridge — Diagnostics</title>
<style>
* {{ box-sizing: border-box; }}
body {{ font-family: system-ui, sans-serif; margin: 0; padding: 16px;
  background: #f6f6f6; color: #111; line-height: 1.5; }}
main {{ max-width: 720px; margin: 0 auto; background: #fff; padding: 16px;
  border-radius: 8px; }}
h1 {{ font-size: 1.4rem; margin: 0 0 8px; }}
h2 {{ font-size: 1.1rem; margin: 24px 0 8px; }}
.warning {{ background: #fff3cd; border: 1px solid #d9a400; padding: 12px;
  border-radius: 8px; font-weight: bold; }}
table {{ width: 100%; border-collapse: collapse; }}
th, td {{ text-align: left; padding: 12px 8px; border-bottom: 1px solid #ddd;
  min-height: 44px; overflow-wrap: anywhere; }}
a, button {{ min-height: 44px; min-width: 44px; display: inline-block;
  padding: 12px 16px; }}
</style>
</head>
<body>
<main>
<h1>ePlus Bridge — Diagnostics</h1>
<p class="warning">{html.escape(_WARNING)}</p>
<h2>Status taxonomy</h2>
<table>
<tr><th>Status — Meaning</th><th>Count</th></tr>
{taxonomy_rows}
</table>
<h2>Reports ({len(reports)})</h2>
<table>
<tr><th>Device</th><th>Received</th><th>Status</th></tr>
{report_rows}
</table>
</main>
</body>
</html>
"""
