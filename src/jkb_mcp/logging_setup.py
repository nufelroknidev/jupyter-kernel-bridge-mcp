"""Rotating file logger. Never touches stdout -- the MCP stdio transport
reserves stdout for the JSON-RPC channel."""

import logging
import logging.handlers
import os
import threading

from . import config

_configured = False
_lock = threading.Lock()


def log_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "jkb-mcp", "logs")


def configure_logging():
    global _configured
    with _lock:
        if _configured:
            return
        os.makedirs(log_dir(), exist_ok=True)
        log_path = os.path.join(log_dir(), "server.log")

        handler = logging.handlers.RotatingFileHandler(
            log_path, maxBytes=5_000_000, backupCount=5, encoding="utf-8"
        )
        formatter = logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s"
        )
        handler.setFormatter(formatter)

        level = getattr(logging, str(config.get_log_level()).upper(), logging.INFO)

        # Attach to our package logger plus jupyter_client/mcp so their
        # diagnostics land in the same file instead of nowhere.
        for name in ("jkb_mcp", "jupyter_client", "mcp"):
            logger = logging.getLogger(name)
            logger.setLevel(level)
            logger.addHandler(handler)
            logger.propagate = False

        _configured = True


def get_logger(name):
    configure_logging()
    return logging.getLogger(name)
