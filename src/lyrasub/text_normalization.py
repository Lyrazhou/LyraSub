"""Non-destructive Chinese script normalization and explicit local punctuation cleanup."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from opencc import OpenCC

_T2S = OpenCC("t2s")
_TILDE_PUNCTUATION = set("~～〜")
_URL_BODY = r"[^\s，。！？；：、“”‘’（）【】《》]+"
_TECHNICAL_SPAN_RE = re.compile(
    "|".join(
        (
            rf"(?:https?://|ftp://|www\.){_URL_BODY}",
            r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}",
            r"(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}",
            rf"[A-Za-z]:[\\/]{_URL_BODY}",
            r"\d+(?:[.,:/\-]\d+)+",
            r"[A-Za-z]*\d+(?:\.\d+)+",
        )
    ),
    re.IGNORECASE,
)
_PROTECTED_TOKEN_RE = re.compile(r"[\ue000](\d+)[\ue001]")


@dataclass(frozen=True, slots=True)
class PunctuationRemovalResult:
    text: str
    removed_count: int


def to_simplified_chinese(text: str) -> str:
    """Convert traditional Chinese characters to simplified Chinese.

    The converter leaves Latin text, numerals, punctuation, timecodes and already
    simplified characters unchanged. It is intentionally invoked only for
    generated/LLM text; manual table edits remain exactly as the user typed them.
    """
    return _T2S.convert(text) if text else text


def _is_punctuation(character: str) -> bool:
    return unicodedata.category(character).startswith("P") or character in _TILDE_PUNCTUATION


def _is_latin_alnum(character: str) -> bool:
    return character.isascii() and character.isalnum()


def _remove_token_punctuation(token: str) -> tuple[str, int]:
    """Keep word-internal readable separators, not sentence punctuation.

    Technical spans are protected before this function runs. Latin apostrophes,
    hyphens and underscores inside words remain readable. Decimal dots and numeric
    time/date separators are kept as a fallback for short numeric expressions.
    Everything else in Unicode punctuation categories is removed from the edges
    and between otherwise separate words.
    """
    start = 0
    end = len(token)
    while start < end and _is_punctuation(token[start]):
        start += 1
    while end > start and _is_punctuation(token[end - 1]):
        end -= 1
    removed_count = start + len(token) - end
    candidate = token[start:end]

    output: list[str] = []
    for index, character in enumerate(candidate):
        if not _is_punctuation(character):
            output.append(character)
            continue
        left = candidate[index - 1] if index > 0 else ""
        right = candidate[index + 1] if index + 1 < len(candidate) else ""
        if _is_latin_alnum(left) and _is_latin_alnum(right) and character in "'’_-":
            output.append(character)
            continue
        if left.isdigit() and right.isdigit() and character in "./:-":
            output.append(character)
            continue
        removed_count += 1
    return "".join(output), removed_count


def _remove_line_punctuation(line: str) -> tuple[str, int]:
    protected: list[str] = []
    removed_count = 0

    def protect(match: re.Match[str]) -> str:
        nonlocal removed_count
        token = match.group(0)
        start = 0
        end = len(token)
        while start < end and _is_punctuation(token[start]):
            start += 1
        while end > start and (_is_punctuation(token[end - 1]) or token[end - 1] in ",.;!?"):
            end -= 1
        removed_count += start + len(token) - end
        protected.append(token[start:end])
        return f"\ue000{len(protected) - 1}\ue001"

    hidden_line = _TECHNICAL_SPAN_RE.sub(protect, line)
    tokens: list[str] = []
    for raw_token in hidden_line.split():
        token, count = _remove_token_punctuation(raw_token)
        removed_count += count
        if token:
            tokens.append(token)
    visible_line = _PROTECTED_TOKEN_RE.sub(
        lambda match: protected[int(match.group(1))], " ".join(tokens)
    )
    return visible_line, removed_count


def remove_subtitle_punctuation(text: str) -> PunctuationRemovalResult:
    """Remove body punctuation locally without changing line-break structure.

    The operation is explicit and offline. Multiple spaces are collapsed only
    within each line; newline structure is retained for the following subtitle
    segmentation stage. The original transcription and translations are untouched.
    """
    cleaned_lines: list[str] = []
    removed_count = 0
    for line in text.split("\n"):
        cleaned_line, count = _remove_line_punctuation(line)
        removed_count += count
        cleaned_lines.append(cleaned_line)
    return PunctuationRemovalResult("\n".join(cleaned_lines).strip(), removed_count)
