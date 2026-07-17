import json
import os

from jkb_mcp import config
from jkb_mcp.errors import InvalidConfirmationError


def test_default_config_created_on_first_load():
    assert not os.path.exists(config.config_path())
    data = config.load_config()
    assert os.path.exists(config.config_path())
    assert data["execution_enabled"] is False


def test_execution_disabled_by_default():
    assert config.is_execution_enabled() is False


def test_enable_requires_exact_confirm_phrase():
    try:
        config.enable_execution("sure")
        assert False, "expected InvalidConfirmationError"
    except InvalidConfirmationError:
        pass
    assert config.is_execution_enabled() is False


def test_enable_with_correct_phrase_is_session_scoped():
    config.enable_execution("I understand the risk")
    assert config.is_execution_enabled() is True

    # Deliberately NOT persisted: the tool-based opt-in dies with the
    # process. Only a human config.json edit enables persistently.
    data = config.reload_config()
    assert data["execution_enabled"] is False
    assert config.is_execution_enabled() is True  # session flag still set

    config._session_execution_enabled = False
    assert config.is_execution_enabled() is False


def test_disable_execution_clears_session_and_disk():
    config.enable_execution("I understand the risk")
    config.disable_execution()
    assert config.is_execution_enabled() is False


def test_disable_execution_clears_persistent_flag():
    import json
    import os
    os.makedirs(config.config_dir(), exist_ok=True)
    with open(config.config_path(), "w") as f:
        json.dump({"execution_enabled": True}, f)
    config.reload_config()
    assert config.is_execution_enabled() is True

    config.disable_execution()
    assert config.is_execution_enabled() is False
    data = config.load_config(force_reload=True)
    assert data["execution_enabled"] is False


def test_corrupt_config_falls_back_to_defaults():
    os.makedirs(config.config_dir(), exist_ok=True)
    with open(config.config_path(), "w") as f:
        f.write("{ not valid json")

    data = config.load_config(force_reload=True)
    assert data["execution_enabled"] is False


def test_partial_config_merges_with_defaults():
    os.makedirs(config.config_dir(), exist_ok=True)
    with open(config.config_path(), "w") as f:
        json.dump({"execution_enabled": True}, f)

    data = config.load_config(force_reload=True)
    assert data["execution_enabled"] is True
    assert "limits" in data
    assert data["limits"]["max_stdout_bytes"] == 200_000
