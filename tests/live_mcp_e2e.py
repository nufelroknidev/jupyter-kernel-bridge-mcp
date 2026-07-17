"""True end-to-end test: launch jkb-mcp over stdio and call every tool
through a real MCP client session, exactly like Claude Code does."""

import asyncio
import json
import os
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

_TMPDIR = tempfile.mkdtemp(prefix="jkb_e2e_")
NB = os.path.join(_TMPDIR, "e2e.ipynb")
SNIPPET = os.path.join(_TMPDIR, "snippet.py")

with open(NB, "w", encoding="utf-8") as _f:
    json.dump({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "source": "print('cell0')", "outputs": [],
         "execution_count": None, "metadata": {}},
        {"cell_type": "code", "source": "val = 40 + 2\nval", "outputs": [],
         "execution_count": None, "metadata": {}},
        {"cell_type": "code", "source": "print(val * 2)", "outputs": [],
         "execution_count": None, "metadata": {}},
    ]}, _f)

passed = []
failed = []


def check(name, ok, detail=""):
    (passed if ok else failed).append(name)
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {name}  {detail[:100]}")


def text_of(result):
    return "\n".join(c.text for c in result.content if c.type == "text")


async def main():
    with open(SNIPPET, "w", encoding="utf-8") as f:
        f.write("zz_from_file = 'ran via run_file'\nprint(zz_from_file)\n")

    # Default: launch the WORKING TREE over stdio (what a pre-release check
    # should exercise). Set JKB_E2E_INSTALLED=1 to test the installed
    # `jkb-mcp` entry point instead.
    if os.environ.get("JKB_E2E_INSTALLED"):
        params = StdioServerParameters(command="jkb-mcp")
    else:
        src = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "jkb_mcp.server"],
            env={**os.environ, "PYTHONPATH": src},
        )
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()

            tools = {t.name for t in (await s.list_tools()).tools}
            check("tools registered (15)", len(tools) == 15, str(sorted(tools)))

            async def call(_tool, **args):
                return text_of(await s.call_tool(_tool, args))

            t = await call("enable_execution", confirm="I understand the risk")
            check("enable_execution", "enabled" in t.lower(), t)

            t = await call("get_config")
            check("get_config", "execution_enabled: True" in t, t.splitlines()[0])

            t = await call("list_kernelspecs")
            check("list_kernelspecs", "python3" in t, t.splitlines()[1] if "\n" in t else t)

            t = await call("start_kernel", cwd=os.path.dirname(NB))
            check("start_kernel", "Kernel started" in t, t.splitlines()[0])

            t = await call("list_kernels")
            check("list_kernels", "kernel-jkb-" in t and "alive" in t)

            t = await call("run_python", code="boot_var = 123\nprint('mcp exec ok')")
            check("run_python", "mcp exec ok" in t, t.splitlines()[-1])

            t = await call("run_file", path=SNIPPET)
            check("run_file", "ran via run_file" in t)

            t = await call("list_variables")
            check("list_variables", "boot_var: int" in t and "zz_from_file: str" in t)

            t = await call("get_variable", name="boot_var")
            check("get_variable", "int" in t and "123" in t)

            t = await call("list_notebook_cells", path=NB)
            check("list_notebook_cells", "[0] code" in t)

            t = await call("execute_notebook", path=NB)
            check("execute_notebook", "Executed and saved" in t and "error" not in t.lower(),
                  t.splitlines()[-1])

            t = await call("interrupt_kernel")
            check("interrupt_kernel", "Interrupt sent" in t, t)

            t = await call("restart_kernel")
            check("restart_kernel", "restarted" in t.lower(), t)

            t = await call("list_variables")
            check("restart wiped state", "boot_var" not in t, t.splitlines()[0])

            t = await call("shutdown_kernel")
            check("shutdown_kernel", "shut down" in t, t)

            t = await call("disable_execution")
            check("disable_execution", "disabled" in t.lower(), t)

            t = await call("get_config")
            check("gate closed after disable", "execution_enabled: False" in t,
                  t.splitlines()[0])

    print(f"\n{len(passed)} passed, {len(failed)} failed"
          + (f": {failed}" if failed else " -- MCP LAYER FULLY VERIFIED"))
    sys.exit(1 if failed else 0)


asyncio.run(main())
