"""Export a consistent translation cache snapshot as local CK3 YAML."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from itertools import groupby
from pathlib import Path
from tempfile import NamedTemporaryFile

from luxloc.core.apply_results import quote_ck3
from luxloc.core.apply_translation_rules import output_path_for
from luxloc.core.pack_mod import write_descriptor


def _replace_yaml(path: Path, lines: list[str]) -> bool:
    content = ("\n".join(lines) + "\n").encode("utf-8-sig")
    if path.is_file() and path.read_bytes() == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=".luxloc-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return True


def export_yaml(db_path: Path, source_root: Path, output_root: Path) -> dict:
    if not source_root.is_dir() or not db_path.is_file():
        raise ValueError("Configure the source directory and translation database before exporting YAML.")
    counts = {"files": 0, "files_updated": 0, "total_entries": 0}
    output_root = output_root.resolve()
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            "SELECT file_path,key,version,COALESCE(translated_text,source_text) "
            "FROM translations ORDER BY file_path,rowid"
        )
        for file_path, entries in groupby(rows, key=lambda row: row[0]):
            path = output_path_for(output_root, file_path).resolve()
            if not path.is_relative_to(output_root) or path.suffix != ".yml":
                raise ValueError(f"Invalid localization output path: {file_path}")
            lines = ["l_simp_chinese:"]
            for _, key, version, text in entries:
                header = f"{key}:{version}" if version else f"{key}:"
                lines.append(f' {header} "{quote_ck3(text or "")}"')
                counts["total_entries"] += 1
            counts["files"] += 1
            counts["files_updated"] += int(_replace_yaml(path, lines))
    if not counts["total_entries"]:
        raise ValueError("The translation database has no entries to export.")
    return {**counts, "descriptor": str(write_descriptor(output_root, source_root))}
