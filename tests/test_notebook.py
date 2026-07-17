"""Unit tests for notebook.py file handling (no live kernel needed)."""

import json

import pytest

from jkb_mcp import notebook
from jkb_mcp.errors import BridgeError, FileNotFoundBridgeError


def _write_nb(path, cells):
    nb = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": cells,
    }
    path.write_text(json.dumps(nb), encoding="utf-8")
    return nb


def test_load_missing_file(tmp_path):
    with pytest.raises(FileNotFoundBridgeError):
        notebook._load_notebook(str(tmp_path / "nope.ipynb"))


def test_load_invalid_json(tmp_path):
    p = tmp_path / "bad.ipynb"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(BridgeError):
        notebook._load_notebook(str(p))


def test_load_old_nbformat_rejected(tmp_path):
    p = tmp_path / "old.ipynb"
    p.write_text(json.dumps({"nbformat": 3, "cells": []}), encoding="utf-8")
    with pytest.raises(BridgeError):
        notebook._load_notebook(str(p))


def test_load_valid(tmp_path):
    p = tmp_path / "ok.ipynb"
    _write_nb(p, [{"cell_type": "code", "source": "1+1", "outputs": [],
                   "execution_count": None, "metadata": {}}])
    nb = notebook._load_notebook(str(p))
    assert len(nb["cells"]) == 1


def test_save_roundtrip_preserves_metadata(tmp_path):
    p = tmp_path / "rt.ipynb"
    _write_nb(p, [{"cell_type": "markdown", "source": "# hi", "metadata": {"x": 1}}])
    nb = notebook._load_notebook(str(p))
    nb["cells"][0]["source"] = "# changed"
    notebook._save_notebook(str(p), nb)
    reread = json.loads(p.read_text(encoding="utf-8"))
    assert reread["cells"][0]["source"] == "# changed"
    assert reread["cells"][0]["metadata"] == {"x": 1}
    assert reread["nbformat"] == 4


def test_cell_source_list_and_str():
    assert notebook._cell_source({"source": ["a\n", "b"]}) == "a\nb"
    assert notebook._cell_source({"source": "a\nb"}) == "a\nb"
    assert notebook._cell_source({}) == ""


def test_summarize_outputs():
    outs = [
        {"output_type": "stream", "name": "stdout", "text": "hello"},
        {"output_type": "display_data", "data": {"image/png": "..."},
         "metadata": {}},
        {"output_type": "error", "ename": "ValueError", "evalue": "bad",
         "traceback": []},
    ]
    s = notebook._summarize_outputs(outs)
    assert "stdout(5 chars)" in s
    assert "image/png" in s
    assert "ValueError" in s
    assert notebook._summarize_outputs([]) == "no output"


# --- _run_cell output-cap behavior (fake client, no live kernel) ---

LIMITS = {
    "max_stdout_bytes": 20,
    "max_stderr_bytes": 20,
    "max_result_bytes": 100,
    "max_error_bytes": 100,
    "max_image_bytes": 1000,
}


class _FakeStdin:
    def msg_ready(self):
        return False


class _FakeClient:
    def __init__(self, messages):
        self._msgs = list(messages)
        self.stdin_channel = _FakeStdin()

    def execute(self, code):
        return "mid-1"

    def get_iopub_msg(self, timeout=None):
        if self._msgs:
            return self._msgs.pop(0)
        raise TimeoutError("no more messages")


def _iopub(msg_type, content):
    return {"msg_type": msg_type, "content": content,
            "parent_header": {"msg_id": "mid-1"}}


def _idle():
    return _iopub("status", {"execution_state": "idle"})


def _stream(name, text):
    return _iopub("stream", {"name": name, "text": text})


def test_run_cell_first_chunk_over_budget_is_truncated():
    client = _FakeClient([_stream("stdout", "x" * 1000), _idle()])
    outputs, status, _ = notebook._run_cell(client, "conn.json", "code", 10,
                                            LIMITS)
    assert status == "ok"
    streams = [o for o in outputs if o["output_type"] == "stream"
               and o["name"] == "stdout"]
    assert len(streams[0]["text"]) == 20
    marker = [o for o in outputs if "truncated" in o.get("text", "")]
    assert marker and "980" in marker[0]["text"]


def test_run_cell_budget_enforced_across_alternating_blocks():
    msgs = []
    for _ in range(10):
        msgs.append(_stream("stdout", "aaaaa"))
        msgs.append(_stream("stderr", "bbbbb"))
    msgs.append(_idle())
    client = _FakeClient(msgs)
    outputs, status, _ = notebook._run_cell(client, "conn.json", "code", 10,
                                            LIMITS)
    total_out = sum(len(o["text"]) for o in outputs
                    if o["output_type"] == "stream" and o["name"] == "stdout")
    assert total_out == 20  # capped across blocks, not per block


def test_run_cell_output_count_capped(monkeypatch):
    monkeypatch.setattr(notebook, "MAX_OUTPUTS_PER_CELL", 5)
    msgs = [_iopub("display_data", {"data": {"text/plain": str(i)},
                                    "metadata": {}}) for i in range(50)]
    msgs.append(_idle())
    client = _FakeClient(msgs)
    outputs, status, _ = notebook._run_cell(client, "conn.json", "code", 10,
                                            LIMITS)
    displays = [o for o in outputs if o["output_type"] == "display_data"]
    assert len(displays) == 5
    marker = [o for o in outputs if "additional output(s) discarded"
              in o.get("text", "")]
    assert marker


def test_run_cell_uses_kernel_execution_count():
    msgs = [
        _iopub("execute_input", {"code": "1+1", "execution_count": 42}),
        _iopub("execute_result", {"data": {"text/plain": "2"},
                                  "metadata": {}, "execution_count": 42}),
        _idle(),
    ]
    client = _FakeClient(msgs)
    outputs, status, ec = notebook._run_cell(client, "conn.json", "code", 10,
                                             LIMITS)
    assert status == "ok"
    assert ec == 42
    results = [o for o in outputs if o["output_type"] == "execute_result"]
    assert results[0]["execution_count"] == 42


def test_run_cell_detects_dead_kernel(monkeypatch):
    from jkb_mcp import executor
    monkeypatch.setattr(executor, "DEATH_CHECK_SILENCE_SECONDS", 0.0)
    monkeypatch.setattr(executor.kernels, "probe_busy",
                        lambda p, timeout=None: False)
    client = _FakeClient([])  # kernel produces nothing: silent, dead
    outputs, status, _ = notebook._run_cell(client, "conn.json", "code", 10,
                                            LIMITS)
    assert status == "dead"
    assert any("stopped responding" in o.get("text", "") for o in outputs)


def test_run_cell_quiet_but_busy_kernel_not_declared_dead(monkeypatch):
    from jkb_mcp import executor
    monkeypatch.setattr(executor, "DEATH_CHECK_SILENCE_SECONDS", 0.0)
    monkeypatch.setattr(executor.kernels, "probe_busy",
                        lambda p, timeout=None: True)  # alive, just quiet
    client = _FakeClient([])
    outputs, status, _ = notebook._run_cell(client, "conn.json", "code", 1,
                                            LIMITS)
    assert status == "timeout"  # waited out honestly, never "dead"
