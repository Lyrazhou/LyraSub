import math
import os
import time
import wave
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication

from lyrasub.main_window import MainWindow
from lyrasub.models import SourceAudio, SubtitleEntry
from lyrasub.timeline_ui import (
    TimelineView,
    WaveformProvider,
    compute_waveform,
    load_waveform_cache,
    save_waveform_cache,
)


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _write_wav(path: Path, seconds: float = 1.0, sample_rate: int = 8_000) -> Path:
    frames = bytearray()
    for index in range(int(sample_rate * seconds)):
        if index < sample_rate * seconds / 2:
            value = int(12_000 * math.sin(2 * math.pi * 440 * index / sample_rate))
        else:
            value = 0
        frames.extend(int(value).to_bytes(2, "little", signed=True))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(bytes(frames))
    return path


def _timeline(entry: SubtitleEntry, duration_ms: int = 10_000) -> TimelineView:
    app = _app()
    view = TimelineView()
    view.resize(900, 320)
    view.set_duration(duration_ms)
    view.set_entries([entry])
    view.show()
    app.processEvents()
    return view


def _send_wheel(
    view: TimelineView,
    position: QPointF,
    delta: int,
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    event = QWheelEvent(
        position,
        QPointF(view.mapToGlobal(position.toPoint())),
        QPoint(0, 0),
        QPoint(0, delta),
        Qt.MouseButton.NoButton,
        modifiers,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    view.wheelEvent(event)


def test_compute_waveform_and_sidecar_cache_round_trip(tmp_path: Path) -> None:
    media = _write_wav(tmp_path / "tone.wav")
    data = compute_waveform(media)
    assert data.duration_ms >= 900
    assert data.bucket_count >= 190
    assert max(data.peaks) > 20
    assert min(data.peaks[-20:]) == 0

    cache_path = save_waveform_cache(media, data)
    assert cache_path is not None
    assert cache_path.name.endswith(".wav.lyrasub.waveform")
    loaded = load_waveform_cache(media)
    assert loaded is not None
    assert loaded.peaks == data.peaks
    assert loaded.duration_ms == data.duration_ms

    future = time.time() + 10
    os.utime(media, (future, future))
    assert load_waveform_cache(media) is None


def test_waveform_missing_or_audio_less_media_reports_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        compute_waveform(tmp_path / "missing.wav")
    text_file = tmp_path / "not-audio.mp4"
    text_file.write_text("not media", encoding="utf-8")
    with pytest.raises(ValueError):
        compute_waveform(text_file)


def test_timeline_time_mapping_zoom_and_follow_state() -> None:
    _app()
    entry = SubtitleEntry(text="测试", start_ms=1_000, end_ms=2_000)
    view = _timeline(entry)
    try:
        assert view.ms_to_x(0) == view.GUTTER_WIDTH
        assert view.ms_to_x(1_000) == view.GUTTER_WIDTH + 100
        assert view.x_to_ms(view.GUTTER_WIDTH + 100) == 1_000
        assert view.x_to_ms(0) == 0

        selected = QSignalSpy(view.entry_selected)
        view.select_entry(0, emit=True)
        assert selected.count() == 1
        assert view.selected_index == 0

        positions = QSignalSpy(view.position_changed)
        view.set_position(1_500)
        assert positions.count() == 1
        assert positions.at(0)[0] == 1_500

        old_scale = view.pixels_per_second
        view.zoom_in()
        assert view.pixels_per_second > old_scale
        view.zoom_out()
        assert abs(view.pixels_per_second - old_scale) < 0.01

        view.set_duration(100_000)
        follow = QSignalSpy(view.follow_playback_changed)
        view._scroll_to(10_000, user=True)
        assert view.scroll_ms == 10_000
        assert follow.count() == 1
        assert follow.at(0)[0] is False
    finally:
        view.close()


def test_timeline_wheel_zooms_at_pointer_and_shift_wheel_pans() -> None:
    _app()
    view = _timeline(SubtitleEntry(text="滚轮", start_ms=1_000, end_ms=4_000))
    try:
        anchor_x = view.GUTTER_WIDTH + 400
        anchor_ms = view.x_to_ms(anchor_x)
        old_scale = view.pixels_per_second
        _send_wheel(view, QPointF(anchor_x, 150), 120)
        assert view.pixels_per_second > old_scale
        assert abs(view.x_to_ms(anchor_x) - anchor_ms) <= 2

        view.fit_duration()
        view.zoom_in()
        view._scroll_to(0)
        _send_wheel(view, QPointF(anchor_x, 150), -120, Qt.KeyboardModifier.ShiftModifier)
        assert view.scroll_ms > 0

        old_scale = view.pixels_per_second
        _send_wheel(view, QPointF(anchor_x, 150), 120, Qt.KeyboardModifier.ControlModifier)
        assert view.pixels_per_second > old_scale
    finally:
        view.close()


def test_timeline_hover_card_shows_full_text_and_hides_when_leaving() -> None:
    app = _app()
    original = "这是一个很长的原文，用于确认悬浮卡片会显示完整内容而不是省略号。"
    translation = "This is a long translation shown in full inside the hover card."
    view = _timeline(
        SubtitleEntry(
            text=original,
            translation_text=translation,
            start_ms=1_000,
            end_ms=5_000,
        )
    )
    try:
        rect = view._block_rect(0)
        assert rect is not None
        position = QPoint(int(rect.center().x()), int(rect.center().y()))
        QTest.mouseMove(view, position)
        app.processEvents()
        assert view._hover_index == 0
        assert view._hover_pos is not None
        card = view._hover_card_rect()
        assert card is not None
        assert card.width() <= 460
        assert card.left() >= 8
        assert card.right() <= view.width() - 8
        texts = [text for _font, _color, text in view._hover_card_blocks(0)]
        assert "第 1 条" in texts[0]
        assert original in texts
        assert translation in texts
        assert not view.grab().isNull()

        QTest.mouseMove(view, QPoint(10, 10))
        app.processEvents()
        assert view._hover_index == -1
        assert view._hover_pos is None
        assert view._hover_card_rect() is None
    finally:
        view.close()


def test_timeline_drag_moves_and_trims_and_respects_validation() -> None:
    _app()
    entry = SubtitleEntry(text="拖动", start_ms=1_000, end_ms=2_000)
    view = _timeline(entry)
    commits: list[tuple[int, int, int]] = []
    view.set_timing_fence_provider(lambda _row: (0, 10_000, None, None))
    view.set_timing_validate_handler(lambda _row, _start, _end: None)
    view.set_timing_commit_handler(
        lambda row, start, end: commits.append((row, start, end)) is None
    )
    try:
        rect = view._block_rect(0)
        assert rect is not None
        center = QPoint(int(rect.center().x()), int(rect.center().y()))
        QTest.mousePress(view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, center)
        QTest.mouseMove(view, QPoint(center.x() + 100, center.y()))
        QTest.mouseRelease(
            view,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            QPoint(center.x() + 100, center.y()),
        )
        assert commits[-1] == (0, 2_000, 3_000)

        entry.manual_start_ms = 2_000
        entry.manual_end_ms = 3_000
        view.set_entries([entry])
        rect = view._block_rect(0)
        assert rect is not None
        right = QPoint(int(rect.right()) - 1, int(rect.center().y()))
        QTest.mousePress(view, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, right)
        QTest.mouseMove(view, QPoint(right.x() - 50, right.y()))
        QTest.mouseRelease(
            view,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            QPoint(right.x() - 50, right.y()),
        )
        assert commits[-1] == (0, 2_000, 2_500)
    finally:
        view.close()

    rejected = _timeline(SubtitleEntry(text="拒绝", start_ms=1_000, end_ms=2_000))
    rejected_commits: list[tuple[int, int, int]] = []
    rejected.set_timing_fence_provider(lambda _row: (0, 10_000, None, None))
    rejected.set_timing_validate_handler(lambda _row, _start, _end: "测试围栏错误")
    rejected.set_timing_commit_handler(
        lambda row, start, end: rejected_commits.append((row, start, end)) or True
    )
    try:
        rect = rejected._block_rect(0)
        assert rect is not None
        center = QPoint(int(rect.center().x()), int(rect.center().y()))
        QTest.mousePress(
            rejected, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, center
        )
        QTest.mouseMove(rejected, QPoint(center.x() + 100, center.y()))
        QTest.mouseRelease(
            rejected,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            QPoint(center.x() + 100, center.y()),
        )
        assert rejected_commits == []
        assert rejected._drag is None
    finally:
        rejected.close()


def test_waveform_provider_loads_in_background(tmp_path: Path) -> None:
    app = _app()
    media = _write_wav(tmp_path / "background.wav", seconds=0.4)
    provider = WaveformProvider()
    ready = QSignalSpy(provider.ready)
    failed = QSignalSpy(provider.failed)
    provider.load(media)
    deadline = time.monotonic() + 3.0
    while ready.count() == 0 and failed.count() == 0 and time.monotonic() < deadline:
        time.sleep(0.02)
        app.processEvents()
    try:
        assert ready.count() == 1, [failed.at(i)[0] for i in range(failed.count())]
        data = ready.at(0)[0]
        assert data.bucket_count > 0
    finally:
        provider.shutdown()


def test_main_window_review_views_and_timeline_undo() -> None:
    app = _app()
    window = MainWindow()
    window.project.source = SourceAudio(path="", duration_ms=10_000)
    window.project.entries = [
        SubtitleEntry(text="第一条", start_ms=1_000, end_ms=2_000),
        SubtitleEntry(text="第二条", start_ms=3_000, end_ms=4_000),
    ]
    window._refresh_all()
    window.show()
    window.nav.setCurrentRow(4)
    app.processEvents()
    try:
        window.review_view_mode.setCurrentIndex(0)
        app.processEvents()
        assert window.review_table.isVisible()
        assert not window.timeline_panel.isVisible()

        window.review_view_mode.setCurrentIndex(1)
        app.processEvents()
        assert not window.review_table.isVisible()
        assert window.timeline_panel.isVisible()

        window._on_timeline_entry_selected(1)
        assert window.review_table.currentRow() == 1
        assert window.timeline_view.selected_index == 1

        entry = window.project.entries[0]
        assert window._commit_timeline_timing(0, 500, 1_500) is True
        assert entry.manual_start_ms == 500
        assert entry.manual_end_ms == 1_500
        assert window.timeline_undo_stack.canUndo()

        window.timeline_undo_stack.undo()
        assert entry.manual_start_ms == 1_000
        assert entry.manual_end_ms == 2_000
        window.timeline_undo_stack.redo()
        assert entry.manual_start_ms == 500

        window.review_view_mode.setCurrentIndex(2)
        app.processEvents()
        assert window.review_table.isVisible()
        assert window.timeline_panel.isVisible()
    finally:
        window._project_dirty = False
        window.close()


def test_main_window_timeline_drag_commits_and_undoes() -> None:
    app = _app()
    window = MainWindow()
    window.project.source = SourceAudio(path="", duration_ms=10_000)
    window.project.entries = [
        SubtitleEntry(text="拖动第一条", start_ms=1_000, end_ms=2_000),
        SubtitleEntry(text="第二条", start_ms=3_000, end_ms=4_000),
    ]
    window._refresh_all()
    window.show()
    window.nav.setCurrentRow(4)
    window.review_view_mode.setCurrentIndex(1)
    app.processEvents()
    try:
        rect = window.timeline_view._block_rect(0)
        assert rect is not None
        center = QPoint(int(rect.center().x()), int(rect.center().y()))
        QTest.mousePress(
            window.timeline_view,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            center,
        )
        QTest.mouseMove(window.timeline_view, QPoint(center.x() + 100, center.y()))
        QTest.mouseRelease(
            window.timeline_view,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            QPoint(center.x() + 100, center.y()),
        )
        entry = window.project.entries[0]
        assert (entry.manual_start_ms, entry.manual_end_ms) == (2_000, 3_000)
        assert window.review_table.item(0, 3).text() == "00:00:02.000"
        assert window.timeline_undo_stack.canUndo()
        window.timeline_undo_stack.undo()
        assert (entry.manual_start_ms, entry.manual_end_ms) == (1_000, 2_000)
    finally:
        window._project_dirty = False
        window.close()
