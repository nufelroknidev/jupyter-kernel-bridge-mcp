"""Saves captured cell images to disk and sweeps old ones so the output
directory never grows unbounded over long-term use."""

import base64
import hashlib
import os
import threading
import time

from .logging_setup import get_logger

log = get_logger("jkb_mcp.image_store")

MIME_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/svg+xml": "svg",
}

_sweep_lock = threading.Lock()
_call_counter = {"n": 0}
SWEEP_EVERY_N_CALLS = 50


def output_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "jkb-mcp", "outputs")


def _kernel_tag(connection_file):
    return hashlib.sha1(connection_file.encode("utf-8")).hexdigest()[:8]


def save_image(mime, data, connection_file, counter, now_ms):
    """Save one image. `data` is base64 text for png/jpeg, raw XML text for svg.
    `now_ms` must be supplied by the caller (epoch milliseconds) -- this module
    does not call time.time() internally for the filename to keep it testable."""
    os.makedirs(output_dir(), exist_ok=True)
    ext = MIME_EXT.get(mime, "bin")
    tag = _kernel_tag(connection_file) if connection_file else "unknown"
    filename = f"img_{tag}_{now_ms}_{counter}.{ext}"
    path = os.path.join(output_dir(), filename)

    if mime == "image/svg+xml":
        with open(path, "w", encoding="utf-8") as f:
            f.write(data)
    else:
        with open(path, "wb") as f:
            f.write(base64.b64decode(data))

    return path


def maybe_sweep(retention_days, max_total_bytes):
    """Call after every save; only actually sweeps every SWEEP_EVERY_N_CALLS
    invocations to keep the common-path cost near zero."""
    with _sweep_lock:
        _call_counter["n"] += 1
        if _call_counter["n"] % SWEEP_EVERY_N_CALLS != 0:
            return
    sweep(retention_days, max_total_bytes)


def sweep(retention_days, max_total_bytes):
    """Delete files older than retention_days, then -- if still over
    max_total_bytes -- delete oldest-first until under the cap."""
    d = output_dir()
    if not os.path.isdir(d):
        return

    with _sweep_lock:
        try:
            entries = []
            for name in os.listdir(d):
                path = os.path.join(d, name)
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                entries.append((path, stat.st_mtime, stat.st_size))
        except OSError as e:
            log.warning(f"image_store sweep: could not list {d}: {e}")
            return

        now = time.time()
        cutoff = now - retention_days * 86400
        kept = []
        for path, mtime, size in entries:
            if mtime < cutoff:
                try:
                    os.remove(path)
                except OSError as e:
                    log.warning(f"image_store sweep: could not remove {path}: {e}")
                    kept.append((path, mtime, size))
            else:
                kept.append((path, mtime, size))

        total = sum(size for _, _, size in kept)
        if total > max_total_bytes:
            kept.sort(key=lambda t: t[1])  # oldest first
            for path, mtime, size in kept:
                if total <= max_total_bytes:
                    break
                try:
                    os.remove(path)
                    total -= size
                except OSError as e:
                    log.warning(f"image_store sweep: could not remove {path}: {e}")
