"""User-defined proper-noun glossary and translation-term handling.

The glossary has three levels of translation intent:

* ``mark_only``: the term is only marked as a person/place/proper name, so the
  translation model must transliterate it instead of translating its meaning.
* ``suggest``: the user supplied a preferred rendering that may be adjusted for
  the target language's casing or spacing conventions.
* ``fixed``: the user supplied a rendering that must be used verbatim.

The same glossary drives post-recognition correction and translation prompts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any

from .anchor_mapping import is_audible, is_cjk
from .models import Anchor, AnchorState, GlossaryTerm, SubtitleEntry

_MAX_TERM_LENGTH = 40
_MAX_VARIANT_LENGTH = 40
_ASCII_ALNUM_RE = re.compile(r"[A-Za-z0-9]")


@dataclass(slots=True)
class GlossaryMatch:
    """One replacement found in a piece of text."""

    term_id: str
    canonical: str
    matched: str
    start: int
    end: int
    category: str = "专名"


@dataclass(slots=True)
class GlossaryApplication:
    text: str
    matches: list[GlossaryMatch] = field(default_factory=list)

    @property
    def replacement_count(self) -> int:
        return len(self.matches)

    def counts_by_pair(self) -> dict[tuple[str, str], int]:
        counts: dict[tuple[str, str], int] = {}
        for match in self.matches:
            key = (match.matched, match.canonical)
            counts[key] = counts.get(key, 0) + 1
        return counts


@dataclass(slots=True)
class GlossaryTranslationIssue:
    """A translated entry that does not contain an expected term rendering."""

    entry_id: str
    entry_index: int
    term: str
    expected: str
    mode: str
    actual: str


def _is_ascii_alnum(character: str) -> bool:
    return bool(_ASCII_ALNUM_RE.fullmatch(character))


def _boundary_ok(text: str, start: int, end: int, matched: str) -> bool:
    if not matched:
        return False
    if _is_ascii_alnum(matched[0]) and start > 0 and _is_ascii_alnum(text[start - 1]):
        return False
    if _is_ascii_alnum(matched[-1]) and end < len(text) and _is_ascii_alnum(text[end]):
        return False
    return True


def _candidates(terms: list[GlossaryTerm]) -> list[tuple[str, GlossaryTerm, bool]]:
    """Return canonical and variant candidates, longest first.

    Canonical forms are tried before variants of the same length so that a
    canonical occurrence protects its characters from being partially replaced.
    """
    candidates: list[tuple[str, GlossaryTerm, bool]] = []
    for term in terms:
        if not term.enabled:
            continue
        canonical = term.canonical.strip()
        if not canonical:
            continue
        candidates.append((canonical, term, False))
        seen = {canonical.casefold()}
        for variant in term.variants:
            cleaned = variant.strip()
            if not cleaned or cleaned.casefold() in seen:
                continue
            seen.add(cleaned.casefold())
            candidates.append((cleaned, term, True))
    candidates.sort(key=lambda item: (-len(item[0]), item[2]))
    return candidates


def find_glossary_matches(text: str, terms: list[GlossaryTerm]) -> list[GlossaryMatch]:
    """Find non-overlapping variant occurrences, longest match first."""
    if not text:
        return []
    candidates = _candidates(terms)
    if not candidates:
        return []
    matches: list[GlossaryMatch] = []
    position = 0
    while position < len(text):
        for candidate, term, is_variant in candidates:
            end = position + len(candidate)
            if end > len(text):
                continue
            if text[position:end].casefold() != candidate.casefold():
                continue
            if not _boundary_ok(text, position, end, candidate):
                continue
            if is_variant:
                matches.append(
                    GlossaryMatch(
                        term_id=term.id,
                        canonical=term.canonical.strip(),
                        matched=text[position:end],
                        start=position,
                        end=end,
                        category=term.category,
                    )
                )
            position = end
            break
        else:
            position += 1
    return matches


def apply_text_glossary(text: str, terms: list[GlossaryTerm]) -> GlossaryApplication:
    """Replace known misrecognitions in plain text while preserving everything else."""
    matches = find_glossary_matches(text, terms)
    if not matches:
        return GlossaryApplication(text)
    parts: list[str] = []
    cursor = 0
    for match in matches:
        parts.append(text[cursor : match.start])
        parts.append(match.canonical)
        cursor = match.end
    parts.append(text[cursor:])
    return GlossaryApplication("".join(parts), matches)


def _needs_space(previous: str, current: str) -> bool:
    return previous.isascii() and previous.isalnum() and current.isascii() and current.isalnum()


def join_anchor_text(anchors: list[Anchor]) -> str:
    """Join anchor texts using the same spacing rule as the transcription layer."""
    output = ""
    for anchor in anchors:
        text = anchor.text
        if not text:
            continue
        if not output:
            output = text
        elif _needs_space(output[-1], text[0]):
            output += f" {text}"
        else:
            output += text
    return output.strip()


def _anchor_spans(anchors: list[Anchor]) -> tuple[str, list[tuple[int, int, int]]]:
    """Return joined text and ``(anchor_index, start, end)`` spans for visible anchors."""
    output = ""
    spans: list[tuple[int, int, int]] = []
    for index, anchor in enumerate(anchors):
        text = anchor.text
        if not text:
            continue
        if output and _needs_space(output[-1], text[0]):
            output += " "
        start = len(output)
        output += text
        spans.append((index, start, len(output)))
    return output, spans


def _timed_span(anchors: list[Anchor]) -> tuple[int | None, int | None, str | None, float | None]:
    timed = [
        anchor for anchor in anchors if anchor.start_ms is not None and anchor.end_ms is not None
    ]
    if not timed:
        return None, None, None, None
    source_id = next(
        (anchor.source_segment_id for anchor in anchors if anchor.source_segment_id), None
    )
    confidence_values = [anchor.confidence for anchor in anchors if anchor.confidence is not None]
    confidence = min(confidence_values) if confidence_values else None
    return timed[0].start_ms, timed[-1].end_ms, source_id, confidence


def _split_term_anchors(
    text: str,
    start_ms: int | None,
    end_ms: int | None,
    source_segment_id: str | None,
    confidence: float | None,
) -> list[Anchor]:
    """Create clean anchors for a replacement term over the original time span."""
    compact = text.strip()
    if not compact:
        return []
    use_characters = any(is_cjk(character) for character in compact)
    units = list(compact) if use_characters else [compact]
    audible_indexes = [index for index, unit in enumerate(units) if is_audible(unit)]
    state = (
        AnchorState.INHERITED
        if start_ms is not None and end_ms is not None
        else AnchorState.UNANCHORED
    )
    span = max(0, (end_ms or 0) - (start_ms or 0))
    audible_order = {index: order for order, index in enumerate(audible_indexes)}
    anchors: list[Anchor] = []
    for index, unit in enumerate(units):
        if index not in audible_order or start_ms is None or end_ms is None:
            anchors.append(
                Anchor(
                    text=unit,
                    state=state,
                    source_segment_id=source_segment_id,
                    confidence=confidence,
                )
            )
            continue
        order = audible_order[index]
        count = len(audible_indexes)
        unit_start = start_ms + round(span * order / count)
        unit_end = start_ms + round(span * (order + 1) / count)
        anchors.append(
            Anchor(
                text=unit,
                start_ms=unit_start,
                end_ms=max(unit_start, unit_end),
                state=state,
                source_segment_id=source_segment_id,
                confidence=confidence,
            )
        )
    return anchors


def apply_glossary_to_anchors(
    anchors: list[Anchor], terms: list[GlossaryTerm]
) -> tuple[list[Anchor], GlossaryApplication]:
    """Replace misrecognitions across anchors while keeping their time span.

    A match that covers whole anchors replaces those anchors with newly generated
    anchors over the same time span.  A match inside one anchor only edits that
    anchor's text, which keeps timing untouched.  Callers should avoid this
    operation after subtitle entries reference the original anchor IDs; the main
    window uses a text-only path in that case.
    """
    text, spans = _anchor_spans(anchors)
    matches = find_glossary_matches(text, terms)
    if not matches:
        return anchors, GlossaryApplication(text)

    working = list(anchors)
    for match in sorted(matches, key=lambda item: item.start, reverse=True):
        covered = [
            (anchor_index, span_start, span_end)
            for anchor_index, span_start, span_end in spans
            if span_start < match.end and span_end > match.start
        ]
        if not covered:
            continue
        first_index, first_start, _ = covered[0]
        last_index, _, last_end = covered[-1]
        if match.start == first_start and match.end == last_end:
            start_ms, end_ms, source_id, confidence = _timed_span(
                working[first_index : last_index + 1]
            )
            replacement = _split_term_anchors(
                match.canonical, start_ms, end_ms, source_id, confidence
            )
            working[first_index : last_index + 1] = replacement
            continue
        if first_index == last_index:
            anchor = working[first_index]
            local_start = match.start - first_start
            local_end = match.end - first_start
            working[first_index] = replace(
                anchor,
                text=anchor.text[:local_start] + match.canonical + anchor.text[local_end:],
            )
    return working, GlossaryApplication(join_anchor_text(working), matches)


def validate_glossary_terms(terms: list[GlossaryTerm]) -> list[str]:
    """Return user-facing validation errors; empty rows are ignored."""
    errors: list[str] = []
    seen: dict[str, int] = {}
    for row, term in enumerate(terms, start=1):
        canonical = term.canonical.strip()
        if not canonical:
            continue
        if len(canonical) > _MAX_TERM_LENGTH:
            errors.append(f"第 {row} 行标准写法过长（最多 {_MAX_TERM_LENGTH} 字）。")
        key = canonical.casefold()
        if key in seen:
            errors.append(f"标准写法“{canonical}”与第 {seen[key]} 行重复。")
        else:
            seen[key] = row
        for variant in term.variants:
            cleaned = variant.strip()
            if not cleaned:
                continue
            if cleaned.casefold() == key:
                errors.append(f"“{canonical}”的误识别写法不能与标准写法相同。")
            if len(cleaned) > _MAX_VARIANT_LENGTH:
                errors.append(f"“{canonical}”的误识别写法“{cleaned}”过长。")
    return errors


def pinyin_suggestion(text: str) -> str:
    """Return a capitalized, toneless pinyin suggestion for Chinese names."""
    stripped = text.strip()
    if not stripped or not any(is_cjk(character) for character in stripped):
        return stripped
    try:
        from pypinyin import Style, lazy_pinyin
    except ImportError:  # pragma: no cover - dependency is declared in pyproject
        return ""
    parts = lazy_pinyin(stripped, style=Style.NORMAL)
    return "".join(part.capitalize() for part in parts if part)


def glossary_prompt_entries(
    terms: list[GlossaryTerm], target_language: str
) -> list[dict[str, Any]]:
    """Describe glossary terms for the translation model.

    Terms without a rendering are still included for person/place/proper-name
    categories so the model knows to transliterate rather than translate meaning.
    """
    entries: list[dict[str, Any]] = []
    for term in terms:
        if not term.enabled or not term.canonical.strip():
            continue
        translation = term.translation_for(target_language)
        if not translation and term.category == "其他":
            continue
        if translation:
            mode = "fixed" if term.is_fixed_for(target_language) else "suggest"
        else:
            mode = "mark_only"
        entries.append(
            {
                "term": term.canonical.strip(),
                "aliases": [item for item in term.variants if item.strip()],
                "category": term.category,
                "suggested_translation": translation,
                "mode": mode,
                "note": term.note,
            }
        )
    return entries


def translation_glossary_rules(target_language: str) -> list[str]:
    """Return prompt rules that explain how the glossary must be applied."""
    rules = [
        "glossary 中的术语出现在原文时，必须按 category 与 mode 处理，不得遗漏。",
        "mode=fixed：必须原样使用 suggested_translation，不得改写大小写、空格或标点。",
        "mode=suggest：优先使用 suggested_translation；可按目标语言的大小写和空格习惯微调，但不得意译。",
        "mode=mark_only：该词只是专名标记，必须按目标语言的音译规则处理，禁止按字面意思翻译。",
    ]
    if "中文" in target_language or "Chinese" in target_language:
        rules.append(
            "目标语言是中文时，mark_only 专名应使用该语言中通行的中文音译写法；"
            "已有约定译名时从约定。"
        )
    return rules


def _normalize_for_term_check(text: str) -> str:
    return "".join(text.casefold().split())


def term_occurs_in_text(text: str, term: GlossaryTerm) -> bool:
    """Return whether the canonical form or any variant occurs in ``text``."""
    for candidate in [term.canonical, *term.variants]:
        cleaned = candidate.strip()
        if not cleaned:
            continue
        folded = text.casefold()
        needle = cleaned.casefold()
        start = 0
        while True:
            index = folded.find(needle, start)
            if index < 0:
                break
            if _boundary_ok(text, index, index + len(cleaned), cleaned):
                return True
            start = index + 1
    return False


def validate_translation_glossary(
    entries: list[SubtitleEntry], terms: list[GlossaryTerm], target_language: str
) -> list[GlossaryTranslationIssue]:
    """List translations that do not contain a user-supplied rendering.

    Only terms with a rendering are checked; mark-only terms have no reliable
    automatic signal and rely on the prompt.
    """
    issues: list[GlossaryTranslationIssue] = []
    for index, entry in enumerate(entries, start=1):
        source = entry.text
        translated = entry.translation_text
        if not source.strip() or not translated.strip():
            continue
        for term in terms:
            if not term.enabled:
                continue
            expected = term.translation_for(target_language)
            if not expected:
                continue
            if not term_occurs_in_text(source, term):
                continue
            fixed = term.is_fixed_for(target_language)
            if fixed:
                if expected in translated:
                    continue
            elif _normalize_for_term_check(expected) in _normalize_for_term_check(translated):
                continue
            issues.append(
                GlossaryTranslationIssue(
                    entry_id=entry.id,
                    entry_index=index,
                    term=term.canonical,
                    expected=expected,
                    mode="fixed" if fixed else "suggest",
                    actual=translated,
                )
            )
    return issues


def is_simplified_chinese_target(language: str) -> bool:
    return "简体" in language or "Simplified" in language
