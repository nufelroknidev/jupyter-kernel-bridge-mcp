"""Connects to a kernel, executes code, collects output -- hardened version
of the prototype's run_code: per-kernel locking, message filtering by
execution id, real timeout+interrupt, output size caps, image capture.
"""

import hashlib
import os
import re
import threading
import time

import jupyter_client

from . import config, image_store, kernels, output_limits
from .errors import KernelBusyError, KernelDiedMidExecutionError
from .logging_setup import get_logger

try:
    import msvcrt
except ImportError:  # non-Windows (CI containers, dev shells): thread lock only
    msvcrt = None

log = get_logger("jkb_mcp.executor")

_locks_guard = threading.Lock()
_kernel_locks = {}

LOCK_ACQUIRE_TIMEOUT = 0.5


def _lock_file_path(connection_file):
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "jkb-mcp", "locks")
    tag = hashlib.sha1(connection_file.encode("utf-8")).hexdigest()[:16]
    return os.path.join(d, f"kernel-{tag}.lock")


class _KernelLock:
    """One-execution-per-kernel lock that holds across *processes*, not just
    threads: multiple MCP server instances (e.g. two Claude Code sessions)
    talk to the same machine-global kernels, so a threading.Lock alone cannot
    deliver the KernelBusyError guarantee. The thread lock serializes within
    this process; an msvcrt byte-range lock on a per-kernel lock file
    serializes across processes."""

    def __init__(self, connection_file):
        self._thread_lock = threading.Lock()
        self._lock_path = _lock_file_path(connection_file)
        self._fd = None

    def acquire(self, timeout):
        if not self._thread_lock.acquire(timeout=timeout):
            return False
        if msvcrt is None:
            return True
        deadline = time.monotonic() + timeout
        try:
            os.makedirs(os.path.dirname(self._lock_path), exist_ok=True)
            fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR)
        except OSError as e:
            # Lock file unavailable: fall back to thread-level locking only
            # rather than refusing to execute at all.
            log.warning(f"could not open kernel lock file {self._lock_path}: {e}")
            return True
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                self._fd = fd
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    self._thread_lock.release()
                    return False
                time.sleep(0.05)

    def release(self):
        if self._fd is not None:
            try:
                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        self._thread_lock.release()


def _get_kernel_lock(path):
    with _locks_guard:
        lock = _kernel_locks.get(path)
        if lock is None:
            lock = _KernelLock(path)
            _kernel_locks[path] = lock
        return lock


# Persistent per-kernel clients: opening ZMQ channels and waiting for ready
# on every call costs a noticeable fixed overhead per execution; reusing one
# connected client per connection file removes it. Callers must hold the
# kernel's lock while using the client. Stale iopub traffic from earlier
# executions is harmless -- the read loop filters by parent msg_id.
_clients_guard = threading.Lock()
_clients = {}


def get_client(path):
    """Return a connected, ready BlockingKernelClient for this connection
    file, creating and caching it on first use."""
    with _clients_guard:
        client = _clients.get(path)
    if client is not None:
        return client
    client = jupyter_client.BlockingKernelClient()
    client.load_connection_file(path)
    client.start_channels()
    client.wait_for_ready(timeout=10)
    with _clients_guard:
        existing = _clients.get(path)
        if existing is not None:
            try:
                client.stop_channels()
            except Exception:
                pass
            return existing
        _clients[path] = client
    return client


def invalidate_client(path):
    """Drop (and close) the cached client for a connection file. Call after
    kernel restart/shutdown or on unexpected channel errors."""
    with _clients_guard:
        client = _clients.pop(path, None)
    if client is not None:
        try:
            client.stop_channels()
        except Exception:
            pass


def send_interrupt(connection_file, wait_reply=10):
    """Send an interrupt_request on the control channel. Works even if the
    kernel is currently busy (doesn't require wait_for_ready, which would
    itself block behind the busy execution)."""
    client = jupyter_client.BlockingKernelClient()
    client.load_connection_file(connection_file)
    # Control channel only -- see kernels.probe_kernel for why starting
    # unused channels (especially hb) is a liability.
    client.start_channels(shell=False, iopub=False, stdin=False,
                          control=True, hb=False)
    try:
        msg = client.session.msg("interrupt_request", {})
        client.control_channel.send(msg)
        reply = client.get_control_msg(timeout=wait_reply)
        return reply["content"]
    finally:
        client.stop_channels()


def interrupt_by_path(connection_file, wait_reply=10):
    """Interrupt a kernel the right way for how it was started. Kernels this
    server owns need KernelManager.interrupt_kernel() -- on Windows they use
    an interrupt event handle, and a control-channel interrupt_request is a
    silent no-op ("Interrupt message not supported on Windows"). External
    kernels get the control-channel message as before -- which, on Windows,
    may equally be a no-op if the owning app started them in event-handle
    mode, so callers should not promise the interrupt landed (see
    interrupt_reliability_note)."""
    from . import lifecycle
    km = lifecycle.get_manager(connection_file)
    if km is not None:
        km.interrupt_kernel()
        return {"status": "ok", "via": "kernel manager"}
    return send_interrupt(connection_file, wait_reply=wait_reply)


def interrupt_reliability_note(connection_file):
    """Honest caveat about what an interrupt can and cannot do, measured on
    Windows (see docs/CHANGELOG.md): even a correctly delivered
    interrupt only takes effect between Python bytecode operations, so a
    kernel inside a blocking C call (time.sleep, network/file reads,
    long native NumPy ops) stays busy until that call returns on its own.
    External kernels have the extra failure mode that the control-channel
    interrupt may be ignored entirely (event-handle kernels, e.g. VS Code's)."""
    from . import lifecycle
    if lifecycle.get_manager(connection_file) is not None:
        return (
            "The interrupt was delivered, but it only takes effect between "
            "Python operations -- a kernel inside a blocking C call (e.g. "
            "time.sleep, network/file I/O, a long native computation) stays "
            "busy until that call finishes. Calls in the meantime will "
            "report the kernel as busy; restart_kernel forces a fresh "
            "process immediately."
        )
    return (
        "This kernel is owned by another application; on Windows a "
        "control-channel interrupt may have no effect on it. If the kernel "
        "stays busy, interrupt or restart it from the owning app (e.g. "
        "VS Code), or use start_kernel for a fully controllable kernel."
    )


# A kernel killed mid-execution doesn't error the ZMQ sockets -- they just
# go silent, which is also what a busy-but-quiet kernel looks like. After
# this many seconds of iopub silence, ask the control channel (which a
# busy-but-alive kernel answers from a separate thread) whether anyone is
# home; this many consecutive misses = presumed dead. Without this, a
# crashed kernel burns the caller's full timeout before the bad news.
DEATH_CHECK_SILENCE_SECONDS = 3.0
DEATH_CHECK_MISSES = 2


class DeathWatch:
    """Mid-execution kernel-death detector for iopub read loops. Call
    note_activity() on every received message; call presumed_dead() from the
    read loop's timeout branch. Cheap: probes only after sustained silence,
    never on the per-message hot path."""

    def __init__(self, connection_file):
        self._path = connection_file
        self._last_signal = time.monotonic()
        self._misses = 0

    def note_activity(self):
        self._last_signal = time.monotonic()
        self._misses = 0

    def presumed_dead(self):
        if time.monotonic() - self._last_signal < DEATH_CHECK_SILENCE_SECONDS:
            return False
        if kernels.probe_busy(self._path):
            self.note_activity()  # alive, just busy and quiet
            return False
        self._misses += 1
        self._last_signal = time.monotonic()
        return self._misses >= DEATH_CHECK_MISSES


def _strip_ansi(text):
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _run_locked(code, connection_file, kernel_index, timeout):
    limits = config.get_limits()

    try:
        client = get_client(connection_file)
    except Exception:
        invalidate_client(connection_file)
        raise

    stdout = output_limits.BoundedTextAccumulator(limits["max_stdout_bytes"])
    stderr = output_limits.BoundedTextAccumulator(limits["max_stderr_bytes"])
    result_text = None
    error_text = None
    images = []
    timed_out = False
    interrupt_note = None

    try:
        msg_id = client.execute(code)
        # Monotonic clock: a wall-clock (NTP) adjustment mid-execution must
        # not stretch or collapse the timeout.
        deadline = time.monotonic() + timeout
        finished = False
        img_counter = 0
        watch = DeathWatch(connection_file)

        while time.monotonic() < deadline:
            # Auto-answer any input() prompt instead of hanging headlessly.
            try:
                if client.stdin_channel.msg_ready():
                    client.stdin_channel.get_msg(timeout=0)
                    client.input("")
            except Exception:
                pass

            remaining = max(0.05, min(1.0, deadline - time.monotonic()))
            try:
                msg = client.get_iopub_msg(timeout=remaining)
            except Exception:
                if watch.presumed_dead():
                    raise KernelDiedMidExecutionError(
                        kernel_index, connection_file
                    )
                continue

            watch.note_activity()
            if msg.get("parent_header", {}).get("msg_id") != msg_id:
                continue

            msg_type = msg["msg_type"]
            content = msg["content"]

            if msg_type == "stream":
                if content["name"] == "stdout":
                    stdout.append(content["text"])
                elif content["name"] == "stderr":
                    stderr.append(content["text"])

            elif msg_type in ("execute_result", "display_data"):
                data = content.get("data", {})
                image_saved = False
                now_ms = int(time.time() * 1000)
                for mime in ("image/png", "image/jpeg", "image/svg+xml"):
                    if mime in data:
                        payload = data[mime]
                        is_svg = mime == "image/svg+xml"
                        if output_limits.image_within_limit(
                            payload, limits["max_image_bytes"], is_svg=is_svg
                        ):
                            img_counter += 1
                            path = image_store.save_image(
                                mime, payload, connection_file, img_counter, now_ms
                            )
                            images.append(path)
                            image_saved = True
                        else:
                            stdout.append(
                                f"[image ({mime}) exceeded "
                                f"{limits['max_image_bytes']:,} bytes and was "
                                "discarded -- reduce figure size/DPI]\n"
                            )
                text = data.get("text/plain", "")
                if msg_type == "execute_result":
                    result_text = output_limits.cap_text(text, limits["max_result_bytes"])
                elif text and not image_saved:
                    stdout.append(f"[display] {text}\n")

            elif msg_type == "error":
                tb = _strip_ansi("\n".join(content["traceback"]))
                error_text = output_limits.cap_text(tb, limits["max_error_bytes"])

            elif msg_type == "status" and content.get("execution_state") == "idle":
                finished = True
                break

        if not finished:
            timed_out = True
            try:
                interrupt_by_path(connection_file)
                interrupt_note = interrupt_reliability_note(connection_file)
            except Exception as e:
                log.warning(f"interrupt after timeout failed: {e}")
                interrupt_note = f"The interrupt attempt itself failed: {e}"

    except Exception:
        # Unexpected channel/session failure: this client may be wedged --
        # drop it so the next call reconnects fresh.
        invalidate_client(connection_file)
        raise

    retention_days, retention_bytes = config.get_output_retention()
    if images:
        image_store.maybe_sweep(retention_days, retention_bytes)

    return {
        "stdout": stdout.get(),
        "stderr": stderr.get(),
        "result": result_text,
        "error": error_text,
        "images": images,
        "timed_out": timed_out,
        "interrupt_note": interrupt_note,
        "kernel_index": kernel_index,
    }


def run_code(code, kernel=0, timeout=60, explicit_index=False):
    """Resolve a live kernel, execute code, return a result dict.
    Raises BridgeError subclasses (kernels.select_kernel, KernelBusyError)
    on infra failures; execution errors from the user's own code land in the
    'error' field of the returned dict, not as an exception.
    """
    path, actual_index, notice = kernels.select_kernel(
        index=kernel, explicit_index=explicit_index
    )

    lock = _get_kernel_lock(path)
    if not lock.acquire(timeout=LOCK_ACQUIRE_TIMEOUT):
        raise KernelBusyError(actual_index)

    try:
        result = _run_locked(code, path, actual_index, timeout)
    finally:
        lock.release()

    result["notice"] = notice
    return result


INTERRUPT_GRACE_SECONDS = 5.0


def interrupt(kernel=0, force=False, grace=INTERRUPT_GRACE_SECONDS):
    """Interrupt a kernel by index/name, then TRACK whether the interrupt
    actually landed (the kernel answers shell probes again) instead of just
    hoping. Goes straight to the connection file, bypassing the liveness
    probe -- a stuck kernel won't answer health checks, which is exactly the
    situation this exists to fix.

    On Windows an interrupt cannot break a blocking C call (time.sleep,
    network/file I/O), so it may never land. force=False reports that
    honestly and suggests escalation; force=True escalates automatically:
    after the grace period, a server-owned kernel is hard-restarted (fresh
    process, same connection file, state lost). External kernels are never
    force-killed -- that's the owning application's call.
    """
    from . import lifecycle
    files = kernels.find_kernel_connection_files()
    if isinstance(kernel, str):
        path, kernel = kernels.resolve_name(files, kernel)
    else:
        kernels.check_index(kernel, len(files))
        path = files[kernel]

    content = interrupt_by_path(path)

    landed = False
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if kernels.probe_kernel(path, timeout=0.75):
            landed = True
            break
        time.sleep(0.4)

    result = {"kernel_index": kernel, "path": path, "reply": content,
              "landed": landed, "forced": False}
    if landed or not force:
        if not landed:
            result["note"] = (
                f"The kernel still hasn't gone idle {grace:.0f}s after the "
                "interrupt -- it is likely inside a blocking C call "
                "(time.sleep, network/file I/O) that Windows interrupts "
                "cannot break. Retry with force=True to hard-restart it "
                "(state will be lost), or wait for the call to finish."
            )
        return result

    km = lifecycle.get_manager(path)
    if km is None:
        result["note"] = (
            "The interrupt did not land and this kernel is owned by another "
            "application, so it cannot be force-restarted from here. "
            "Restart it from the owning app (e.g. VS Code), or use "
            "start_kernel for a fully controllable kernel."
        )
        return result

    log.info(f"force interrupt: hard-restarting stuck managed kernel {path}")
    km.restart_kernel(now=True)
    lifecycle._wait_ready(km)
    kernels._probe_cache.pop(path, None)
    invalidate_client(path)
    result["forced"] = True
    result["note"] = (
        "The interrupt did not land within the grace period, so the kernel "
        "was hard-restarted (fresh process, same connection file). All "
        "in-memory state was lost."
    )
    return result
