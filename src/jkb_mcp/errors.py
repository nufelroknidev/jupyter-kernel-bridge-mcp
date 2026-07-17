"""Typed exceptions for the bridge, each carrying an exact user-facing message.

These are caught at the MCP tool boundary (server.py) and turned into normal
tool-result text -- the MCP transport itself should never see a raw exception
for any of these expected conditions.
"""


class BridgeError(Exception):
    """Base class for all expected, user-facing bridge errors."""


class NoKernelFilesFoundError(BridgeError):
    def __init__(self, searched_paths):
        paths = ", ".join(searched_paths)
        super().__init__(
            "No Jupyter kernel connection files found "
            f"(searched: {paths}). Open a notebook in VS Code and run at "
            "least one cell to start a kernel, then try again."
        )


class NoLiveKernelError(BridgeError):
    def __init__(self, attempts):
        # attempts: list of (path, reason) tuples
        detail = "; ".join(f"{p} ({reason})" for p, reason in attempts)
        super().__init__(
            f"Found {len(attempts)} kernel connection file(s) but none responded "
            "to a health check. The kernel process(es) may have been closed. "
            f"Restart the notebook kernel in VS Code and try again. (Checked: {detail})"
        )


class DeadKernelError(BridgeError):
    def __init__(self, index, path):
        super().__init__(
            f"Kernel index {index} ({path}) did not respond to a health check "
            "and is likely no longer running. Restart that notebook's kernel, "
            "or omit the kernel index to auto-select a live one."
        )


class KernelBusyError(BridgeError):
    def __init__(self, index):
        super().__init__(
            f"Kernel {index} is currently busy running another request "
            "through this bridge (possibly from another MCP session). Wait "
            "for it to complete, or target a different kernel index."
        )


class CorruptConnectionFileError(BridgeError):
    def __init__(self, path, reason):
        super().__init__(
            f"Kernel connection file {path} is malformed or incomplete "
            f"({reason}) and could not be used. It may have been partially "
            "written; skipping."
        )


class ExecutionDisabledError(BridgeError):
    def __init__(self):
        super().__init__(
            "Code execution is disabled. This server ships with execution "
            "off by default because it runs arbitrary code with your "
            "kernel's full privileges. The user can enable it for this "
            "session via the enable_execution tool (ask them first -- do "
            "not enable it on your own initiative), or permanently by "
            r"editing %APPDATA%\jkb-mcp\config.json and setting "
            '"execution_enabled": true.'
        )


class InvalidConfirmationError(BridgeError):
    def __init__(self):
        super().__init__(
            'Execution was not enabled: confirm must be exactly '
            '"I understand the risk".'
        )


class NotManagedKernelError(BridgeError):
    def __init__(self, index, path):
        super().__init__(
            f"Kernel index {index} ({path}) was not started by this server, "
            "so it cannot be shut down from here -- its owning application "
            "(likely VS Code) holds the process. Close it from that app, or "
            "use start_kernel to create a kernel this server fully controls."
        )


class KernelDiedMidExecutionError(BridgeError):
    def __init__(self, index, path):
        super().__init__(
            f"Kernel {index} ({path}) stopped responding while executing -- "
            "the kernel process most likely crashed or was killed "
            "mid-execution (out-of-memory, segfault, or closed externally). "
            "Its in-memory state is lost. Use start_kernel (or restart the "
            "notebook's kernel in its owning app) and re-run."
        )


class FileNotFoundBridgeError(BridgeError):
    def __init__(self, path):
        super().__init__(f"File not found: {path}")
