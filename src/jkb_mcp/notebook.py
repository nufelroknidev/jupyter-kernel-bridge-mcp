"""Execute .ipynb code cells against a live kernel and write the outputs
(including embedded plot images) back into the notebook file.

This closes the "bridge execution never populates cell outputs" gap:
run_python returns results to the caller but leaves the .ipynb untouched,
because only the notebook editor writes outputs when *it* runs a cell. Here
we do what nbconvert --execute does -- capture the raw iopub messages as
nbformat v4 output objects (stream / execute_result / display_data / error,
with full base64 image data) and save them into the file ourselves. VS Code
reloads the file from disk, so outputs and plots appear in the editor.
"""

import json
import os
import time

from . import config, executor, kernels
from .errors import BridgeError, FileNotFoundBridgeError, KernelBusyError
from .logging_setup import get_logger

log = get_logger("jkb_mcp.notebook")


def _load_notebook(path):
    if not os.path.isfile(path):
        raise FileNotFoundBridgeError(path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            nb = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        raise BridgeError(f"Could not read notebook {path}: {e}")
    if nb.get("nbformat", 0) < 4:
        raise BridgeError(
            f"Notebook {path} uses nbformat {nb.get('nbformat')}; only "
            "nbformat 4+ is supported."
        )
    if not isinstance(nb.get("cells"), list):
        raise BridgeError(f"Notebook {path} has no cells list.")
    return nb


def _save_notebook(path, nb):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(nb, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def _cell_source(cell):
    src = cell.get("source", "")
    return "".join(src) if isinstance(src, list) else src


# Hard cap on nbformat output objects saved per cell: a loop calling
# display() thousands of times must not balloon the .ipynb file.
MAX_OUTPUTS_PER_CELL = 256


def _run_cell(client, connection_file, code, timeout, limits):
    """Execute one cell's code and return (outputs, status, execution_count)
    where outputs is a list of nbformat v4 output dicts, status is
    'ok'/'error'/'timeout', and execution_count is the kernel's real counter
    (from execute_input), or None if it never arrived."""
    msg_id = client.execute(code)
    outputs = []
    deadline = time.monotonic() + timeout
    status = "timeout"
    execution_count = None
    watch = executor.DeathWatch(connection_file)

    # Per-stream byte budgets (matching run_python's caps) enforced across
    # *all* blocks of that stream, not just appends to the current block --
    # otherwise one giant first chunk, or alternating stdout/stderr chunks,
    # would bypass the cap entirely and grow the .ipynb unbounded.
    stream_budget = {
        "stdout": limits["max_stdout_bytes"],
        "stderr": limits["max_stderr_bytes"],
    }
    stream_dropped = {"stdout": 0, "stderr": 0}
    outputs_dropped = [0]

    def add_output(out):
        if len(outputs) >= MAX_OUTPUTS_PER_CELL:
            outputs_dropped[0] += 1
            return False
        outputs.append(out)
        return True

    def add_stream_text(name, text):
        budget = stream_budget.get(name)
        if budget is None:
            budget = limits["max_stdout_bytes"]
            stream_budget[name] = budget
            stream_dropped[name] = 0
        data = text.encode("utf-8", errors="replace")
        if budget <= 0:
            stream_dropped[name] += len(data)
            return
        if len(data) > budget:
            text = data[:budget].decode("utf-8", errors="replace")
            stream_dropped[name] += len(data) - budget
            stream_budget[name] = 0
        else:
            stream_budget[name] = budget - len(data)
        if outputs and outputs[-1].get("output_type") == "stream" \
                and outputs[-1].get("name") == name:
            outputs[-1]["text"] += text
        else:
            add_output({"output_type": "stream", "name": name, "text": text})

    while time.monotonic() < deadline:
        # Auto-answer any input() prompt instead of hanging headlessly.
        try:
            if client.stdin_channel.msg_ready():
                client.stdin_channel.get_msg(timeout=0)
                client.input("")
        except Exception:
            pass

        remaining = max(0.05, min(1.0, deadline - time.monotonic()))
        try:
            msg = client.get_iopub_msg(timeout=remaining)
        except Exception:
            if watch.presumed_dead():
                status = "dead"
                outputs.append({
                    "output_type": "stream", "name": "stderr",
                    "text": "[jkb-mcp] the kernel process stopped responding "
                            "mid-cell (likely crashed or was killed); its "
                            "state is lost -- start a fresh kernel and "
                            "re-run\n",
                })
                return outputs, status, execution_count
            continue

        watch.note_activity()
        if msg.get("parent_header", {}).get("msg_id") != msg_id:
            continue

        msg_type = msg["msg_type"]
        content = msg["content"]

        if msg_type == "execute_input":
            execution_count = content.get("execution_count", execution_count)

        elif msg_type == "stream":
            add_stream_text(content["name"], content["text"])

        elif msg_type in ("execute_result", "display_data", "update_display_data"):
            data = dict(content.get("data", {}))
            # Cap embedded images the same way run_python does -- a single
            # ultra-high-DPI figure could otherwise balloon the .ipynb by
            # hundreds of MB.
            for mime in ("image/png", "image/jpeg", "image/svg+xml"):
                payload = data.get(mime)
                if payload is None:
                    continue
                approx = len(payload) if mime == "image/svg+xml" \
                    else len(payload) * 3 // 4
                if approx > limits["max_image_bytes"]:
                    del data[mime]
                    add_stream_text(
                        "stderr",
                        f"[jkb-mcp] {mime} output (~{approx:,} bytes) "
                        f"exceeded max_image_bytes="
                        f"{limits['max_image_bytes']:,} and was not "
                        "embedded -- reduce figure size/DPI\n",
                    )
            out = {
                "output_type": "execute_result" if msg_type == "execute_result"
                               else "display_data",
                "data": data,
                "metadata": content.get("metadata", {}),
            }
            if msg_type == "execute_result":
                ec = content.get("execution_count", execution_count)
                execution_count = ec if ec is not None else execution_count
                out["execution_count"] = ec
            add_output(out)

        elif msg_type == "error":
            add_output({
                "output_type": "error",
                "ename": content.get("ename", ""),
                "evalue": content.get("evalue", ""),
                "traceback": content.get("traceback", []),
            })
            status = "error"

        elif msg_type == "clear_output":
            del outputs[:]

        elif msg_type == "status" and content.get("execution_state") == "idle":
            if status != "error":
                status = "ok"
            break

    # Truncation markers are appended directly (outside the caps) so the
    # saved notebook always says *that* and *how much* was dropped.
    for name, dropped in stream_dropped.items():
        if dropped:
            outputs.append({
                "output_type": "stream", "name": "stderr",
                "text": f"[jkb-mcp] {name} truncated: {dropped:,} additional "
                        "byte(s) discarded (see max_stdout/stderr_bytes in "
                        "config)\n",
            })
    if outputs_dropped[0]:
        outputs.append({
            "output_type": "stream", "name": "stderr",
            "text": f"[jkb-mcp] {outputs_dropped[0]:,} additional output(s) "
                    f"discarded (max {MAX_OUTPUTS_PER_CELL} outputs per "
                    "cell)\n",
        })

    if status == "timeout":
        note = ""
        try:
            executor.interrupt_by_path(connection_file)
            caveat = executor.interrupt_reliability_note(connection_file)
            if caveat:
                note = f" Caveat: {caveat}"
        except Exception as e:
            log.warning(f"interrupt after cell timeout failed: {e}")
            note = f" The interrupt attempt itself failed: {e}"
        outputs.append({
            "output_type": "stream",
            "name": "stderr",
            "text": f"[jkb-mcp] cell timed out after {timeout}s and an "
                    f"interrupt was sent to the kernel.{note}\n",
        })

    return outputs, status, execution_count


def _summarize_outputs(outputs):
    parts = []
    for out in outputs:
        t = out["output_type"]
        if t == "stream":
            parts.append(f"{out['name']}({len(out['text'])} chars)")
        elif t == "error":
            parts.append(f"error({out['ename']}: {out['evalue']})")
        else:
            mimes = ", ".join(out.get("data", {}).keys())
            parts.append(f"{t}[{mimes}]")
    return "; ".join(parts) if parts else "no output"


def list_cells(path):
    """Return a per-cell summary of a notebook: index, type, first line of
    source, and whether it currently has saved outputs. Gives callers the
    0-based indices that execute_notebook(cells=[...]) expects."""
    nb = _load_notebook(os.path.abspath(path))
    rows = []
    for i, cell in enumerate(nb["cells"]):
        src = _cell_source(cell)
        first_line = src.strip().splitlines()[0] if src.strip() else "(empty)"
        row = {
            "index": i,
            "type": cell.get("cell_type", "?"),
            "first_line": first_line[:120],
            "lines": len(src.splitlines()),
        }
        if cell.get("cell_type") == "code":
            row["execution_count"] = cell.get("execution_count")
            row["has_outputs"] = bool(cell.get("outputs"))
        rows.append(row)
    return rows


def execute_notebook(path, kernel=0, timeout_per_cell=120, stop_on_error=True,
                     cells=None, explicit_index=False):
    """Execute the notebook's code cells in order on a live kernel and write
    outputs + execution counts back into the .ipynb file.

    cells: optional list of 0-based notebook cell indices to run (others left
    untouched). Returns a per-cell summary dict.
    """
    path = os.path.abspath(path)
    nb = _load_notebook(path)
    limits = config.get_limits()

    conn_file, actual_index, notice = kernels.select_kernel(
        index=kernel, explicit_index=explicit_index
    )

    lock = executor._get_kernel_lock(conn_file)
    if not lock.acquire(timeout=executor.LOCK_ACQUIRE_TIMEOUT):
        raise KernelBusyError(actual_index)

    summary = []
    stopped_early = False
    try:
        try:
            client = executor.get_client(conn_file)
        except Exception:
            executor.invalidate_client(conn_file)
            raise
        try:
            for i, cell in enumerate(nb["cells"]):
                if cell.get("cell_type") != "code":
                    continue
                if cells is not None and i not in cells:
                    continue
                if stopped_early:
                    summary.append({"cell": i, "status": "skipped",
                                    "detail": "skipped after earlier failure"})
                    continue

                code = _cell_source(cell)
                if not code.strip():
                    cell["outputs"] = []
                    cell["execution_count"] = None
                    summary.append({"cell": i, "status": "ok", "detail": "empty cell"})
                    continue

                outputs, status, execution_count = _run_cell(
                    client, conn_file, code, timeout_per_cell, limits,
                )
                cell["outputs"] = outputs
                # The kernel's real counter (from execute_input), so saved
                # In[n] numbers match live kernel history even on partial
                # runs against a warm kernel. None if it never arrived.
                cell["execution_count"] = execution_count
                summary.append({"cell": i, "status": status,
                                "detail": _summarize_outputs(outputs)})

                # A dead kernel can't run anything else -- always stop, and
                # still save the partial results below.
                if status == "dead" or (
                    status in ("error", "timeout") and stop_on_error
                ):
                    stopped_early = True
        except Exception:
            executor.invalidate_client(conn_file)
            raise
    finally:
        lock.release()

    _save_notebook(path, nb)

    return {
        "path": path,
        "kernel_index": actual_index,
        "notice": notice,
        "cells": summary,
        "saved": True,
    }
