"""Deterministic translation rules for context-dependent CK3 fragments.

These rules override model output (and existing cache rows) for strings whose
correct Simplified Chinese depends on the key name rather than on the English
source text alone. Rules run before model candidates in apply_results.

Rule layers:
1. Article fragments: `*_article` keys holding English/Greek/French articles
   become `$articleblank_article$` (official Simplified Chinese convention).
2. Official reference for structural keys: `dynnpat_*` / `dynnp_*` name
   particles and `*_prefix` / `*_suffix` / `*_postfix` keys adopt the official
   Simplified Chinese translation when the official English source is the same.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

ARTICLE_BLANK = "$articleblank_article$"
ARTICLE_KEY_SUFFIX = "_article"

# Lower-cased article fragments that CK3 stores in `*_article` keys and
# concatenates with a title or name (English, Greek, French).
ARTICLE_FRAGMENTS = frozenset({"the", "to", "l'", "a", "an"})

NAME_PARTICLE_RE = re.compile(r"^(?:dynnpat_|dynnp_)")
AFFIX_KEY_SUFFIXES = ("_prefix", "_suffix", "_postfix")

DEFAULT_VANILLA_ROOT = Path(
    r"E:\Platform\Steam\steamapps\common\Crusader Kings III\game\localization"
)
VANILLA_ROOT_ENV = "CK3_VANILLA_LOC_ROOT"

ENTRY_PATTERN = re.compile(
    r'^\s*(?P<key>[A-Za-z0-9_]+)\s*:\s*(?P<version>\d+\s*)?'
    r'"(?P<value>(?:\\.|[^"\\])*)"',
    re.MULTILINE,
)


def _normalize_source(text: str) -> str:
    return text.strip().casefold()


@dataclass(frozen=True)
class ReferenceIndex:
    """Official English/Simplified Chinese localization indexed by key."""

    en: dict[str, str] = field(default_factory=dict)
    cn: dict[str, str] = field(default_factory=dict)

    def official_translation(self, key: str, source_text: str) -> str | None:
        """Return the official CN value when the official EN source matches."""
        cn_value = self.cn.get(key)
        en_value = self.en.get(key)
        if cn_value is None or en_value is None:
            return None
        if _normalize_source(en_value) != _normalize_source(source_text):
            return None
        return cn_value


def _index_dir(root: Path) -> dict[str, str]:
    index: dict[str, str] = {}
    for path in sorted(root.glob("**/*.yml")):
        try:
            content = path.read_text(encoding="utf-8-sig")
        except Exception:
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
        for match in ENTRY_PATTERN.finditer(content):
            index.setdefault(match.group("key"), match.group("value"))
    return index


def load_reference_index(vanilla_root: Path | None = None) -> ReferenceIndex | None:
    """Load official EN/CN localization. Returns None when files are missing."""
    if vanilla_root is None:
        vanilla_root = Path(os.environ.get(VANILLA_ROOT_ENV) or DEFAULT_VANILLA_ROOT)
    en_root = vanilla_root / "english"
    cn_root = vanilla_root / "simp_chinese"
    if not en_root.is_dir() or not cn_root.is_dir():
        return None
    return ReferenceIndex(en=_index_dir(en_root), cn=_index_dir(cn_root))


_DEFAULT_REFERENCE: ReferenceIndex | None = None
_DEFAULT_REFERENCE_LOADED = False


def default_reference() -> ReferenceIndex | None:
    """Lazily load and cache the official reference index for this process."""
    global _DEFAULT_REFERENCE, _DEFAULT_REFERENCE_LOADED
    if not _DEFAULT_REFERENCE_LOADED:
        _DEFAULT_REFERENCE = load_reference_index()
        _DEFAULT_REFERENCE_LOADED = True
    return _DEFAULT_REFERENCE


def reset_default_reference() -> None:
    """Clear the cached reference index (used by tests)."""
    global _DEFAULT_REFERENCE, _DEFAULT_REFERENCE_LOADED
    _DEFAULT_REFERENCE = None
    _DEFAULT_REFERENCE_LOADED = False


def is_structural_key(key: str) -> bool:
    """True for name-particle and affix keys whose role depends on the key."""
    return bool(NAME_PARTICLE_RE.match(key)) or key.endswith(AFFIX_KEY_SUFFIXES)


def forced_translation(
    key: str,
    source_text: str,
    reference: ReferenceIndex | None = None,
) -> str | None:
    """Return the rule-mandated translation for (key, source), or None.

    Article fragments become the empty variable `$articleblank_article$`
    because Simplified Chinese has no articles. Structural keys adopt the
    official CN value when the official EN source is identical.
    """
    if key.endswith(ARTICLE_KEY_SUFFIX) and _normalize_source(source_text) in ARTICLE_FRAGMENTS:
        return ARTICLE_BLANK
    if reference is not None and is_structural_key(key):
        official = reference.official_translation(key, source_text)
        if official is not None:
            return official
    return None
