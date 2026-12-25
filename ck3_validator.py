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


def validate_translation(source: str, translation: str) -> tuple[bool, str]:
    """Validate that translation preserves all CK3 control tokens from source.

    Returns:
        (is_valid, error_message)
    """
    src = extract_tokens(source)
    dst = extract_tokens(translation)

    if src.variables != dst.variables:
        return False, f"Variables mismatch: source={src.variables}, translation={dst.variables}"

    if src.commands != dst.commands:
        return False, f"Commands/Getters mismatch: source={src.commands}, translation={dst.commands}"

    if src.formatting_tags != dst.formatting_tags:
        return False, f"Formatting tags mismatch: source={src.formatting_tags}, translation={dst.formatting_tags}"

    if src.icons != dst.icons:
        return False, f"Icons mismatch: source={src.icons}, translation={dst.icons}"

    if src.newlines_count != dst.newlines_count:
        return False, f"Newlines count mismatch: source={src.newlines_count}, translation={dst.newlines_count}"

    return True, ""
