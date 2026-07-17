import threading
import time

import pytest

from jkb_mcp import executor
from jkb_mcp.errors import KernelBusyError


def test_second_call_to_busy_kernel_gets_busy_error(monkeypatch):
    fake_path = "fake-kernel.json"
    monkeypatch.setattr(
        executor.kernels, "select_kernel",
        lambda index=0, explicit_index=False: (fake_path, index, None),
    )

    started = threading.Event()
    release = threading.Event()

    def slow_run(code, connection_file, kernel_index, timeout):
        started.set()
        release.wait(timeout=5)
        return {
            "stdout": "", "stderr": "", "result": None, "error": None,
            "images": [], "timed_out": False, "kernel_index": kernel_index,
        }

    monkeypatch.setattr(executor, "_run_locked", slow_run)

    result_holder = {}

    def call_first():
        result_holder["first"] = executor.run_code("code", kernel=0)

    t = threading.Thread(target=call_first)
    t.start()
    started.wait(timeout=5)

    with pytest.raises(KernelBusyError):
        executor.run_code("code2", kernel=0)

    release.set()
    t.join(timeout=5)
    assert result_holder["first"]["kernel_index"] == 0


def test_different_kernels_do_not_contend(monkeypatch):
    paths = {0: "kernel-0.json", 1: "kernel-1.json"}
    monkeypatch.setattr(
        executor.kernels, "select_kernel",
        lambda index=0, explicit_index=False: (paths[index], index, None),
    )

    release = threading.Event()

    def slow_run(code, connection_file, kernel_index, timeout):
        release.wait(timeout=5)
        return {
            "stdout": "", "stderr": "", "result": None, "error": None,
            "images": [], "timed_out": False, "kernel_index": kernel_index,
        }

    monkeypatch.setattr(executor, "_run_locked", slow_run)

    results = {}

    def call(idx):
        results[idx] = executor.run_code("code", kernel=idx, explicit_index=True)

    t0 = threading.Thread(target=call, args=(0,))
    t0.start()
    time.sleep(0.1)

    # Kernel 1 is a different lock -- must not raise KernelBusyError even
    # while kernel 0's call is still "in flight".
    call(1)
    assert results[1]["kernel_index"] == 1

    release.set()
    t0.join(timeout=5)
    assert results[0]["kernel_index"] == 0
