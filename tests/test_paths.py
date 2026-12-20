import dataclasses
import os
from pathlib import Path

import pytest

from assistantd.paths import DataPaths, default_paths


def test_default_paths_use_xdg(tmp_path):
    env = {"XDG_CONFIG_HOME": str(tmp_path / "c"), "XDG_DATA_HOME": str(tmp_path / "d"),
           "XDG_RUNTIME_DIR": str(tmp_path / "r")}
    p = default_paths(env=env, home=tmp_path / "h", uid=1000)
    assert p.config_dir == tmp_path / "c/assistantd"
    assert p.db_path == tmp_path / "d/assistantd/state.db"
    assert p.socket_path == tmp_path / "r/assistantd/control.sock"
    assert p.telegram_token_path == tmp_path / "c/assistantd/secrets/telegram_token"


def test_default_paths_fallback_runtime(tmp_path):
    p = default_paths(env={}, home=tmp_path / "h", uid=1000)
    assert p.runtime_dir == Path("/run/user/1000/assistantd")


def test_default_paths_fallback_config_and_data(tmp_path):
    p = default_paths(env={}, home=tmp_path / "h", uid=1000)
    assert p.config_dir == tmp_path / "h/.config/assistantd"
    assert p.data_dir == tmp_path / "h/.local/share/assistantd"
    assert p.db_path == tmp_path / "h/.local/share/assistantd/state.db"
    assert p.telegram_token_path == tmp_path / "h/.config/assistantd/secrets/telegram_token"


def test_default_paths_ignore_empty_xdg_values(tmp_path):
    p = default_paths(env={"XDG_CONFIG_HOME": "", "XDG_DATA_HOME": "", "XDG_RUNTIME_DIR": ""},
                      home=tmp_path / "h", uid=1000)
    assert p.config_dir == tmp_path / "h/.config/assistantd"
    assert p.runtime_dir == Path("/run/user/1000/assistantd")


def test_default_paths_without_arguments_use_process_user():
    p = default_paths()
    assert p.config_dir == Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "assistantd"
    assert p.socket_path.name == "control.sock"
    assert p.socket_path.parent.name == "assistantd"


def test_data_paths_are_frozen():
    p = default_paths(env={}, home=Path("/h"), uid=1000)
    assert dataclasses.is_dataclass(p)
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.db_path = Path("/elsewhere.db")
