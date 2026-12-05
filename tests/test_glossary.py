from lyrasub.glossary import (
    apply_glossary_to_anchors,
    apply_text_glossary,
    glossary_prompt_entries,
    is_simplified_chinese_target,
    join_anchor_text,
    pinyin_suggestion,
    validate_glossary_terms,
    validate_translation_glossary,
)
from lyrasub.models import Anchor, GlossaryTerm, SubtitleEntry, SubtitleProject


def _term(
    canonical: str,
    variants: list[str] | None = None,
    category: str = "人名",
    translation: str = "",
    fixed: bool = False,
    language: str = "English（英语）",
) -> GlossaryTerm:
    return GlossaryTerm(
        canonical=canonical,
        variants=variants or [],
        category=category,
        translations={language: translation} if translation else {},
        fixed_languages=[language] if translation and fixed else [],
    )


def test_text_glossary_replaces_variants_and_protects_canonical() -> None:
    terms = [_term("海舟", ["海州", "海洲"])]
    result = apply_text_glossary("海州是海舟的父亲，海洲也在。", terms)
    assert result.text == "海舟是海舟的父亲，海舟也在。"
    assert result.replacement_count == 2
    assert result.counts_by_pair() == {("海州", "海舟"): 1, ("海洲", "海舟"): 1}


def test_latin_matching_is_case_insensitive_and_respects_word_boundaries() -> None:
    terms = [_term("John", ["Jon"])]
    assert apply_text_glossary("JON met jon.", terms).text == "John met John."
    assert apply_text_glossary("Johnson stays Johnson.", terms).text == "Johnson stays Johnson."
    assert apply_text_glossary("Jon's book", terms).text == "John's book"


def test_anchor_replacement_preserves_cjk_timing_and_state() -> None:
    anchors = [
        Anchor(text=character, start_ms=index * 100, end_ms=(index + 1) * 100)
        for index, character in enumerate("海州市")
    ]
    terms = [_term("海舟", ["海州"])]
    replaced, application = apply_glossary_to_anchors(anchors, terms)
    assert application.text == "海舟市"
    assert join_anchor_text(replaced) == "海舟市"
    assert [(anchor.start_ms, anchor.end_ms) for anchor in replaced] == [
        (0, 100),
        (100, 200),
        (200, 300),
    ]
    assert all(anchor.state.value == "inherited" for anchor in replaced)


def test_anchor_replacement_handles_latin_word_without_changing_time() -> None:
    anchors = [
        Anchor(text="Hello", start_ms=0, end_ms=300),
        Anchor(text="Jon", start_ms=300, end_ms=600),
    ]
    terms = [_term("John", ["Jon"])]
    replaced, application = apply_glossary_to_anchors(anchors, terms)
    assert application.text == "Hello John"
    assert [(anchor.text, anchor.start_ms, anchor.end_ms) for anchor in replaced] == [
        ("Hello", 0, 300),
        ("John", 300, 600),
    ]


def test_glossary_validation_reports_duplicates_and_invalid_variants() -> None:
    terms = [
        _term("海舟", ["海州"]),
        _term("海舟", ["海舟"]),
    ]
    errors = validate_glossary_terms(terms)
    assert any("重复" in error for error in errors)
    assert any("不能与标准写法相同" in error for error in errors)
    assert validate_glossary_terms([_term("", ["误写"])]) == []


def test_pinyin_suggestion_for_chinese_names() -> None:
    assert pinyin_suggestion("石头") == "ShiTou"
    assert pinyin_suggestion("海舟") == "HaiZhou"
    assert pinyin_suggestion("Anna") == "Anna"
    assert pinyin_suggestion("") == ""


def test_prompt_entries_cover_mark_suggest_and_fixed_modes() -> None:
    terms = [
        _term("石头", category="人名"),
        _term("海舟", ["海州"], translation="Hai Zhou", fixed=False),
        _term("LyraSub", ["LiraSub"], category="专名", translation="LyraSub", fixed=True),
    ]
    entries = glossary_prompt_entries(terms, "English（英语）")
    assert [entry["term"] for entry in entries] == ["石头", "海舟", "LyraSub"]
    assert entries[0]["mode"] == "mark_only"
    assert entries[0]["suggested_translation"] == ""
    assert entries[1]["mode"] == "suggest"
    assert entries[2]["mode"] == "fixed"


def test_fixed_translation_requires_exact_rendering_but_suggested_allows_spacing() -> None:
    entries = [
        SubtitleEntry(text="石头来了", translation_text="Shi Tou is here"),
        SubtitleEntry(text="海舟来了", translation_text="HaiZhou is here"),
    ]
    terms = [
        _term("石头", translation="ShiTou", fixed=True),
        _term("海舟", translation="Hai Zhou", fixed=False),
    ]
    issues = validate_translation_glossary(entries, terms, "English（英语）")
    assert len(issues) == 1
    assert issues[0].term == "石头"
    assert issues[0].mode == "fixed"


def test_simplified_chinese_target_detection() -> None:
    assert is_simplified_chinese_target("简体中文（Simplified Chinese）")
    assert not is_simplified_chinese_target("繁體中文（繁体中文）")
    assert not is_simplified_chinese_target("English（英语）")


def test_project_glossary_round_trip_and_old_project_compatibility() -> None:
    term = _term(
        "石头",
        ["石頭"],
        category="人名",
        translation="ShiTou",
        fixed=True,
    )
    project = SubtitleProject(glossary=[term])
    payload = project.to_dict()
    assert payload["schema_version"] == 7
    restored = SubtitleProject.from_dict(payload)
    assert restored.glossary[0].canonical == "石头"
    assert restored.glossary[0].variants == ["石頭"]
    assert restored.glossary[0].translation_for("English（英语）") == "ShiTou"
    assert restored.glossary[0].is_fixed_for("English（英语）")

    legacy = SubtitleProject.from_dict({"schema_version": 6, "title": "旧工程"})
    assert legacy.glossary == []
    assert legacy.settings.auto_apply_glossary is True


def test_anchor_replacement_does_not_mutate_input_anchors() -> None:
    anchor = Anchor(text="Hi Jon!", start_ms=0, end_ms=500)
    replaced, application = apply_glossary_to_anchors([anchor], [_term("John", ["Jon"])])
    assert anchor.text == "Hi Jon!"
    assert application.text == "Hi John!"
    assert replaced[0].text == "Hi John!"
