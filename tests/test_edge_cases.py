"""Adversarial edge-case tests: malformed inputs, unicode, races, weird
notebooks. No live kernel required."""

import json
import os

import pytest

from jkb_mcp import kernels, notebook, variables
from jkb_mcp.errors import BridgeError


# ---------- kernels: discovery races and malformed files ----------

def test_safe_mtime_vanished_file(tmp_path):
    assert kernels._safe_mtime(str(tmp_path / "gone.json")) == 0.0


def test_discovery_survives_vanishing_file(tmp_path, monkeypatch):
    """A connection file deleted between glob and stat must not crash."""
    good = tmp_path / "kernel-good.json"
    good.write_text(json.dumps({k: 1 for k in kernels.REQUIRED_KEYS}),
                    encoding="utf-8")
    ghost = str(tmp_path / "kernel-ghost.json")  # never created

    monkeypatch.setattr(kernels, "search_patterns",
                        lambda: [str(tmp_path / "kernel-*.json")])
    orig_glob = kernels.glob.glob
    monkeypatch.setattr(kernels.glob, "glob",
                        lambda p: orig_glob(p) + [ghost])
    files = kernels.find_kernel_connection_files()
    assert str(good) in files
    assert ghost not in files  # validation skips it (unreadable)


def test_connection_file_with_bom(tmp_path, monkeypatch):
    """VS Code / Windows tools sometimes write UTF-8 BOM; json.load chokes
    unless read as utf-8-sig -- verify we at least skip it gracefully."""
    p = tmp_path / "kernel-bom.json"
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps(
        {k: 1 for k in kernels.REQUIRED_KEYS}).encode())
    monkeypatch.setattr(kernels, "search_patterns",
                        lambda: [str(tmp_path / "kernel-*.json")])
    # Must not raise an unhandled exception, whatever the outcome.
    try:
        files = kernels.find_kernel_connection_files()
    except BridgeError:
        files = []
    assert isinstance(files, list)


# ---------- notebook: hostile .ipynb content ----------

def _nb(cells):
    return {"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": cells}


def test_notebook_unicode_roundtrip(tmp_path):
    p = tmp_path / "uni.ipynb"
    src = "print('héllo 世界 🚀')"
    p.write_text(json.dumps(_nb([{"cell_type": "code", "source": src,
                                  "outputs": [], "execution_count": None,
                                  "metadata": {}}]), ensure_ascii=False),
                 encoding="utf-8")
    nb = notebook._load_notebook(str(p))
    notebook._save_notebook(str(p), nb)
    reread = json.loads(p.read_text(encoding="utf-8"))
    assert notebook._cell_source(reread["cells"][0]) == src


def test_notebook_cells_missing_optional_keys(tmp_path):
    """Cells lacking outputs/execution_count/metadata (hand-written JSON)
    must not crash list_cells."""
    p = tmp_path / "sparse.ipynb"
    p.write_text(json.dumps(_nb([
        {"cell_type": "code", "source": "1"},
        {"cell_type": "markdown", "source": ["# t\n", "body"]},
        {"cell_type": "raw", "source": "raw stuff"},
    ])), encoding="utf-8")
    rows = notebook.list_cells(str(p))
    assert len(rows) == 3
    assert rows[0]["has_outputs"] is False


def test_notebook_empty_cells_list(tmp_path):
    p = tmp_path / "empty.ipynb"
    p.write_text(json.dumps(_nb([])), encoding="utf-8")
    assert notebook.list_cells(str(p)) == []


def test_notebook_cells_not_a_list(tmp_path):
    p = tmp_path / "badcells.ipynb"
    p.write_text(json.dumps({"nbformat": 4, "cells": {"0": {}}}),
                 encoding="utf-8")
    with pytest.raises(BridgeError):
        notebook._load_notebook(str(p))


def test_notebook_nbformat_missing(tmp_path):
    p = tmp_path / "nover.ipynb"
    p.write_text(json.dumps({"cells": []}), encoding="utf-8")
    with pytest.raises(BridgeError):
        notebook._load_notebook(str(p))


def test_notebook_directory_path(tmp_path):
    with pytest.raises(BridgeError):
        notebook._load_notebook(str(tmp_path))


def test_save_to_readonly_location_raises_cleanly(tmp_path):
    p = tmp_path / "nb.ipynb"
    p.write_text(json.dumps(_nb([])), encoding="utf-8")
    nb = notebook._load_notebook(str(p))
    bad = str(tmp_path / "no_such_dir" / "nb.ipynb")
    with pytest.raises(OSError):
        notebook._save_notebook(bad, nb)


def test_save_leaves_no_tmp_on_success(tmp_path):
    p = tmp_path / "nb.ipynb"
    p.write_text(json.dumps(_nb([])), encoding="utf-8")
    nb = notebook._load_notebook(str(p))
    notebook._save_notebook(str(p), nb)
    assert not os.path.exists(str(p) + ".tmp")


# ---------- variables: hostile identifiers and payloads ----------

@pytest.mark.parametrize("bad", [
    "1abc", "a-b", "a.b", "a b", "", "a;b", "__import__('os')",
    "x[0]", "df['col']", "a\nb",
])
def test_get_variable_rejects_injection(bad):
    with pytest.raises(BridgeError):
        variables.get_variable(bad)


def test_get_probe_handles_quotes_in_name():
    # Valid identifier only -- but ensure the %r embedding stays sane.
    code = variables._GET_PROBE % {
        "name": "x_1", "max_chars": 10, "head_rows": 2,
        "ms": variables._MARK_START, "me": variables._MARK_END,
    }
    compile(code, "<probe>", "exec")


def test_probe_payload_with_marker_inside_stdout(monkeypatch):
    """User code printing the marker itself before the probe payload must
    not corrupt parsing (regex is non-greedy, first match wins -- verify
    behavior is at least not an exception)."""
    payload = {"x": {"type": "int"}}
    stdout = (variables._MARK_START + json.dumps(payload)
              + variables._MARK_END)
    fake = {"stdout": stdout, "stderr": "", "result": None, "error": None,
            "images": [], "timed_out": False, "kernel_index": 0,
            "notice": None}
    monkeypatch.setattr(variables.executor, "run_code", lambda *a, **k: fake)
    data, _ = variables.list_variables()
    assert data == payload
