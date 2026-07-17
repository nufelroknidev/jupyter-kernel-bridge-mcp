"""Live stress battery: kernel death, concurrency, giant output, input(),
unicode, shadowed builtins, mid-notebook errors, oversized figures."""

import json
import os
import subprocess
import sys
import threading
import time

# Runnable from a plain clone (no pip install needed), like conftest.py does.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

# The battery prints kernel output (emoji, CJK); don't let a cp1252 console
# kill the run at the report line.
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from jkb_mcp import lifecycle, notebook, executor, variables, config  # noqa: E402
from jkb_mcp.errors import BridgeError, KernelBusyError  # noqa: E402

config.load_config()
SCRATCH = os.path.dirname(os.path.abspath(__file__))
results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {str(detail)[:110]}")


conn = lifecycle.start_kernel(cwd=SCRATCH)
print("kernel up:", os.path.basename(conn))

# 1. Unicode + emoji through the full pipe
r = executor.run_code("print('héllo 世界 🚀'); '∑∫√'")
check("unicode stdout+result", "🚀" in r["stdout"] and "∑∫√" in r["result"], r["result"])

# 2. Giant stdout is capped, kernel stays healthy
r = executor.run_code("print('x' * 10_000_000)", timeout=60)
cap = config.get_limits()["max_stdout_bytes"]
check("giant stdout capped", len(r["stdout"]) <= cap + 1000 and not r["timed_out"],
      f"len={len(r['stdout'])}, cap={cap}")
r = executor.run_code("'alive'")
check("kernel healthy after giant output", r["result"] == "'alive'")

# 3. input() auto-answered, no hang
t0 = time.time()
r = executor.run_code("a = input('type: '); print('got', repr(a))", timeout=20)
check("input() auto-answered", "got ''" in r["stdout"] and time.time() - t0 < 15)

# 4. SystemExit in cell doesn't kill kernel
r = executor.run_code("import sys; sys.exit(3)")
r2 = executor.run_code("'still here'")
check("sys.exit handled", r["error"] is not None and r2["result"] == "'still here'",
      (r["error"] or "")[:40])

# 5. Shadowed print doesn't break variable inspection
executor.run_code("print = 'shadowed!'; myvar = [1,2,3]")
data, _ = variables.list_variables()
check("list_variables with shadowed print", "myvar" in data, sorted(data))
d, _ = variables.get_variable("myvar")
check("get_variable with shadowed print", d.get("repr") == "[1, 2, 3]", d)
executor.run_code("del print")

# 6. Weird objects: repr raises, shape raises, recursive list
executor.run_code(
    "class Evil:\n"
    "    def __repr__(self): raise RuntimeError('nope')\n"
    "    @property\n"
    "    def shape(self): raise ValueError('no shape')\n"
    "evil = Evil()\n"
    "rec = []; rec.append(rec)"
)
data, _ = variables.list_variables()
check("evil objects listed without crash", "evil" in data and "rec" in data)
d, _ = variables.get_variable("evil")
check("get_variable(evil repr) safe", "repr failed" in d.get("repr", ""), d.get("repr"))

# 7. Concurrency: second call while kernel busy -> KernelBusyError
def busy():
    executor.run_code("import time; time.sleep(4)", timeout=30)
th = threading.Thread(target=busy)
th.start()
time.sleep(0.8)
try:
    executor.run_code("1")
    check("busy kernel rejects overlap", False, "no exception raised")
except KernelBusyError:
    check("busy kernel rejects overlap", True)
except Exception as e:
    check("busy kernel rejects overlap", False, repr(e))
th.join()

# 8. Notebook with mid-way error: partial outputs saved, rest skipped
nbp = os.path.join(SCRATCH, "err_nb.ipynb")
json.dump({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
    {"cell_type": "code", "source": "ok1 = 1\nprint('first ok')", "outputs": [], "execution_count": None, "metadata": {}},
    {"cell_type": "code", "source": "raise ValueError('boom')", "outputs": [], "execution_count": None, "metadata": {}},
    {"cell_type": "code", "source": "print('should be skipped')", "outputs": [], "execution_count": None, "metadata": {}},
]}, open(nbp, "w", encoding="utf-8"))
res = notebook.execute_notebook(nbp, kernel=0)
statuses = [c["status"] for c in res["cells"]]
saved = json.load(open(nbp, encoding="utf-8"))
err_out = saved["cells"][1]["outputs"]
check("mid-notebook error handling", statuses == ["ok", "error", "skipped"], statuses)
check("error traceback saved to file",
      any(o.get("output_type") == "error" and o.get("ename") == "ValueError" for o in err_out))
check("skipped cell outputs untouched", saved["cells"][2]["outputs"] == [])

# 9. stop_on_error=False runs everything
res = notebook.execute_notebook(nbp, kernel=0, stop_on_error=False)
check("stop_on_error=False continues", [c["status"] for c in res["cells"]] == ["ok", "error", "ok"])

# 10. Oversized figure not embedded, notebook stays small
nbp2 = os.path.join(SCRATCH, "big_nb.ipynb")
json.dump({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
    {"cell_type": "code",
     "source": "%matplotlib inline\nimport matplotlib.pyplot as plt\nimport numpy as np\n"
               "plt.figure(figsize=(60,60), dpi=300)\nplt.imshow(np.random.rand(3000,3000))\nplt.show()",
     "outputs": [], "execution_count": None, "metadata": {}},
]}, open(nbp2, "w", encoding="utf-8"))
res = notebook.execute_notebook(nbp2, kernel=0, timeout_per_cell=180)
size = os.path.getsize(nbp2)
saved = json.load(open(nbp2, encoding="utf-8"))
note = any("was not embedded" in o.get("text", "") for o in saved["cells"][0]["outputs"]
           if o.get("output_type") == "stream")
big = any(len(o.get("data", {}).get("image/png", "")) * 3 // 4 > config.get_limits()["max_image_bytes"]
          for o in saved["cells"][0]["outputs"] if o.get("output_type") != "stream")
check("oversized figure capped", res["cells"][0]["status"] == "ok" and not big,
      f"file={size:,}B, cap_note={note}")

# 11. Kill the kernel process behind our back -> the DeathWatch detects it
# in seconds instead of burning the caller's full timeout, then recovery.
from jkb_mcp.errors import KernelDiedMidExecutionError  # noqa: E402
t0 = time.time()
try:
    executor.run_code("import os; os._exit(0)", timeout=60)  # hard-kill from inside
    check("mid-exec death detected fast", False, "returned normally?!")
except KernelDiedMidExecutionError:
    check("mid-exec death detected fast", time.time() - t0 < 20,
          f"detected in {time.time()-t0:.1f}s (timeout was 60s)")
except Exception as e:
    check("mid-exec death detected fast", False, f"wrong error: {type(e).__name__}")
time.sleep(1.5)
kernels_mod = __import__("jkb_mcp.kernels", fromlist=["x"])
kernels_mod._probe_cache.clear()
try:
    r = executor.run_code("1", timeout=10)
    # select_kernel may fall back to another live kernel -- acceptable if notice says so
    check("dead kernel handled", r.get("notice") is not None, r.get("notice"))
except BridgeError as e:
    check("dead kernel handled", True, str(e)[:60])
rr = lifecycle.restart_kernel(0)
check("restart revives killed managed kernel", rr["managed"])
r = executor.run_code("'revived'")
check("revived kernel executes", r["result"] == "'revived'")

# 12. Timeout on a BLOCKING sleep: Windows interrupts can't break C calls.
# Expect: honest interrupt caveat, immediate retry -> KernelBusyError (not
# DeadKernelError!), full recovery once the sleep finishes. This exact
# scenario shipped broken in early builds -- keep it forever.
name0 = os.path.basename(lifecycle.managed_kernels()[0])
r = executor.run_code("import time; time.sleep(10)", kernel=name0,
                      explicit_index=True, timeout=3)
check("blocking-sleep timeout carries caveat",
      r["timed_out"] and "blocking" in (r["interrupt_note"] or ""),
      (r["interrupt_note"] or "")[:60])
try:
    executor.run_code("1", kernel=name0, explicit_index=True, timeout=5)
    check("busy-not-dead diagnosis", False, "ran while kernel busy?!")
except KernelBusyError:
    check("busy-not-dead diagnosis", True)
except BridgeError as e:
    check("busy-not-dead diagnosis", False, f"wrong error: {type(e).__name__}")
time.sleep(10)
r = executor.run_code("'recovered'", kernel=name0, explicit_index=True, timeout=15)
check("recovery after sleep completes", r["result"] == "'recovered'")

# 13. CPU-bound loops DO interrupt promptly (unlike blocking C calls)
t0 = time.time()
r = executor.run_code("i=0\nwhile True: i+=1", kernel=name0,
                      explicit_index=True, timeout=4)
time.sleep(1.5)
r2 = executor.run_code("'alive'", kernel=name0, explicit_index=True, timeout=15)
check("CPU-bound loop interrupted", r["timed_out"] and time.time() - t0 < 12
      and r2["result"] == "'alive'")

# 14. Cross-PROCESS busy: a second server process must see KernelBusyError
_src = os.path.abspath(os.path.join(SCRATCH, "..", "src"))
child_code = (
    f"import sys; sys.path.insert(0, {_src!r})\n"
    "from jkb_mcp import executor\n"
    "from jkb_mcp.errors import KernelBusyError\n"
    "try:\n"
    f"    executor.run_code('1', kernel={name0!r}, explicit_index=True, timeout=10)\n"
    "    print('RAN')\n"
    "except KernelBusyError:\n"
    "    print('BUSY')\n"
    "except Exception as e:\n"
    "    print('OTHER:', type(e).__name__)\n"
)
th2 = threading.Thread(target=lambda: executor.run_code(
    "import time; time.sleep(8)", kernel=name0, explicit_index=True, timeout=30))
th2.start()
time.sleep(2.5)
p = subprocess.run([sys.executable, "-c", child_code], capture_output=True,
                   text=True, timeout=60)
th2.join()
check("cross-process busy lock", "BUSY" in p.stdout, p.stdout.strip()[:60])
time.sleep(6)  # let the sleep cell drain before shutdown

# 15b. Tracked interrupt: on an idle kernel it confirms landing; on a
# kernel stuck in a blocking sleep, force=True escalates to hard restart.
r = executor.interrupt(kernel=name0)
check("interrupt on idle kernel confirms landed", r["landed"] and not r["forced"])

th3 = threading.Thread(target=lambda: executor.run_code(
    "import time; time.sleep(30)", kernel=name0, explicit_index=True, timeout=12))
th3.start()
time.sleep(1.5)
t0 = time.time()
r = executor.interrupt(kernel=name0, force=True)
check("force interrupt escalates to restart",
      r["forced"] and not r["landed"] and time.time() - t0 < 30,
      f"({time.time()-t0:.1f}s, note: {r['note'][:60]})")
th3.join()
rr = executor.run_code("'fresh'", kernel=name0, explicit_index=True, timeout=20)
check("kernel usable after force restart", rr["result"] == "'fresh'")

# 15. Name-based addressing survives a newer kernel appearing (index shift)
conn2 = lifecycle.start_kernel()  # becomes index 0, shifting the old kernel
r = executor.run_code("'still target'", kernel=name0, explicit_index=True,
                      timeout=15)
check("name handle survives index shift", r["result"] == "'still target'")
lifecycle.shutdown_kernel(os.path.basename(conn2))

lifecycle.shutdown_kernel(0)
os.remove(nbp)
os.remove(nbp2)

fails = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(fails)}/{len(results)} passed"
      + (f"  FAILURES: {fails}" if fails else "  -- STRESS BATTERY CLEAN"))
