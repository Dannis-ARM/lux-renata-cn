"""Scan all English localization files in the Lux Renata mod to discover and track

all unique CK3 placeholders and control tokens.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from collections import Counter

from luxloc.config import MOD_ROOT

SOURCE_ROOT = MOD_ROOT

# Regex patterns for CK3 tokens
VAR_PATTERN = re.compile(r'\$[A-Za-z0-9_]+\$')
CMD_PATTERN = re.compile(r'\[[^\]]+\]')
FMT_PATTERN = re.compile(r'#[a-zA-Z0-9_]+|#!')
ICON_PATTERN = re.compile(r'@[a-zA-Z0-9_]+(?:!)?')

# Localization entry pattern: KEY:version "value"
ENTRY_PATTERN = re.compile(
    rf'^\s*(?P<key>[A-Za-z0-9_]+)\s*:\s*(?P<version>\d+\s*)?'
    r'"(?P<value>(?:\\.|[^"\\])*)"',
    re.MULTILINE,
)


def main() -> int:
    loc_dir = SOURCE_ROOT / "localization"
    if not loc_dir.exists():
        print(
            f"Error: Localization directory not found at {loc_dir}. "
            "Set LUX_RENATA_MOD_ROOT to the mod directory.",
            file=sys.stderr,
        )
        return 1

    print(f"Scanning localization files in {loc_dir}...")
    yml_files = list(loc_dir.glob("**/*.yml"))
    print(f"Found {len(yml_files)} .yml files.")

    all_variables = Counter()
    all_commands = Counter()
    all_formatting = Counter()
    all_icons = Counter()
    total_entries = 0

    for path in yml_files:
        try:
            content = path.read_text(encoding="utf-8-sig")
        except Exception:
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue

        for match in ENTRY_PATTERN.finditer(content):
            total_entries += 1
            val = match.group("value")
            
            for v in VAR_PATTERN.findall(val):
                all_variables[v] += 1
            for c in CMD_PATTERN.findall(val):
                all_commands[c] += 1
            for f in FMT_PATTERN.findall(val):
                all_formatting[f] += 1
            for i in ICON_PATTERN.findall(val):
                all_icons[i] += 1

    registry = {
        "total_files_scanned": len(yml_files),
        "total_entries_scanned": total_entries,
        "variables": dict(all_variables.most_common()),
        "commands": dict(all_commands.most_common()),
        "formatting_tags": dict(all_formatting.most_common()),
        "icons": dict(all_icons.most_common()),
    }

    output_path = Path("placeholder-registry.json")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\nScan completed successfully!")
    print(f"- Total entries scanned: {total_entries}")
    print(f"- Unique variables ($...$): {len(all_variables)}")
    print(f"- Unique commands ([...]): {len(all_commands)}")
    print(f"- Unique formatting tags (#...): {len(all_formatting)}")
    print(f"- Unique icons (@...): {len(all_icons)}")
    print(f"- Registry saved to {output_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
