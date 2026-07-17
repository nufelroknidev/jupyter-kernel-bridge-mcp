"""Unit tests for kernelspec listing and notebook cell listing."""

import json

from jkb_mcp import lifecycle, notebook


def test_list_kernelspecs_has_python3():
    specs = lifecycle.list_kernelspecs()
    assert "python3" in specs
    assert specs["python3"]["language"] == "python"


def test_list_cells(tmp_path):
    p = tmp_path / "nb.ipynb"
    nb = {
        "nbformat": 4, "nbformat_minor": 5, "metadata": {},
        "cells": [
            {"cell_type": "markdown", "source": "# Title", "metadata": {}},
            {"cell_type": "code", "source": ["import os\n", "print(1)"],
             "outputs": [{"output_type": "stream", "name": "stdout",
                          "text": "1\n"}],
             "execution_count": 3, "metadata": {}},
            {"cell_type": "code", "source": "", "outputs": [],
             "execution_count": None, "metadata": {}},
        ],
    }
    p.write_text(json.dumps(nb), encoding="utf-8")
    rows = notebook.list_cells(str(p))
    assert [r["type"] for r in rows] == ["markdown", "code", "code"]
    assert rows[1]["first_line"] == "import os"
    assert rows[1]["has_outputs"] is True
    assert rows[1]["execution_count"] == 3
    assert rows[2]["first_line"] == "(empty)"
    assert rows[2]["has_outputs"] is False
