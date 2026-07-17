import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import pytest


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Redirect APPDATA/LOCALAPPDATA to a temp dir so tests never touch the
    real user profile, and reset module-level caches between tests."""
    appdata = tmp_path / "AppData" / "Roaming"
    localappdata = tmp_path / "AppData" / "Local"
    temp = tmp_path / "AppData" / "Local" / "Temp"
    appdata.mkdir(parents=True)
    localappdata.mkdir(parents=True)
    temp.mkdir(parents=True)
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))

    from jkb_mcp import config, executor, image_store, kernels, lifecycle

    def _reset():
        config._cache = None
        config._session_execution_enabled = False
        kernels._probe_cache.clear()
        executor._kernel_locks.clear()
        executor._clients.clear()
        lifecycle._managed.clear()
        image_store._call_counter["n"] = 0

    _reset()
    yield {"appdata": appdata, "localappdata": localappdata}
    _reset()
