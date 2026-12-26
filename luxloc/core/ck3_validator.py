"""Robust CK3 Localization Token Extractor and Validator.

Covers all official CK3 localization syntax categories:
1. Variables ($...$)
2. Script commands / Scopes ([...])
3. Formatting tags (#TAG ... #!)
4. Icons (@...! or @...)
5. Escape sequences (\n)
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass


@dataclass(frozen=True)
class CK3Tokens:
    variables: tuple[str, ...]
    commands: tuple[str, ...]
    formatting_tags: tuple[str, ...]
    icons: tuple[str, ...]
    newlines_count: int


VAR_PATTERN = re.compile(r'\$[A-Za-z0-9_]+\$')
CMD_PATTERN = re.compile(r'\[[^\]]+\]')
FMT_PATTERN = re.compile(r'#[a-zA-Z0-9_]+|#!')
ICON_PATTERN = re.compile(r'@[a-zA-Z0-9_]+(?:!)?')


def extract_tokens(text: str) -> CK3Tokens:
    """Extract all CK3 control tokens from a localization string."""
    return CK3Tokens(
        variables=tuple(VAR_PATTERN.findall(text)),
        commands=tuple(CMD_PATTERN.findall(text)),
        formatting_tags=tuple(FMT_PATTERN.findall(text)),
        icons=tuple(ICON_PATTERN.findall(text)),
        newlines_count=text.count(r'\n') + text.count('\n'),
    )


_GRAMMAR_HELPER_RE = re.compile(r'^\[(?:Char[A-Z][A-Za-z]*|_[a-z]+)\(')
_OPTIONAL_GETTER_RE = re.compile(r'\.(?:GetHerHis|GetSheHe|GetHerHim|GetHerselfHimself)\b')
_TEXT_COMMANDS = ("[Concept(", "[Glossary(")
_SELECT_COMMANDS = ("[SelectLocalization(", "[Select_CString(")
_QUOTED_RE = re.compile(r"'[^']*'")


def _normalize_command(token: str) -> str | None:
    """Normalize a command token before comparison.

    - English grammar helpers `[CharAreIs(...)]`, `[_s(...)]` may be omitted in Chinese.
    - Pronoun getters `GetHerHis/GetSheHe/GetHerHim/GetHerselfHimself` may be omitted.
    - `[Concept('key', 'Display')]` keeps the key; `[Glossary('Display', 'KEY')]` keeps KEY.
    - `[SelectLocalization(...)]` / `[Select_CString(...)]` text arguments may be translated.
    - `|E]` tooltip suffix is optional.
    """
    if _GRAMMAR_HELPER_RE.match(token) or "localplayerstring(" in token.lower():
        return None
    if _OPTIONAL_GETTER_RE.search(token):
        return None
    normalized = token[:-3] + "]" if token.endswith("|E]") else token
    if normalized.startswith(_TEXT_COMMANDS):
        matches = list(_QUOTED_RE.finditer(normalized))
        if matches:
            # Concept keeps first key; Glossary keeps last key.
            keep_index = 0 if normalized.startswith("[Concept(") else len(matches) - 1
            parts = []
            last = 0
            for idx, match in enumerate(matches):
                parts.append(normalized[last:match.start()])
                parts.append(match.group(0) if idx == keep_index else "'<TEXT>'")
                last = match.end()
            parts.append(normalized[last:])
            normalized = "".join(parts)
    elif "select_cstring(" in normalized.lower() or normalized.startswith(_SELECT_COMMANDS):
        # Keep key-like strings (containing underscores); mask translatable option text.
        normalized = _QUOTED_RE.sub(
            lambda m: m.group(0) if re.fullmatch(r"'[A-Za-z0-9]+_[A-Za-z0-9_]+'", m.group(0)) else "'<TEXT>'",
            normalized,
        )
    return normalized


def _command_counter(commands: tuple[str, ...]) -> Counter[str]:
    counter: Counter[str] = Counter()
    for token in commands:
        normalized = _normalize_command(token)
        if normalized is not None:
            counter[normalized] += 1
    return counter


def _has_translatable_text(text: str) -> bool:
    stripped = re.sub(r'\$[A-Za-z0-9_]+\$|\[[^\]]+\]|#[A-Za-z0-9_]+|#!|@[A-Za-z0-9_]+!?', '', text)
    stripped = stripped.strip().lower()
    if not re.search(r'[A-Za-z]', stripped):
        return False
    # English articles legitimately become empty in Chinese.
    return stripped not in {"the", "a", "an"}


def normalize_newlines(text: str) -> str:
    """Store line breaks as CK3's literal \\n escape instead of raw newline characters."""
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")


def validate_translation(source: str, translation: str) -> tuple[bool, str]:
    """Validate that translation preserves all CK3 control tokens from source.

    Returns:
        (is_valid, error_message)
    """
    src = extract_tokens(source)
    dst = extract_tokens(translation)

    if not translation.strip() and _has_translatable_text(source):
        return False, "Empty translation for non-empty source"

    # Chinese word order legitimately reorders tokens, so compare as multisets.
    if Counter(src.variables) != Counter(dst.variables):
        return False, f"Variables mismatch: source={src.variables}, translation={dst.variables}"

    if _command_counter(src.commands) != _command_counter(dst.commands):
        return False, f"Commands/Getters mismatch: source={src.commands}, translation={dst.commands}"

    if Counter(src.formatting_tags) != Counter(dst.formatting_tags):
        return False, f"Formatting tags mismatch: source={src.formatting_tags}, translation={dst.formatting_tags}"

    if Counter(src.icons) != Counter(dst.icons):
        return False, f"Icons mismatch: source={src.icons}, translation={dst.icons}"

    if src.newlines_count != dst.newlines_count:
        return False, (
            f"Newlines count mismatch: source={src.newlines_count}, translation={dst.newlines_count} "
            "(remove extra line breaks; a trailing newline also counts)"
        )

    return True, ""
