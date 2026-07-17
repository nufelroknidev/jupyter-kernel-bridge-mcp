# Changelog

## 1.0.0 - Initial public release

MCP server (`jkb-mcp`, stdio transport) connecting Claude Code to local
Jupyter kernels on Windows.

Execution and inspection:
- `run_python` / `run_file`: execute code in a live kernel and get stdout,
  results, errors, and inline plot images back.
- `execute_notebook`: runs a `.ipynb`'s code cells on a live kernel and
  saves outputs (including embedded plot images) and real execution counts
  back into the file (atomic write). Per-cell timeout, stop-on-error, and
  cell-subset support.
- `list_variables` / `get_variable`: Variables-panel-style view of the
  kernel namespace, with deep sizes for pandas/numpy objects and DataFrame
  columns + `head()` previews. Probes run kernel-side and clean up after
  themselves.
- `list_notebook_cells`: cell indices/types/first lines and saved-output
  status, feeding `execute_notebook(cells=[...])`.

Kernel management:
- Discovery of kernel connection files with bounded, parallelized liveness
  probing (handles machines with hundreds of stale connection files).
  `list_kernels` reports three-state status: `alive`, `busy` (executing),
  or `dead` (stale file).
- Attach to external kernels (e.g. one backing a VS Code notebook) or run
  fully standalone: `start_kernel` / `restart_kernel` / `shutdown_kernel`
  manage server-owned kernels, which are cleaned up on server exit.
  External kernels are never force-killed.
- Kernel addressing: index `0` auto-selects the most recent live kernel
  with fallback; explicit indices fail loud rather than silently
  substituting; kernels can also be addressed by connection-file name (or
  unique substring), stable across index shifts. Negative indices are
  rejected.
- One execution per kernel, enforced across processes via per-kernel lock
  files: a busy kernel returns an immediate `KernelBusyError` instead of
  queuing or racing.

Robustness:
- Real timeout enforcement with kernel interrupt on deadline, honest
  messaging about interrupt limits on Windows (blocking C calls ignore
  interrupts until they return), and `interrupt_kernel(force=True)`
  escalation that hard-restarts a server-owned kernel with an explicit
  state-loss warning.
- Mid-execution kernel death is detected in seconds instead of burning the
  full timeout; `execute_notebook` still saves partial results.
- Output caps on stdout/stderr/result/traceback and per-image size limits,
  with explicit truncation markers; captured images are stored on disk with
  an age plus total-size retention sweep.
- Persistent per-kernel ZMQ clients (~520 ms -> ~37 ms per `run_python`
  round-trip on a warm kernel).

Security:
- Execution is disabled by default. The `enable_execution` tool opt-in is
  session-scoped: it dies with the server process and is never written to
  disk, so the model (or prompt-injected data steering it) cannot enable
  execution persistently. Persistent enablement requires a human edit of
  `config.json`. `disable_execution` clears both.
- Kernel output can contain secrets: full content is logged at DEBUG at
  most; INFO gets short previews and outcomes only. The server never writes
  to stdout (reserved for the MCP JSON-RPC transport).
- Ships MCP server instructions (workflow recipe, kernel-addressing
  semantics, prompt-injection ground rules) so clients get usage guidance
  automatically.

Testing:
- 85 unit tests (adversarial edge cases included: malformed notebooks,
  unicode roundtrips, injection attempts in variable names, vanishing
  files), a doc-sync test that fails CI if the README tool table drifts
  from the actual tool signatures, plus two repo-included live batteries:
  `tests/live_stress.py` and `tests/live_mcp_e2e.py` (all tools over a
  real stdio MCP session).
