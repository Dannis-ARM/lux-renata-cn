"""Generate CK3 descriptor.mod for the Lux Renata Simplified Chinese mod."""

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

DEFAULT_OUTPUT_ROOT = Path("output/localization/simp_chinese")
DEFAULT_SOURCE_ROOT = Path(
    r"E:\Platform\Steam\steamapps\workshop\content\1158310\3637096776\localization\english"
)
REFERENCE_MOD_ROOT = Path(
    r"E:\Platform\Steam\steamapps\workshop\content\1158310\3640642306"
)
MOD_NAME = "Lux Renata 简体中文汉化"
DEFAULT_SUPPORTED_VERSION = "1.21.*"


def _read_supported_version(source_mod_root: Path | None) -> str:
    if source_mod_root is None:
        return DEFAULT_SUPPORTED_VERSION
    descriptor = source_mod_root / "descriptor.mod"
    if not descriptor.exists():
        return DEFAULT_SUPPORTED_VERSION
    try:
        content = descriptor.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return DEFAULT_SUPPORTED_VERSION
    match = re.search(r'^\s*supported_version\s*=\s*"([^"]+)"', content, re.MULTILINE)
    return match.group(1) if match else DEFAULT_SUPPORTED_VERSION


def _read_remote_file_id(descriptor: Path) -> str | None:
    """Read the Steam Workshop item id from an existing descriptor, if any."""
    if not descriptor.exists():
        return None
    try:
        content = descriptor.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return None
    match = re.search(r'^\s*remote_file_id\s*=\s*"([^"]+)"', content, re.MULTILINE)
    return match.group(1) if match else None


def write_descriptor(
    output_root: Path = DEFAULT_OUTPUT_ROOT,
    source_root: Path = DEFAULT_SOURCE_ROOT,
) -> Path:
    """Write descriptor.mod at the mod root (two levels above localization/simp_chinese)."""
    mod_root = output_root.parents[1]
    source_mod_root = source_root.parents[1] if source_root is not None else None
    supported_version = _read_supported_version(source_mod_root)

    mod_root.mkdir(parents=True, exist_ok=True)
    descriptor_path = mod_root / "descriptor.mod"
    remote_file_id = _read_remote_file_id(descriptor_path)
    thumbnail = mod_root / "thumbnail.png"
    if not thumbnail.exists():
        reference_thumbnail = REFERENCE_MOD_ROOT / "thumbnail.png"
        if reference_thumbnail.exists():
            shutil.copy2(reference_thumbnail, thumbnail)

    lines = [
        'version="0.1.0"',
        "tags={",
        '\t"Translation"',
        "}",
        f'name="{MOD_NAME}"',
        f'supported_version="{supported_version}"',
    ]
    if thumbnail.exists():
        lines.append('picture="thumbnail.png"')
    if remote_file_id:
        lines.append(f'remote_file_id="{remote_file_id}"')

    descriptor_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return descriptor_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate descriptor.mod for output mod.")
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    args = parser.parse_args()
    path = write_descriptor(args.output_root, args.source_root)
    print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
