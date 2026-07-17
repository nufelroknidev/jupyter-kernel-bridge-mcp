# Manual verification checklist

**Automated live batteries** (need Python + ipykernel, no VS Code; run these
first - they cover most of the list below automatically):

```
python tests/live_stress.py    # 18 checks: kernel death, concurrency, caps, unicode, hostile objects, notebook errors
python tests/live_mcp_e2e.py   # all 15 tools over a real stdio MCP client session (working tree; JKB_E2E_INSTALLED=1 for the installed entry point)
```

Both must end with 0 failures. `python -m pytest` covers everything that
doesn't need a kernel.

These scenarios need a real VS Code Jupyter kernel and can't be meaningfully
unit-tested. Run through this list after any change to `kernels.py`,
`executor.py`, or `server.py`.

Setup: open a `.ipynb` in VS Code, run one cell to start its kernel. Then, with
`jkb-mcp` registered (or by importing `jkb_mcp` directly in a `python -c` for
faster iteration), work through:

1. **Fresh kernel detection** - `list_kernels()` shows the kernel as `alive`
   with a low age.
2. **Execution gate** - with a fresh `%APPDATA%\jkb-mcp\config.json` (or
   after `disable_execution`), confirm `run_python` refuses with the
   "Code execution is disabled" message. Then `enable_execution("I understand the risk")`
   and confirm it now runs.
3. **State persistence** - two separate `run_python` calls; a variable set in
   the first is visible in the second (proves it's a real persistent kernel
   session, not a subprocess-per-call).
4. **Plot rendering** - `run_python` with a matplotlib `plt.show()` - confirm
   an image comes back and actually renders (open the saved file under
   `%LOCALAPPDATA%\jkb-mcp\outputs\` to sanity-check it's a real, correct plot,
   not a placeholder).
5. **Normal exception** - `run_python("raise ValueError('boom')")` - confirm
   a clean traceback in the `error` field, not a crash, and it's phrased as
   an execution error, not an infra error.
6. **Timeout + interrupt + recovery** - `run_python` with a loop that sleeps
   well past a short `timeout` - confirm `timed_out: true` is reported, and
   that a subsequent call to the same kernel succeeds once the interrupt has
   had a few seconds to land (Windows message-based interrupts are not
   instantaneous).
7. **Dead kernel detection** - close the VS Code kernel (or the whole
   window), then call `run_python` again - confirm the
   "none responded to a health check" message, not a hang or crash.
8. **Fallback to a second kernel** - with two notebooks open (two live
   kernels), kill the most recent one's kernel without closing its
   connection file, then confirm `kernel=0` (default) transparently falls
   back to the next live one and reports the fallback in the response notice.
9. **Explicit index does not silently substitute** - with two live kernels
   (indices 0 and 1), kill kernel 1's process specifically, then call with
   `kernel=1` - confirm it fails loud (`DeadKernelError`-style message)
   rather than quietly falling back to kernel 0. (Only `kernel=0`, the
   default, gets fallback behavior; any other explicit index must be honored
   exactly or fail.)
10. **Concurrent calls to the same kernel** - fire two `run_python` calls at
    the same kernel back-to-back fast enough to overlap - confirm the second
    gets the "currently busy" message rather than corrupted/interleaved
    output.
11. **Unicode round-trip** - `run_python("print('日本語 emoji 🎉')")` - confirm
    no crash and correct text back.
12. **Pathological output** - `run_python("print('x' * 10_000_000)")` -
    confirm a truncation marker appears, response size stays bounded, and the
    process doesn't balloon in memory.
13. **`run_file`** - point it at a small local `.py` script, confirm it reads
    and executes correctly, including a nonexistent path returning a clean
    "File not found" message rather than a traceback.
14. **`interrupt_kernel` used standalone** - start a long-running cell via
    `run_python` with a long timeout (so the tool call itself is still
    waiting), then from a second call send `interrupt_kernel` - confirm it
    can stop the cell independent of the original call's timeout.
15. **Retention sweep** - manually drop some old files with backdated mtimes
    into `%LOCALAPPDATA%\jkb-mcp\outputs\` and confirm they get cleaned up
    after enough calls to trigger the periodic sweep (or call
    `image_store.sweep()` directly to verify the policy without waiting).
