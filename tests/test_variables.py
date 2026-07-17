"""Unit tests for variables.py probe parsing (no live kernel needed)."""

import json

import pytest

from jkb_mcp import variables
from jkb_mcp.errors import BridgeError


def _fake_result(stdout="", error=None):
    return {"stdout": stdout, "stderr": "", "result": None, "error": error,
            "images": [], "timed_out": False, "kernel_index": 0,
            "notice": None}


def test_probe_code_is_valid_python():
    compile(variables._LIST_PROBE, "<probe>", "exec")
    code = variables._GET_PROBE % {
        "name": "x", "max_chars": 100, "head_rows": 5,
        "ms": variables._MARK_START, "me": variables._MARK_END,
    }
    compile(code, "<probe>", "exec")


def test_list_variables_parses_payload(monkeypatch):
    payload = {"df": {"type": "DataFrame", "shape": "(3, 2)"}}
    stdout = "noise\n" + variables._MARK_START + json.dumps(payload) \
        + variables._MARK_END + "\n"
    monkeypatch.setattr(variables.executor, "run_code",
                        lambda *a, **k: _fake_result(stdout=stdout))
    data, idx = variables.list_variables()
    assert data == payload
    assert idx == 0


def test_probe_error_raises(monkeypatch):
    monkeypatch.setattr(variables.executor, "run_code",
                        lambda *a, **k: _fake_result(error="Boom"))
    with pytest.raises(BridgeError):
        variables.list_variables()


def test_missing_marker_raises(monkeypatch):
    monkeypatch.setattr(variables.executor, "run_code",
                        lambda *a, **k: _fake_result(stdout="truncated..."))
    with pytest.raises(BridgeError):
        variables.list_variables()


def test_get_variable_rejects_bad_identifier():
    with pytest.raises(BridgeError):
        variables.get_variable("os; import os")


def test_get_variable_parses(monkeypatch):
    payload = {"name": "x", "type": "int", "repr": "42", "repr_truncated": False}
    stdout = variables._MARK_START + json.dumps(payload) + variables._MARK_END
    monkeypatch.setattr(variables.executor, "run_code",
                        lambda *a, **k: _fake_result(stdout=stdout))
    data, _ = variables.get_variable("x")
    assert data["repr"] == "42"
