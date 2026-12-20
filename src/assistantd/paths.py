"""Where the daemon keeps its config, state and control socket (spec §5.1)."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DataPaths:
    config_dir: Path
    data_dir: Path
    runtime_dir: Path
    db_path: Path
    socket_path: Path
    telegram_token_path: Path


def default_paths(
    env: Mapping[str, str] | None = None,
    *,
    home: Path | None = None,
    uid: int | None = None,
) -> DataPaths:
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    uid = os.getuid() if uid is None else uid
    config_dir = Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "assistantd"
    data_dir = Path(env.get("XDG_DATA_HOME") or home / ".local/share") / "assistantd"
    runtime_dir = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}") / "assistantd"
    return DataPaths(
        config_dir=config_dir,
        data_dir=data_dir,
        runtime_dir=runtime_dir,
        db_path=data_dir / "state.db",
        socket_path=runtime_dir / "control.sock",
        telegram_token_path=config_dir / "secrets" / "telegram_token",
    )
