#!/usr/bin/env python3
"""Shared path resolution for SyncBank local state."""

from __future__ import annotations

import os
import platform
from pathlib import Path

APP_NAME = "SyncBank"


def in_docker() -> bool:
    return Path("/.dockerenv").exists()


def default_config_dir(app_name: str = APP_NAME) -> Path:
    system = platform.system().lower()
    home = Path.home()

    if system == "darwin":
        return home / "Library" / "Application Support" / app_name

    if system == "windows":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data) / app_name
        return home / "AppData" / "Local" / app_name

    xdg_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data_home:
        return Path(xdg_data_home) / app_name
    return home / ".local" / "share" / app_name


def resolve_config_dir(root_dir: Path, app_name: str = APP_NAME) -> Path:
    override = os.environ.get("SYNCBANK_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if in_docker():
        return root_dir / "data"
    return default_config_dir(app_name)
