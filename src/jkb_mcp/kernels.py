"""Kernel connection-file discovery, corruption handling, and liveness probing
with an ordered fallback so a dead top candidate doesn't have to be a hard
failure in the common "just use the most recent kernel" case.

Dev machines accumulate large numbers of stale connection files over time
(this one had 240+ during testing) -- probing must stay bounded and
parallelized, or a cold list_kernels/fallback call could take minutes.
"""

import glob
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import jupyter_client

from .errors import (
    CorruptConnectionFileError,
    DeadKernelError,
    KernelBusyError,
    NoKernelFilesFoundError,
    NoLiveKernelError,
)
from .logging_setup import get_logger

log = get_logger("jkb_mcp.kernels")

REQUIRED_KEYS = ("shell_port", "iopub_port", "stdin_port", "control_port", "hb_port", "key")

# Bounds so a machine with hundreds of stale connection files (common after
# long-term use -- VS Code doesn't clean these up on its own) never turns a
# simple "list kernels" or "find a live one" call into a multi-minute scan.
MAX_CANDIDATES_TO_LIST = 20
MAX_FALLBACK_ATTEMPTS = 5
PROBE_WORKERS = 8


def search_dirs():
    appdata = os.environ.get("APPDATA") or os.path.expanduser(r"~\AppData\Roaming")
    temp = os.environ.get("TEMP") or os.environ.get("TMP") \
        or os.path.expanduser(r"~\AppData\Local\Temp")
    return [
        os.path.join(appdata, "jupyter", "runtime"),
        temp,
    ]


def search_patterns():
    return [os.path.join(d, "kernel-*.json") for d in search_dirs()]


def _safe_mtime(path):
    """mtime that tolerates the file vanishing between glob and stat --
    VS Code cleans up stale connection files at arbitrary times, and a
    FileNotFoundError mid-sort used to take down the whole discovery call."""
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _validate_connection_file(path):
    """Raises CorruptConnectionFileError if the file isn't usable JSON with
    the keys jupyter_client needs. Returns the parsed dict on success."""
    try:
        # utf-8-sig: some Windows tools write a BOM; plain utf-8 json.load
        # would reject an otherwise perfectly good connection file.
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        raise CorruptConnectionFileError(path, f"invalid JSON: {e}")
    except OSError as e:
        raise CorruptConnectionFileError(path, f"could not read file: {e}")

    missing = [k for k in REQUIRED_KEYS if k not in data]
    if missing:
        raise CorruptConnectionFileError(path, f"missing keys: {', '.join(missing)}")
    return data


def find_kernel_connection_files():
    """Return all *valid* connection files, sorted newest first. Corrupt
    files are logged and skipped rather than aborting discovery entirely.
    Cheap: only stats + globs, never opens a socket."""
    candidates = []
    for pattern in search_patterns():
        candidates.extend(glob.glob(pattern))

    if not candidates:
        raise NoKernelFilesFoundError(search_dirs())

    # Sort by mtime first so validation (and later probing) work newest-first
    # without needing to validate files we'll never reach anyway.
    candidates.sort(key=_safe_mtime, reverse=True)

    valid = []
    for path in candidates:
        try:
            _validate_connection_file(path)
            valid.append(path)
        except CorruptConnectionFileError as e:
            log.warning(str(e))

    if not valid:
        raise NoKernelFilesFoundError(search_dirs())

    return valid


def probe_kernel(connection_file, timeout=1.5):
    """Cheap liveness check: open channels and send a kernel_info_request on
    the shell channel. Much faster/more decisive against a dead kernel than
    wait_for_ready, and near-instant (tens of ms) against a live one."""
    client = jupyter_client.BlockingKernelClient()
    try:
        client.load_connection_file(connection_file)
        # Shell channel ONLY. Starting all five channels for a one-message
        # probe is wasteful -- and jupyter_client's HBChannel thread can
        # wedge forever inside zmq socket.connect under concurrent client
        # churn, deadlocking stop_channels (observed live; parallel probing
        # made it frequent). No hb channel, no wedge.
        client.start_channels(shell=True, iopub=False, stdin=False,
                              control=False, hb=False)
        client.kernel_info()
        try:
            reply = client.get_shell_msg(timeout=timeout)
            return reply is not None
        except Exception:
            return False
    except Exception as e:
        log.debug(f"probe_kernel({connection_file}) failed to connect: {e}")
        return False
    finally:
        try:
            client.stop_channels()
        except Exception:
            pass


_probe_cache = {}
_PROBE_CACHE_TTL = 3.0


def _cached_probe(path, timeout):
    now = time.time()
    cached = _probe_cache.get(path)
    if cached and now - cached[0] < _PROBE_CACHE_TTL:
        return cached[1]
    result = probe_kernel(path, timeout=timeout)
    _probe_cache[path] = (now, result)
    return result


# Busy probes run only after a shell probe already failed, so they sit on
# the latency-critical failure path. A live-but-busy kernel's control thread
# answers in milliseconds; 0.75s is generous while keeping the worst-case
# "everything is a stale file" scan from doubling in wall-clock.
BUSY_PROBE_TIMEOUT = 0.75


def probe_busy(connection_file, timeout=BUSY_PROBE_TIMEOUT):
    """Distinguish BUSY from DEAD. A kernel stuck executing user code won't
    answer shell-channel probes, but ipykernel serves the control channel
    from a separate thread -- so a kernel_info_request there gets a reply
    from a busy-but-alive kernel and nothing from a dead one."""
    client = jupyter_client.BlockingKernelClient()
    try:
        client.load_connection_file(connection_file)
        # Control channel ONLY (see probe_kernel for why not all five).
        client.start_channels(shell=False, iopub=False, stdin=False,
                              control=True, hb=False)
        msg = client.session.msg("kernel_info_request", {})
        client.control_channel.send(msg)
        return client.get_control_msg(timeout=timeout) is not None
    except Exception:
        return False
    finally:
        try:
            client.stop_channels()
        except Exception:
            pass


PROBE_GRACE_SECONDS = 1.0


def _probe_with_grace(path, timeout):
    """Probe with one retry after a short grace period. A kernel that just
    received an interrupt (e.g. after a run_python timeout) can briefly
    ignore kernel_info requests while it unwinds -- and a cached negative
    probe would then wrongly fail the caller's immediate retry too. The
    retry bypasses the cache and overwrites any stale negative. Costs time
    only in the (rare) failure path."""
    if _cached_probe(path, timeout):
        return True
    time.sleep(PROBE_GRACE_SECONDS)
    result = probe_kernel(path, timeout=timeout)
    _probe_cache[path] = (time.time(), result)
    return result


def _probe_many(paths, timeout):
    """Probe several candidates concurrently. Returns {path: bool}."""
    results = {}
    uncached = [p for p in paths if p not in _probe_cache
                or time.time() - _probe_cache[p][0] >= _PROBE_CACHE_TTL]
    for p in paths:
        if p not in uncached:
            results[p] = _probe_cache[p][1]

    if uncached:
        with ThreadPoolExecutor(max_workers=min(PROBE_WORKERS, len(uncached))) as ex:
            futures = {ex.submit(probe_kernel, p, timeout): p for p in uncached}
            for fut in as_completed(futures):
                p = futures[fut]
                alive = fut.result()
                _probe_cache[p] = (time.time(), alive)
                results[p] = alive

    return results


def check_index(index, count):
    """Validate a kernel index strictly: integers only, 0 <= index < count.
    Negative indices are rejected rather than falling through to Python's
    from-the-end indexing, which would silently target the *oldest* kernel."""
    if not isinstance(index, int) or isinstance(index, bool) \
            or not 0 <= index < count:
        raise NoLiveKernelError(
            [(f"index {index!r}", f"out of range (0..{count - 1})")]
        )


def resolve_name(files, name):
    """Resolve a connection-file (base)name to (path, index) within `files`.
    Names are stable across new kernels appearing, unlike positional indices.
    Accepts an exact basename or a unique substring of one."""
    exact = [p for p in files if os.path.basename(p) == name]
    if len(exact) == 1:
        return exact[0], files.index(exact[0])
    partial = [p for p in files if name in os.path.basename(p)]
    if len(partial) == 1:
        return partial[0], files.index(partial[0])
    if len(partial) > 1:
        raise NoLiveKernelError(
            [(name, f"matches {len(partial)} kernel files -- be more specific")]
        )
    raise NoLiveKernelError([(name, "no kernel connection file by that name")])


def _require_responsive(path, index, probe_timeout):
    """Raise the *right* error for an explicitly named kernel that doesn't
    answer a shell probe: KernelBusyError if it's alive but executing
    (answers on the control channel), DeadKernelError only if truly gone.
    A busy kernel misreported as dead sends callers down the wrong recovery
    path (restart) instead of the right one (wait / interrupt)."""
    if _probe_with_grace(path, probe_timeout):
        return
    if probe_busy(path):
        raise KernelBusyError(index)
    raise DeadKernelError(index, path)


def select_kernel(index=0, probe_timeout=1.5, explicit_index=False):
    """Pick a connection file by index or by connection-file name.

    `index` may be an int (position in the newest-first list) or a string
    (connection-file basename or unique substring -- stable across new
    kernels appearing). A string is always treated as explicit.

    If explicit_index is True, the caller named a specific kernel -- honor it
    exactly: probe only that one, fail loud (DeadKernelError) if it's dead,
    never silently substitute a different kernel.

    If explicit_index is False (the default "most recent" case), probe
    candidates in mtime order starting at `index`, falling through to the
    next-most-recent only if the current one is dead, up to
    MAX_FALLBACK_ATTEMPTS candidates. Returns (path, actual_index_used, notice)
    where notice is None unless a fallback happened.
    """
    files = find_kernel_connection_files()

    if isinstance(index, str):
        path, i = resolve_name(files, index)
        _require_responsive(path, i, probe_timeout)
        return path, i, None

    check_index(index, len(files))

    if explicit_index:
        path = files[index]
        _require_responsive(path, index, probe_timeout)
        return path, index, None

    attempts = []
    limit = min(len(files), index + MAX_FALLBACK_ATTEMPTS)
    for i in range(index, limit):
        path = files[i]
        if _cached_probe(path, probe_timeout):
            notice = None
            if i != index:
                notice = f"used kernel index {i} (index {index} was unresponsive)"
            return path, i, notice
        # Busy is not dead: a kernel mid-execution ignores shell probes but
        # answers on the control channel. Report it as busy instead of
        # walking past it -- silently substituting a *different* kernel
        # (different state!) for a merely-busy one would be worse than
        # failing, and "none responded" would send callers to restart.
        if probe_busy(path):
            raise KernelBusyError(i)
        attempts.append((path, "no response to health check"))

    # Last chance: the top candidate may just be unwinding an interrupt
    # (common right after a run timeout). One grace re-probe before telling
    # the caller nothing is alive.
    path = files[index]
    time.sleep(PROBE_GRACE_SECONDS)
    if probe_kernel(path, timeout=probe_timeout):
        _probe_cache[path] = (time.time(), True)
        return path, index, None

    if limit < len(files):
        attempts.append((f"... {len(files) - limit} more not checked", "stopped after "
                          f"{MAX_FALLBACK_ATTEMPTS} attempts"))

    raise NoLiveKernelError(attempts)


def describe_kernels(probe_timeout=1.5, max_list=MAX_CANDIDATES_TO_LIST):
    """List the most recent candidates with age and liveness, for the
    list_kernels tool. Bounded and probed in parallel so a machine with many
    stale connection files stays fast."""
    try:
        files = find_kernel_connection_files()
    except NoKernelFilesFoundError:
        return []

    shown = files[:max_list]
    liveness = _probe_many(shown, probe_timeout)

    # Second pass for the non-responders: busy (executing, control channel
    # answers) reads very differently from dead (stale file) to a caller
    # deciding whether to wait, interrupt, or clean up.
    unresponsive = [p for p in shown if not liveness.get(p)]
    busy = {}
    if unresponsive:
        with ThreadPoolExecutor(
            max_workers=min(PROBE_WORKERS, len(unresponsive))
        ) as ex:
            futures = {ex.submit(probe_busy, p): p for p in unresponsive}
            for fut in as_completed(futures):
                busy[futures[fut]] = fut.result()

    result = []
    for i, path in enumerate(shown):
        age_seconds = time.time() - _safe_mtime(path)
        alive = liveness.get(path, False)
        status = "alive" if alive else ("busy" if busy.get(path) else "dead")
        result.append({
            "index": i,
            "path": path,
            "age_minutes": int(age_seconds // 60),
            "alive": alive,
            "status": status,
        })

    if len(files) > max_list:
        result.append({
            "index": None,
            "path": f"... {len(files) - max_list} older kernel file(s) not shown",
            "age_minutes": None,
            "alive": None,
        })

    return result
