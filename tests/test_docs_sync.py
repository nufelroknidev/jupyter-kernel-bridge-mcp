"""Enforces the convention that README.md's tool table stays in sync with
the actual MCP tool surface: every registered tool must appear in the table,
with every one of its parameters named in that row, and the table must not
list tools that no longer exist."""

import asyncio
import os
import re

from jkb_mcp import server

README = os.path.join(os.path.dirname(__file__), "..", "README.md")


def _tools():
    return asyncio.run(server.mcp.list_tools())


def _readme_tool_rows():
    """{tool_name: row_text} for rows of the 'Tool reference' table."""
    with open(README, encoding="utf-8") as f:
        text = f.read()
    rows = {}
    for line in text.splitlines():
        m = re.match(r"\|\s*`(\w+)\(", line)
        if m:
            rows[m.group(1)] = line
    return rows


def test_every_tool_documented_in_readme():
    rows = _readme_tool_rows()
    for tool in _tools():
        assert tool.name in rows, (
            f"Tool {tool.name!r} is not documented in README.md's tool table"
        )
        params = tool.inputSchema.get("properties", {})
        for param in params:
            assert param in rows[tool.name], (
                f"Parameter {param!r} of tool {tool.name!r} is missing from "
                "its README.md tool-table row"
            )


def test_readme_documents_no_phantom_tools():
    tool_names = {t.name for t in _tools()}
    for name in _readme_tool_rows():
        assert name in tool_names, (
            f"README.md documents {name!r}, which is not a registered tool"
        )
