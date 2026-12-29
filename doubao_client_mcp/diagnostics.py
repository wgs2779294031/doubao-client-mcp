"""Shareable diagnostics. Build a new report from fixed fields, never redact a status dump."""
import json
import os
from pathlib import Path
import sys

from . import __version__, usage
from .config import background_desktop, requires_verification
from .cdp_client import SELECTOR_CHECKS


def _flag(value):
    return value if type(value) is bool else None


def _summary(status):
    status = status if isinstance(status, dict) else {}
    health = status.get("health")
    health = health if isinstance(health, dict) else {}
    counts = health.get("selectors")
    counts = counts if isinstance(counts, dict) else {}
    missing = health.get("missing_required")
    missing = missing if isinstance(missing, list) else []
    flags = ("cdp_alive", "logged_in", "has_input", "loading", "client_exe_exists",
             "selectors_ok", "usable", "desktop_verified")
    return {
        "server_version": __version__,
        "python_version": ".".join(map(str, sys.version_info[:3])),
        "environment": {
            "windows": sys.platform == "win32",
            "port_configured": bool(os.getenv("DOUBAO_CDP_PORT")),
            "isolated": requires_verification(),
            "background_desktop": background_desktop(),
            "usage_enabled": usage.enabled(),
            "screenshots_enabled": os.getenv("DOUBAO_MCP_SCREENSHOTS", "").lower()
                                   in {"1", "true", "yes"},
            "custom_state_dir": bool(os.getenv("DOUBAO_MCP_STATE_DIR")),
            "custom_lock_dir": bool(os.getenv("DOUBAO_MCP_LOCK_DIR")),
            "custom_shot_dir": bool(os.getenv("DOUBAO_MCP_SHOT_DIR")),
        },
        "status": {**{key: _flag(status.get(key)) for key in flags},
                   "probe_error": bool(status.get("error"))},
        "health": {
            "probe_error": bool(health.get("error")),
            "dialog_visible": bool(health.get("dialog")) if "dialog" in health else None,
            "options_panel": _flag(health.get("options_panel")),
            "missing_required": [key for key, _, required in SELECTOR_CHECKS
                                 if required and key in missing],
            "selectors": {key: counts[key] for key, _, _ in SELECTOR_CHECKS
                          if type(counts.get(key)) is int and 0 <= counts[key] <= 1000000},
        },
    }


def report(status, destination=""):
    """Return a whitelist-only payload. Even save errors must not expose local paths."""
    payload = _summary(status)
    result = dict(ok=True, saved=False, report=payload)
    if destination == "":
        return result
    try:
        path = Path(destination)
        if (not path.is_absolute() or path.suffix.lower() != ".json"
                or path.is_reserved() or ":" in path.name):
            return dict(result, ok=False, error="invalid_destination")
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        with path.open("xb") as file:
            file.write(data)
        result["saved"] = True
    except FileExistsError:
        return dict(result, ok=False, error="destination_exists")
    except (TypeError, ValueError):
        return dict(result, ok=False, error="invalid_destination")
    except OSError:
        return dict(result, ok=False, error="save_failed")
    return result
