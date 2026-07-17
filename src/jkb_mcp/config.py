"""Config file load/save and the execution safety gate.

Config lives at %APPDATA%\\jkb-mcp\\config.json. It is read once at process
start and cached in-memory (re-read only via reload_config()) to avoid
TOCTOU weirdness mid-session.
"""

import json
import os
import threading

from .errors import InvalidConfirmationError

CONFIRM_PHRASE = "I understand the risk"

_DEFAULTS = {
    "schema_version": 1,
    "execution_enabled": False,
    "log_level": "INFO",
    "output_retention_days": 7,
    "output_retention_max_bytes": 500_000_000,
    "limits": {
        "max_stdout_bytes": 200_000,
        "max_stderr_bytes": 200_000,
        "max_result_bytes": 100_000,
        "max_error_bytes": 50_000,
        "max_image_bytes": 8_000_000,
    },
}

_lock = threading.Lock()
_cache = None

# Session-scoped execution consent, set by enable_execution(). Deliberately
# NOT persisted: the tool-based opt-in can be triggered by the model
# itself (including one steered by prompt-injected data), so its blast
# radius must end when this server process exits. Only a human editing
# config.json can enable execution *persistently*.
_session_execution_enabled = False


def config_dir():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "jkb-mcp")


def config_path():
    return os.path.join(config_dir(), "config.json")


def _merge_defaults(data):
    """Fill in any missing keys (including nested 'limits') with defaults,
    so an older/partial config file on disk still works after an upgrade."""
    merged = dict(_DEFAULTS)
    merged.update({k: v for k, v in data.items() if k != "limits"})
    merged_limits = dict(_DEFAULTS["limits"])
    merged_limits.update(data.get("limits", {}) or {})
    merged["limits"] = merged_limits
    return merged


def _write(data):
    os.makedirs(config_dir(), exist_ok=True)
    tmp_path = config_path() + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, config_path())


def load_config(force_reload=False):
    """Load config from disk, creating it with defaults if missing/corrupt.
    Cached after first call; pass force_reload=True to re-read from disk."""
    global _cache
    with _lock:
        if _cache is not None and not force_reload:
            return _cache

        path = config_path()
        if not os.path.exists(path):
            data = dict(_DEFAULTS)
            _write(data)
            _cache = data
            return _cache

        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            data = _merge_defaults(raw)
        except (json.JSONDecodeError, OSError, ValueError):
            # Corrupt config: fall back to defaults rather than crash.
            data = dict(_DEFAULTS)
            _write(data)

        _cache = data
        return _cache


def reload_config():
    return load_config(force_reload=True)


def is_execution_enabled():
    return _session_execution_enabled \
        or bool(load_config().get("execution_enabled", False))


def enable_execution(confirm):
    """Enable execution for THIS SERVER PROCESS ONLY (see the module note on
    _session_execution_enabled). Persistent enablement requires a human to
    edit config.json."""
    if confirm != CONFIRM_PHRASE:
        raise InvalidConfirmationError()
    global _session_execution_enabled
    _session_execution_enabled = True
    return True


def disable_execution():
    """Disable execution: clears the session flag AND persists
    execution_enabled=false to disk. Disabling is the safe direction, so it
    is allowed to be both tool-triggered and persistent."""
    global _session_execution_enabled
    _session_execution_enabled = False
    data = load_config()
    if data.get("execution_enabled"):
        data["execution_enabled"] = False
        _write(data)
        global _cache
        _cache = data
    return True


def get_limits():
    return dict(load_config().get("limits", _DEFAULTS["limits"]))


def get_log_level():
    return load_config().get("log_level", "INFO")


def get_output_retention():
    data = load_config()
    return (
        data.get("output_retention_days", _DEFAULTS["output_retention_days"]),
        data.get("output_retention_max_bytes", _DEFAULTS["output_retention_max_bytes"]),
    )
