"""Shared paths for the local translation workspace."""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_MOD_ROOT = Path(
    r"E:\Platform\Steam\steamapps\workshop\content\1158310\3637096776"
)
DEFAULT_VANILLA_ROOT = Path(
    r"E:\Platform\Steam\steamapps\common\Crusader Kings III\game\localization"
)


def _path_from_env(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else default


MOD_ROOT = _path_from_env("LUX_RENATA_MOD_ROOT", DEFAULT_MOD_ROOT)
SOURCE_ROOT = MOD_ROOT / "localization" / "english"
VANILLA_ROOT = _path_from_env("CK3_VANILLA_LOC_ROOT", DEFAULT_VANILLA_ROOT)
