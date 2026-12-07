"""Mobile-to-Cloud bridge for the ePlus PC-less port.

Read-only diagnostics only: no checkout, no eligibility bypass, and
no credential, token, cookie, or card handling. Stored reports are
redacted (see :mod:`bridge.store`).

Public names are loaded lazily so ``python -m bridge.server`` does
not re-import the server module at package import time.
"""

from __future__ import annotations

import importlib

__all__ = [
    "fetch_status",
    "get_report",
    "init_db",
    "insert_report",
    "list_reports",
    "main",
    "post_report",
    "render_dashboard",
    "run",
]

_LAZY_MODULES = {
    "fetch_status": ".client",
    "post_report": ".client",
    "render_dashboard": ".dashboard",
    "main": ".server",
    "run": ".server",
    "get_report": ".store",
    "init_db": ".store",
    "insert_report": ".store",
    "list_reports": ".store",
}


def __getattr__(name: str) -> object:
    module_name = _LAZY_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name, __package__)
    return getattr(module, name)
