"""Create a CK3 local mod entry (.mod) pointing to the generated output folder.

No copying or directory junction is needed: CK3 launcher reads the path= field
in the .mod file and loads the mod directly from the project output directory.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from luxloc.core.pack_mod import DEFAULT_OUTPUT_ROOT, DEFAULT_SOURCE_ROOT, MOD_NAME, _read_supported_version

DEFAULT_MOD_DIR = (
    Path.home() / "Documents" / "Paradox Interactive" / "Crusader Kings III" / "mod"
)
MOD_FILE_NAME = "lux_renata_cn.mod"


def write_local_mod(
    mod_dir: Path = DEFAULT_MOD_DIR,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
    source_root: Path = DEFAULT_SOURCE_ROOT,
) -> Path:
    mod_root = output_root.resolve().parents[1]
    source_mod_root = source_root.parents[1] if source_root else None
    supported_version = _read_supported_version(source_mod_root)
    mod_dir.mkdir(parents=True, exist_ok=True)
    mod_file = mod_dir / MOD_FILE_NAME
    mod_path = mod_root.as_posix()
    content = "\n".join([
        'version="0.1.0"',
        "tags={",
        '\t"Translation"',
        "}",
        f'name="{MOD_NAME}"',
        f'supported_version="{supported_version}"',
        f'path="{mod_path}"',
    ]) + "\n"
    mod_file.write_text(content, encoding="utf-8")
    return mod_file


def main() -> int:
    parser = argparse.ArgumentParser(description="Register output mod as a CK3 local mod.")
    parser.add_argument("--mod-dir", type=Path, default=DEFAULT_MOD_DIR)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--source-root", type=Path, default=DEFAULT_SOURCE_ROOT)
    args = parser.parse_args()
    path = write_local_mod(args.mod_dir, args.output_root, args.source_root)
    print(f"Wrote local mod file: {path}")
    print("Enable it in the CK3 launcher (Playsets). No files were copied.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
