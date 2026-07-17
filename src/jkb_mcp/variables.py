"""Read variables out of a live kernel's namespace without the caller having
to hand-write introspection snippets.

Works by executing a small self-contained probe in the kernel that prints a
JSON payload between unique markers, then parsing it out of stdout. The probe
only uses underscore-prefixed temp names and cleans up after itself, so it
never pollutes the user's namespace (and _-prefixed names are excluded from
listings for the same reason).
"""

import json
import re

from . import executor
from .errors import BridgeError
from .logging_setup import get_logger

log = get_logger("jkb_mcp.variables")

_MARK_START = "<<JKB_VARS>>"
_MARK_END = "<<END_JKB_VARS>>"

_LIST_PROBE = """
def _jkb_list_vars():
    import json, sys
    skip_types = ("module", "function", "type", "builtin_function_or_method",
                  "method", "ABCMeta", "MethodType")
    out = {}
    for k, v in list(globals().items()):
        if k.startswith("_") or k in ("In", "Out", "exit", "quit", "open"):
            continue
        t = type(v).__name__
        if t in skip_types:
            continue
        info = {"type": t}
        try:
            if hasattr(v, "shape"):
                info["shape"] = str(tuple(v.shape))
            elif hasattr(v, "__len__") and t != "str":
                info["len"] = len(v)
        except Exception:
            pass
        try:
            # sys.getsizeof is shallow -- a multi-GB DataFrame reports a few
            # KB. Prefer the container's own deep accounting when available.
            if hasattr(v, "memory_usage"):
                mu = v.memory_usage(deep=True)
                info["size_bytes"] = int(mu.sum() if hasattr(mu, "sum") else mu)
            elif hasattr(v, "nbytes"):
                info["size_bytes"] = int(v.nbytes)
            else:
                info["size_bytes"] = sys.getsizeof(v)
        except Exception:
            pass
        out[k] = info
    return out
__import__("sys").stdout.write("%s" + __import__("json").dumps(_jkb_list_vars()) + "%s\\n")
del _jkb_list_vars
""" % (_MARK_START, _MARK_END)

_GET_PROBE = """
def _jkb_get_var():
    import json
    name = %(name)r
    g = globals()
    if name not in g:
        return {"error": "variable %%r is not defined in this kernel" %% name}
    v = g[name]
    t = type(v).__name__
    out = {"name": name, "type": t}
    try:
        mod = type(v).__module__
        if mod not in ("builtins",):
            out["type"] = mod + "." + t
    except Exception:
        pass
    try:
        if hasattr(v, "shape"):
            out["shape"] = str(tuple(v.shape))
        if hasattr(v, "dtype"):
            out["dtype"] = str(v.dtype)
        if hasattr(v, "dtypes"):
            out["dtypes"] = str(v.dtypes)[:1000]
        if hasattr(v, "columns"):
            out["columns"] = [str(c) for c in list(v.columns)[:200]]
        if hasattr(v, "head") and hasattr(v, "to_string"):
            out["head"] = v.head(%(head_rows)d).to_string()[:%(max_chars)d]
    except Exception as e:
        out["introspect_error"] = repr(e)
    try:
        r = repr(v)
        out["repr"] = r[:%(max_chars)d]
        out["repr_truncated"] = len(r) > %(max_chars)d
    except Exception as e:
        out["repr"] = "<repr failed: %%r>" %% e
    return out
__import__("sys").stdout.write("%(ms)s" + __import__("json").dumps(_jkb_get_var(), default=str) + "%(me)s\\n")
del _jkb_get_var
"""


def _run_probe(code, kernel, explicit_index):
    result = executor.run_code(code, kernel=kernel, timeout=30,
                               explicit_index=explicit_index)
    if result["error"]:
        raise BridgeError(f"Introspection failed in kernel: {result['error']}")
    m = re.search(re.escape(_MARK_START) + r"(.*?)" + re.escape(_MARK_END),
                  result["stdout"], re.DOTALL)
    if not m:
        raise BridgeError(
            "Introspection probe produced no payload (stdout may have been "
            "truncated by output limits)."
        )
    try:
        return json.loads(m.group(1)), result
    except json.JSONDecodeError as e:
        raise BridgeError(f"Introspection payload was not valid JSON: {e}")


def list_variables(kernel=0, explicit_index=False):
    """Return {name: {type, shape/len, size_bytes}} for user-defined,
    non-underscore variables in the kernel's global namespace."""
    payload, result = _run_probe(_LIST_PROBE, kernel, explicit_index)
    return payload, result["kernel_index"]


def get_variable(name, kernel=0, max_chars=4000, head_rows=10,
                 explicit_index=False):
    """Return a detailed preview of one variable: qualified type, shape,
    dtype(s), columns and head() for tabular objects, capped repr."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise BridgeError(f"{name!r} is not a valid Python identifier.")
    code = _GET_PROBE % {
        "name": name,
        "max_chars": int(max_chars),
        "head_rows": int(head_rows),
        "ms": _MARK_START,
        "me": _MARK_END,
    }
    payload, result = _run_probe(code, kernel, explicit_index)
    return payload, result["kernel_index"]
