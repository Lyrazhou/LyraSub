from lyrasub.text_normalization import remove_subtitle_punctuation


def test_local_punctuation_removal_covers_chinese_english_and_unicode_punctuation() -> None:
    result = remove_subtitle_punctuation("你好，世界！今天……“天气”很好。\nHello, world! 【备用】？")

    assert result.text == "你好世界今天天气很好\nHello world 备用"
    assert result.removed_count > 0


def test_local_punctuation_removal_preserves_technical_tokens_and_word_internal_marks() -> None:
    source = (
        "网址：https://example.com/a?x=1&y=2，邮箱：a.b+tag@example.com；"
        "版本 v2.0.1，日期 2026-12-19，时间 16:30:05，数值 3.14。"
        "Hello, it's John’s Jean-Paul name; keep snake_case!"
    )
    result = remove_subtitle_punctuation(source)

    assert "https://example.com/a?x=1&y=2" in result.text
    assert "a.b+tag@example.com" in result.text
    assert "v2.0.1" in result.text
    assert "2026-12-19" in result.text
    assert "16:30:05" in result.text
    assert "3.14" in result.text
    assert "it's" in result.text
    assert "John’s" in result.text
    assert "Jean-Paul" in result.text
    assert "snake_case" in result.text
    assert "，" not in result.text
    assert "；" not in result.text
    assert "。" not in result.text


def test_local_punctuation_removal_keeps_line_breaks_and_collapses_extra_spaces() -> None:
    result = remove_subtitle_punctuation("  第一行，，\n\n  第二行！  ")

    assert result.text == "第一行\n\n第二行"


def test_local_punctuation_removal_strips_sentence_marks_at_technical_token_edges() -> None:
    result = remove_subtitle_punctuation(
        'Visit "https://example.com/a?x=1&y=2", email "a.b+tag@example.com"; done.'
    )

    assert result.text == "Visit https://example.com/a?x=1&y=2 email a.b+tag@example.com done"
    assert result.removed_count > 0


def test_local_punctuation_removal_does_not_preserve_cjk_clause_marks() -> None:
    result = remove_subtitle_punctuation("甲-乙～丙·丁～")

    assert result.text == "甲乙丙丁"
    assert result.removed_count == 4


def test_local_punctuation_removal_reports_clean_text_without_changes() -> None:
    result = remove_subtitle_punctuation("没有标点 3.14 和 https://example.com")

    assert result.text == "没有标点 3.14 和 https://example.com"
    assert result.removed_count == 0
    assert remove_subtitle_punctuation("").text == ""
    assert remove_subtitle_punctuation("……？！").text == ""
