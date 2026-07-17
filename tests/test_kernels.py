import json
import os
import time

import pytest

from jkb_mcp import kernels
from jkb_mcp.errors import (
    DeadKernelError,
    NoKernelFilesFoundError,
    NoLiveKernelError,
)

VALID_CONN = {
    "shell_port": 1, "iopub_port": 2, "stdin_port": 3,
    "control_port": 4, "hb_port": 5, "key": "abc",
}


def _write_conn_file(path, data, mtime_offset=0):
    with open(path, "w") as f:
        json.dump(data, f)
    if mtime_offset:
        t = time.time() + mtime_offset
        os.utime(path, (t, t))


def _runtime_dir(isolated_env):
    d = isolated_env["appdata"] / "jupyter" / "runtime"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def test_no_kernel_files_raises(isolated_env):
    with pytest.raises(NoKernelFilesFoundError):
        kernels.find_kernel_connection_files()


def test_finds_and_sorts_by_mtime_newest_first(isolated_env, monkeypatch):
    d = _runtime_dir(isolated_env)
    old = os.path.join(d, "kernel-old.json")
    new = os.path.join(d, "kernel-new.json")
    _write_conn_file(old, VALID_CONN, mtime_offset=-100)
    _write_conn_file(new, VALID_CONN, mtime_offset=0)

    monkeypatch.setattr(kernels, "search_dirs", lambda: [d])
    files = kernels.find_kernel_connection_files()
    assert files == [new, old]


def test_corrupt_file_is_skipped_not_fatal(isolated_env, monkeypatch):
    d = _runtime_dir(isolated_env)
    good = os.path.join(d, "kernel-good.json")
    bad = os.path.join(d, "kernel-bad.json")
    _write_conn_file(good, VALID_CONN)
    with open(bad, "w") as f:
        f.write("{ not json")

    monkeypatch.setattr(kernels, "search_dirs", lambda: [d])
    files = kernels.find_kernel_connection_files()
    assert files == [good]


def test_missing_keys_treated_as_corrupt(isolated_env, monkeypatch):
    d = _runtime_dir(isolated_env)
    incomplete = os.path.join(d, "kernel-incomplete.json")
    _write_conn_file(incomplete, {"shell_port": 1})

    monkeypatch.setattr(kernels, "search_dirs", lambda: [d])
    with pytest.raises(NoKernelFilesFoundError):
        kernels.find_kernel_connection_files()


def test_select_kernel_falls_back_to_next_live_candidate(isolated_env, monkeypatch):
    d = _runtime_dir(isolated_env)
    paths = []
    for i in range(3):
        p = os.path.join(d, f"kernel-{i}.json")
        _write_conn_file(p, VALID_CONN, mtime_offset=-i)
        paths.append(p)
    monkeypatch.setattr(kernels, "search_dirs", lambda: [d])

    # newest (index 0) is dead, next (index 1) is alive
    files = kernels.find_kernel_connection_files()
    live_path = files[1]

    def fake_probe(path, timeout=1.5):
        return path == live_path

    monkeypatch.setattr(kernels, "probe_kernel", fake_probe)

    path, actual_index, notice = kernels.select_kernel(index=0)
    assert path == live_path
    assert actual_index == 1
    assert "index 0 was unresponsive" in notice


def test_select_kernel_explicit_index_fails_loud_no_fallback(isolated_env, monkeypatch):
    d = _runtime_dir(isolated_env)
    paths = []
    for i in range(2):
        p = os.path.join(d, f"kernel-{i}.json")
        _write_conn_file(p, VALID_CONN, mtime_offset=-i)
        paths.append(p)
    monkeypatch.setattr(kernels, "search_dirs", lambda: [d])

    files = kernels.find_kernel_connection_files()
    # index 0 (newest) is dead, index 1 is alive -- but explicit_index=True
    # for index 0 must NOT silently substitute index 1.
    monkeypatch.setattr(kernels, "probe_kernel", lambda path, timeout=1.5: path != files[0])

    with pytest.raises(DeadKernelError):
        kernels.select_kernel(index=0, explicit_index=True)


def test_select_kernel_all_dead_raises_no_live_kernel(isolated_env, monkeypatch):
    d = _runtime_dir(isolated_env)
    p = os.path.join(d, "kernel-0.json")
    _write_conn_file(p, VALID_CONN)
    monkeypatch.setattr(kernels, "search_dirs", lambda: [d])
    monkeypatch.setattr(kernels, "probe_kernel", lambda path, timeout=1.5: False)

    with pytest.raises(NoLiveKernelError):
        kernels.select_kernel(index=0)


def test_fallback_capped_at_max_attempts(isolated_env, monkeypatch):
    d = _runtime_dir(isolated_env)
    for i in range(kernels.MAX_FALLBACK_ATTEMPTS + 5):
        p = os.path.join(d, f"kernel-{i}.json")
        _write_conn_file(p, VALID_CONN, mtime_offset=-i)
    monkeypatch.setattr(kernels, "search_dirs", lambda: [d])

    calls = {"n": 0}

    def counting_probe(path, timeout=1.5):
        calls["n"] += 1
        return False

    monkeypatch.setattr(kernels, "probe_kernel", counting_probe)

    with pytest.raises(NoLiveKernelError):
        kernels.select_kernel(index=0)

    # MAX_FALLBACK_ATTEMPTS bounded probes + the single last-chance grace
    # re-probe of the top candidate before giving up.
    assert calls["n"] == kernels.MAX_FALLBACK_ATTEMPTS + 1


def test_describe_kernels_bounded_and_parallel(isolated_env, monkeypatch):
    d = _runtime_dir(isolated_env)
    total = kernels.MAX_CANDIDATES_TO_LIST + 10
    for i in range(total):
        p = os.path.join(d, f"kernel-{i}.json")
        _write_conn_file(p, VALID_CONN, mtime_offset=-i)
    monkeypatch.setattr(kernels, "search_dirs", lambda: [d])
    monkeypatch.setattr(kernels, "probe_kernel", lambda path, timeout=1.5: True)

    rows = kernels.describe_kernels()
    shown = [r for r in rows if r["index"] is not None]
    assert len(shown) == kernels.MAX_CANDIDATES_TO_LIST
    assert rows[-1]["index"] is None
    assert "10 older kernel file(s) not shown" in rows[-1]["path"]


def test_negative_index_rejected(isolated_env, monkeypatch):
    d = _runtime_dir(isolated_env)
    for i in range(2):
        _write_conn_file(os.path.join(d, f"kernel-{i}.json"), VALID_CONN,
                         mtime_offset=-i)
    monkeypatch.setattr(kernels, "search_dirs", lambda: [d])
    monkeypatch.setattr(kernels, "probe_kernel", lambda path, timeout=1.5: True)

    # -1 must NOT silently resolve to the oldest kernel via Python's
    # from-the-end indexing.
    with pytest.raises(NoLiveKernelError):
        kernels.select_kernel(index=-1, explicit_index=True)
    with pytest.raises(NoLiveKernelError):
        kernels.select_kernel(index=-1)


def test_check_index_rejects_bool_and_out_of_range():
    with pytest.raises(NoLiveKernelError):
        kernels.check_index(True, 5)
    with pytest.raises(NoLiveKernelError):
        kernels.check_index(5, 5)
    with pytest.raises(NoLiveKernelError):
        kernels.check_index(-1, 5)
    kernels.check_index(0, 1)  # valid: no raise


def test_select_kernel_by_name(isolated_env, monkeypatch):
    d = _runtime_dir(isolated_env)
    a = os.path.join(d, "kernel-aaa.json")
    b = os.path.join(d, "kernel-bbb.json")
    _write_conn_file(a, VALID_CONN, mtime_offset=-10)
    _write_conn_file(b, VALID_CONN)
    monkeypatch.setattr(kernels, "search_dirs", lambda: [d])
    monkeypatch.setattr(kernels, "probe_kernel", lambda path, timeout=1.5: True)

    path, idx, notice = kernels.select_kernel(index="kernel-aaa.json")
    assert path == a
    assert notice is None

    # Unique substring works too.
    path, idx, notice = kernels.select_kernel(index="bbb")
    assert path == b

    # Ambiguous or unknown names fail loud.
    with pytest.raises(NoLiveKernelError):
        kernels.select_kernel(index="kernel")
    with pytest.raises(NoLiveKernelError):
        kernels.select_kernel(index="zzz")


def test_select_kernel_by_name_dead_fails_loud(isolated_env, monkeypatch):
    d = _runtime_dir(isolated_env)
    a = os.path.join(d, "kernel-aaa.json")
    _write_conn_file(a, VALID_CONN)
    monkeypatch.setattr(kernels, "search_dirs", lambda: [d])
    monkeypatch.setattr(kernels, "probe_kernel", lambda path, timeout=1.5: False)

    with pytest.raises(DeadKernelError):
        kernels.select_kernel(index="aaa")


def test_explicit_probe_failure_distinguishes_busy_from_dead(isolated_env, monkeypatch):
    d = _runtime_dir(isolated_env)
    p = os.path.join(d, "kernel-x.json")
    _write_conn_file(p, VALID_CONN)
    monkeypatch.setattr(kernels, "search_dirs", lambda: [d])
    monkeypatch.setattr(kernels, "probe_kernel", lambda path, timeout=1.5: False)
    monkeypatch.setattr(kernels, "PROBE_GRACE_SECONDS", 0)

    # Alive-but-executing kernel: answers on control channel -> busy, not dead.
    monkeypatch.setattr(kernels, "probe_busy", lambda path, timeout=1.5: True)
    from jkb_mcp.errors import KernelBusyError
    with pytest.raises(KernelBusyError):
        kernels.select_kernel(index=0, explicit_index=True)

    # Truly gone: no control reply either -> dead.
    monkeypatch.setattr(kernels, "probe_busy", lambda path, timeout=1.5: False)
    with pytest.raises(DeadKernelError):
        kernels.select_kernel(index=0, explicit_index=True)


def test_describe_kernels_reports_busy_status(isolated_env, monkeypatch):
    d = _runtime_dir(isolated_env)
    a = os.path.join(d, "kernel-a.json")
    b = os.path.join(d, "kernel-b.json")
    c = os.path.join(d, "kernel-c.json")
    _write_conn_file(a, VALID_CONN)
    _write_conn_file(b, VALID_CONN, mtime_offset=-1)
    _write_conn_file(c, VALID_CONN, mtime_offset=-2)
    monkeypatch.setattr(kernels, "search_dirs", lambda: [d])
    monkeypatch.setattr(kernels, "probe_kernel",
                        lambda path, timeout=1.5: path == a)
    monkeypatch.setattr(kernels, "probe_busy",
                        lambda path, timeout=None: path == b)

    rows = {os.path.basename(r["path"]): r for r in kernels.describe_kernels()}
    assert rows["kernel-a.json"]["status"] == "alive"
    assert rows["kernel-b.json"]["status"] == "busy"
    assert rows["kernel-c.json"]["status"] == "dead"
