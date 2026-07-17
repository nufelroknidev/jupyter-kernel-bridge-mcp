"""Server-owned kernel lifecycle: start, restart, shutdown.

Kernels started here are true children of this MCP server process, managed
via jupyter_client.KernelManager -- so unlike VS Code-owned kernels, we can
genuinely restart or shut them down. Connection files land in the standard
jupyter runtime directory, so kernels.py discovery/list_kernels/run_python
see them exactly like any other kernel.

For kernels we do NOT own (e.g. started by VS Code), a real restart is
impossible from outside -- the owning application holds the process handle.
The best available action is a protocol-level shutdown_request(restart=True)
on the control channel, which asks the kernel process to exit; whether it
comes back depends on the owner (recent VS Code Jupyter extensions
auto-restart a dead kernel, but this is not guaranteed).
"""

import atexit
import os
import threading
import uuid

import jupyter_client
from jupyter_client import KernelManager
from jupyter_core.paths import jupyter_runtime_dir

from . import executor, kernels
from .errors import BridgeError, NotManagedKernelError
from .logging_setup import get_logger

log = get_logger("jkb_mcp.lifecycle")

_guard = threading.Lock()
_managed = {}  # connection_file path -> KernelManager

START_READY_TIMEOUT = 60


def _wait_ready(km, timeout=START_READY_TIMEOUT):
    kc = km.client()
    kc.start_channels()
    try:
        kc.wait_for_ready(timeout=timeout)
    finally:
        kc.stop_channels()


def start_kernel(kernel_name="python3", cwd=None):
    """Start a new kernel owned by this server. Returns its connection file
    path (discoverable by list_kernels as the most recent kernel)."""
    km = KernelManager(kernel_name=kernel_name)
    # Pin the connection file into the standard runtime dir with the
    # kernel-*.json naming that discovery globs for; otherwise KernelManager
    # may use an unmatchable temp filename and the kernel stays invisible
    # to list_kernels/run_python.
    runtime_dir = jupyter_runtime_dir()
    os.makedirs(runtime_dir, exist_ok=True)
    km.connection_file = os.path.join(
        runtime_dir, f"kernel-jkb-{uuid.uuid4().hex}.json"
    )
    try:
        if cwd:
            km.start_kernel(cwd=cwd)
        else:
            km.start_kernel()
        _wait_ready(km)
    except Exception as e:
        try:
            km.shutdown_kernel(now=True)
        except Exception:
            pass
        raise BridgeError(
            f"Failed to start kernel '{kernel_name}': {e}. "
            "Check that the kernelspec exists (jupyter kernelspec list) and "
            "that ipykernel is installed in that environment."
        )

    with _guard:
        _managed[km.connection_file] = km
    log.info(f"started managed kernel {km.connection_file}")
    return km.connection_file


def get_manager(connection_file):
    with _guard:
        return _managed.get(connection_file)


def is_managed(connection_file):
    return get_manager(connection_file) is not None


def restart_kernel(kernel_index=0):
    """Restart a kernel by index. Managed kernels get a real process restart
    (same connection file, fresh state). External kernels get a best-effort
    shutdown_request(restart=True); the owning app decides if it respawns."""
    files = kernels.find_kernel_connection_files()
    if isinstance(kernel_index, str):
        path, kernel_index = kernels.resolve_name(files, kernel_index)
    else:
        kernels.check_index(kernel_index, len(files))
        path = files[kernel_index]

    km = get_manager(path)
    if km is not None:
        km.restart_kernel(now=False)
        _wait_ready(km)
        kernels._probe_cache.pop(path, None)
        executor.invalidate_client(path)
        return {"kernel_index": kernel_index, "path": path, "managed": True,
                "message": "Kernel restarted (fresh state, same connection file)."}

    # External kernel: protocol-level restart request. Control channel only
    # (see kernels.probe_kernel for why unused channels are a liability).
    client = jupyter_client.BlockingKernelClient()
    client.load_connection_file(path)
    client.start_channels(shell=False, iopub=False, stdin=False,
                          control=True, hb=False)
    try:
        msg = client.session.msg("shutdown_request", {"restart": True})
        client.control_channel.send(msg)
        reply = client.get_control_msg(timeout=10)
        content = reply.get("content", {})
    finally:
        client.stop_channels()
    kernels._probe_cache.pop(path, None)
    executor.invalidate_client(path)
    return {"kernel_index": kernel_index, "path": path, "managed": False,
            "message": (
                f"shutdown_request(restart=True) sent; kernel replied {content}. "
                "This kernel is owned by another application (likely VS Code), "
                "which controls whether it actually comes back -- check the "
                "notebook UI, or use start_kernel to get a fully controllable one."
            )}


def shutdown_kernel(kernel_index=0):
    """Shut down a kernel this server started. Refuses external kernels --
    killing another application's kernel from outside is destructive."""
    files = kernels.find_kernel_connection_files()
    if isinstance(kernel_index, str):
        path, kernel_index = kernels.resolve_name(files, kernel_index)
    else:
        kernels.check_index(kernel_index, len(files))
        path = files[kernel_index]

    km = get_manager(path)
    if km is None:
        raise NotManagedKernelError(kernel_index, path)

    km.shutdown_kernel(now=False)
    with _guard:
        _managed.pop(path, None)
    kernels._probe_cache.pop(path, None)
    executor.invalidate_client(path)
    log.info(f"shut down managed kernel {path}")
    return {"kernel_index": kernel_index, "path": path}


def list_kernelspecs():
    """Return {name: {display_name, language, path}} of installed kernelspecs
    usable with start_kernel(kernel_name=...)."""
    from jupyter_client.kernelspec import KernelSpecManager
    specs = KernelSpecManager().get_all_specs()
    out = {}
    for name, info in specs.items():
        spec = info.get("spec", {})
        out[name] = {
            "display_name": spec.get("display_name", name),
            "language": spec.get("language", "unknown"),
            "path": info.get("resource_dir", ""),
        }
    return out


def managed_kernels():
    with _guard:
        return list(_managed.keys())


def _shutdown_all():
    with _guard:
        items = list(_managed.items())
        _managed.clear()
    for path, km in items:
        try:
            executor.invalidate_client(path)
            km.shutdown_kernel(now=True)
            log.info(f"shut down managed kernel at exit: {path}")
        except Exception as e:
            log.warning(f"failed to shut down {path} at exit: {e}")


atexit.register(_shutdown_all)
