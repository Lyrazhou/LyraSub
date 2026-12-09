"""Editable roll-style subtitle timeline for the LyraSub review page.

The widget is intentionally implemented with QPainter instead of QGraphicsView:
subtitle projects can be several hours long, and a single scene coordinate in
milliseconds would create an unnecessarily large and slow scene.  The view keeps
only a time window in memory and paints the visible entries.
"""

from __future__ import annotations

import base64
import hashlib
import json
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import av
import numpy as np
from PySide6.QtCore import QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QThread, Signal
from PySide6.QtGui import (
    QColor,
    QContextMenuEvent,
    QFont,
    QFontMetrics,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPolygonF,
    QUndoCommand,
    QUndoStack,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollBar,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .models import SubtitleEntry

WAVEFORM_BUCKET_MS = 5
WAVEFORM_SAMPLE_RATE = 8_000
CACHE_SUFFIX = ".lyrasub.waveform"
CACHE_VERSION = 1

COLOR_BACKGROUND = QColor("#0b121c")
COLOR_PANEL = QColor("#101b29")
COLOR_RULER = QColor("#142235")
COLOR_GRID = QColor("#263a52")
COLOR_TEXT = QColor("#e4eefb")
COLOR_MUTED = QColor("#8da3bf")
COLOR_PLAYHEAD = QColor("#f1bd57")
COLOR_WAVE = QColor("#4fb4d4")
COLOR_WAVE_DIM = QColor("#2b6378")
COLOR_BLOCK = QColor("#2b5f82")
COLOR_BLOCK_CONFIRMED = QColor("#2f6b55")
COLOR_BLOCK_TRANSLATION = QColor("#574878")
COLOR_BLOCK_SELECTED = QColor("#3c94bb")
COLOR_BLOCK_BORDER = QColor("#78d1ed")
COLOR_INVALID = QColor("#b34f5b")
COLOR_INVALID_BORDER = QColor("#ff9aa4")
COLOR_GUTTER = QColor(8, 17, 27, 190)


def format_timeline_time(milliseconds: int | None) -> str:
    """Format a media time for the ruler and status labels."""

    if milliseconds is None:
        return "—"
    value = max(0, int(milliseconds))
    hours, remainder = divmod(value, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def _clamp(value: float, lower: float, upper: float) -> float:
    if upper < lower:
        return lower
    return min(max(value, lower), upper)


@dataclass(slots=True)
class WaveformData:
    """Compact mono waveform peaks, one unsigned byte per time bucket."""

    peaks: bytes
    bucket_ms: int = WAVEFORM_BUCKET_MS
    sample_rate: int = WAVEFORM_SAMPLE_RATE
    duration_ms: int = 0
    source_path: str = ""

    @property
    def bucket_count(self) -> int:
        return len(self.peaks)


def _waveform_cache_path(media_path: Path) -> Path:
    return media_path.with_name(media_path.name + CACHE_SUFFIX)


def _fallback_waveform_cache_path(media_path: Path) -> Path:
    digest = hashlib.sha1(str(media_path.resolve()).encode("utf-8", errors="replace")).hexdigest()
    return Path(tempfile.gettempdir()) / f"lyrasub_waveform_{digest}.cache"


def _media_signature(media_path: Path) -> tuple[int, int]:
    stat = media_path.stat()
    return stat.st_size, stat.st_mtime_ns


def load_waveform_cache(
    media_path: str | Path, bucket_ms: int = WAVEFORM_BUCKET_MS
) -> WaveformData | None:
    """Load a cache only when it belongs to the current media file revision."""

    path = Path(media_path)
    try:
        size, mtime_ns = _media_signature(path)
    except OSError:
        return None
    for cache_path in (_waveform_cache_path(path), _fallback_waveform_cache_path(path)):
        try:
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
            if int(payload.get("version", 0)) != CACHE_VERSION:
                continue
            if int(payload.get("bucket_ms", 0)) != int(bucket_ms):
                continue
            if int(payload.get("sample_rate", 0)) != WAVEFORM_SAMPLE_RATE:
                continue
            if int(payload.get("media_size", -1)) != size:
                continue
            if int(payload.get("media_mtime_ns", -1)) != mtime_ns:
                continue
            peaks = base64.b64decode(str(payload.get("peaks_base64", "")), validate=True)
            if not peaks:
                continue
            return WaveformData(
                peaks=peaks,
                bucket_ms=int(payload.get("bucket_ms", bucket_ms)),
                sample_rate=int(payload.get("sample_rate", WAVEFORM_SAMPLE_RATE)),
                duration_ms=int(payload.get("duration_ms", 0)),
                source_path=str(payload.get("media_path", str(path))),
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
    return None


def save_waveform_cache(media_path: str | Path, data: WaveformData) -> Path | None:
    """Persist the waveform next to the media, falling back to the temp folder."""

    path = Path(media_path)
    try:
        size, mtime_ns = _media_signature(path)
    except OSError:
        return None
    payload = {
        "version": CACHE_VERSION,
        "media_path": str(path.resolve()),
        "media_size": size,
        "media_mtime_ns": mtime_ns,
        "bucket_ms": data.bucket_ms,
        "sample_rate": data.sample_rate,
        "duration_ms": data.duration_ms,
        "peaks_base64": base64.b64encode(data.peaks).decode("ascii"),
    }
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    for cache_path in (_waveform_cache_path(path), _fallback_waveform_cache_path(path)):
        try:
            cache_path.write_text(text, encoding="utf-8")
            return cache_path
        except OSError:
            continue
    return None


def compute_waveform(
    media_path: str | Path,
    bucket_ms: int = WAVEFORM_BUCKET_MS,
    sample_rate: int = WAVEFORM_SAMPLE_RATE,
    cancel_event: threading.Event | None = None,
) -> WaveformData:
    """Decode a media audio track into compact peak buckets.

    The decoder resamples to mono signed 16-bit PCM at 8 kHz.  A 5 ms bucket
    keeps about 1.4 MB of peaks for a two-hour film while remaining detailed
    enough for subtitle trimming.
    """

    path = Path(media_path)
    if not path.is_file():
        raise FileNotFoundError(f"媒体文件不存在：{path}")
    if bucket_ms <= 0:
        raise ValueError("波形分桶必须大于 0 ms。")
    if sample_rate <= 0:
        raise ValueError("波形采样率必须大于 0。")

    bucket_samples = max(1, int(sample_rate * bucket_ms / 1000))
    peaks = bytearray()
    bucket_peak = 0
    bucket_fill = 0
    total_samples = 0
    container = None
    try:
        container = av.open(str(path))
        if not container.streams.audio:
            raise ValueError("该媒体没有可解码的音频轨道。")
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="s16", layout="mono", rate=sample_rate)

        def consume_frame(frame: av.AudioFrame) -> None:
            nonlocal bucket_peak, bucket_fill, total_samples
            samples = frame.to_ndarray()
            if samples.ndim > 1:
                samples = samples.reshape(-1)
            if samples.dtype != np.int16:
                samples = samples.astype(np.int16)
            magnitudes = np.abs(samples.astype(np.int32))
            offset = 0
            while offset < len(magnitudes):
                take = min(bucket_samples - bucket_fill, len(magnitudes) - offset)
                if take <= 0:
                    break
                chunk_peak = int(magnitudes[offset : offset + take].max(initial=0))
                bucket_peak = max(bucket_peak, chunk_peak)
                bucket_fill += take
                total_samples += take
                offset += take
                if bucket_fill >= bucket_samples:
                    peaks.append(min(255, bucket_peak * 255 // 32768))
                    bucket_peak = 0
                    bucket_fill = 0

        for frame in container.decode(stream):
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("波形生成已取消。")
            for converted in resampler.resample(frame):
                consume_frame(converted)
        for converted in resampler.resample(None):
            consume_frame(converted)
        if bucket_fill:
            peaks.append(min(255, bucket_peak * 255 // 32768))
        if total_samples <= 0:
            raise ValueError("未能从该媒体解码出音频样本。")
        return WaveformData(
            peaks=bytes(peaks),
            bucket_ms=bucket_ms,
            sample_rate=sample_rate,
            duration_ms=int(total_samples * 1000 / sample_rate),
            source_path=str(path),
        )
    finally:
        if container is not None:
            container.close()


class _WaveformThread(QThread):
    ready = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        media_path: str,
        cancel_event: threading.Event,
        force: bool = False,
        bucket_ms: int = WAVEFORM_BUCKET_MS,
    ) -> None:
        super().__init__()
        self._media_path = media_path
        self._cancel_event = cancel_event
        self._force = force
        self._bucket_ms = bucket_ms

    def run(self) -> None:
        try:
            data = None if self._force else load_waveform_cache(self._media_path, self._bucket_ms)
            if data is None:
                data = compute_waveform(
                    self._media_path,
                    bucket_ms=self._bucket_ms,
                    cancel_event=self._cancel_event,
                )
                if self._cancel_event.is_set():
                    return
                save_waveform_cache(self._media_path, data)
            if not self._cancel_event.is_set():
                self.ready.emit(data)
        except InterruptedError:
            return
        except Exception as exc:  # noqa: BLE001 - worker errors must reach the UI
            if not self._cancel_event.is_set():
                self.failed.emit(str(exc))


class WaveformProvider(QObject):
    """Background waveform loader with cancellation and sidecar caching."""

    ready = Signal(object)
    failed = Signal(str)
    started = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._active: list[tuple[_WaveformThread, threading.Event]] = []
        self._token = 0
        self._current_media = ""

    def load(self, media_path: str | Path, *, force: bool = False) -> None:
        media = str(Path(media_path))
        if not media or not Path(media).is_file():
            self.failed.emit("尚未选择可用于波形生成的媒体文件。")
            return
        self._token += 1
        token = self._token
        self._current_media = media
        self._cancel_active()
        cancel_event = threading.Event()
        thread = _WaveformThread(media, cancel_event, force=force)
        thread.ready.connect(lambda data, value=token: self._deliver_ready(value, data))
        thread.failed.connect(lambda message, value=token: self._deliver_failed(value, message))
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(lambda: self._forget_thread(thread))
        self._active.append((thread, cancel_event))
        self.started.emit(media)
        thread.start()

    def shutdown(self, timeout_ms: int = 3_000) -> None:
        self._token += 1
        active = list(self._active)
        self._cancel_active()
        for thread, _cancel_event in active:
            thread.quit()
            thread.wait(timeout_ms)

    def _cancel_active(self) -> None:
        for thread, cancel_event in list(self._active):
            cancel_event.set()
            thread.quit()

    def _deliver_ready(self, token: int, data: object) -> None:
        if token == self._token and isinstance(data, WaveformData):
            self.ready.emit(data)

    def _deliver_failed(self, token: int, message: str) -> None:
        if token == self._token:
            self.failed.emit(message)

    def _forget_thread(self, thread: QThread) -> None:
        self._active = [item for item in self._active if item[0] is not thread]


@dataclass(slots=True)
class _DragState:
    index: int
    mode: str
    origin_x: float
    origin_start: int
    origin_end: int
    preview_start: int
    preview_end: int
    moved: bool = False
    error: str | None = None


class TimelineView(QWidget):
    """A horizontally scrolling, directly editable subtitle timeline."""

    seek_requested = Signal(int)
    entry_selected = Signal(int)
    entry_activated = Signal(int)
    entry_translation_activated = Signal(int)
    context_menu_requested = Signal(int, QPoint)
    follow_playback_changed = Signal(bool)
    status_message = Signal(str)
    position_changed = Signal(int)

    RULER_HEIGHT = 28
    SCROLLBAR_HEIGHT = 14
    GUTTER_WIDTH = 56
    WAVEFORM_HEIGHT = 82
    BLOCK_HEIGHT = 38
    TRANSLATION_HEIGHT = 30
    LANE_GAP = 5
    MIN_BLOCK_WIDTH = 4
    MIN_DURATION_MS = 20
    EDGE_GRAB_PX = 6

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("timelineView")
        self.setMinimumHeight(248)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self._entries: list[SubtitleEntry] = []
        self._selected_index = -1
        self._position_ms = 0
        self._duration_ms = 0
        self._offset_ms = 0
        self._px_per_sec = 100.0
        self._scroll_ms = 0.0
        self._snap_ms = 10
        self._playing = False
        self._follow_playback = True
        self._waveform: WaveformData | None = None
        self._waveform_status = "empty"
        self._waveform_message = "导入媒体后显示声音波形"
        self._drag: _DragState | None = None
        self._hover_index = -1
        self._hover_pos: QPointF | None = None
        self._fence_provider: (
            Callable[[int], tuple[int, int | None, int | None, int | None]] | None
        ) = None
        self._validate_handler: Callable[[int, int, int], str | None] | None = None
        self._commit_handler: Callable[[int, int, int], bool] | None = None

        self._scroll_bar = QScrollBar(Qt.Orientation.Horizontal, self)
        self._scroll_bar.setObjectName("timelineScrollBar")
        self._scroll_bar.valueChanged.connect(self._on_scroll_value_changed)
        self._scroll_bar.setToolTip("横向滚动时间轴；在时间轴内滚轮缩放，Shift+滚轮平移。")

    # ------------------------------------------------------------------ setup
    def set_entries(self, entries: Sequence[SubtitleEntry]) -> None:
        current = self.selected_entry()
        selected_id = current.id if current is not None else ""
        self._entries = list(entries)
        if selected_id:
            self._selected_index = next(
                (index for index, entry in enumerate(self._entries) if entry.id == selected_id),
                -1,
            )
        else:
            self._selected_index = min(self._selected_index, len(self._entries) - 1)
        if self._hover_index >= len(self._entries):
            self._hover_index = -1
            self._hover_pos = None
        self._update_scroll_range()
        self.update()

    def set_timing_fence_provider(
        self,
        provider: Callable[[int], tuple[int, int | None, int | None, int | None]] | None,
    ) -> None:
        self._fence_provider = provider

    def set_timing_validate_handler(
        self, handler: Callable[[int, int, int], str | None] | None
    ) -> None:
        self._validate_handler = handler

    def set_timing_commit_handler(self, handler: Callable[[int, int, int], bool] | None) -> None:
        self._commit_handler = handler

    def set_duration(self, duration_ms: int) -> None:
        self._duration_ms = max(0, int(duration_ms))
        self._update_scroll_range()
        self.update()

    def set_offset_ms(self, offset_ms: int) -> None:
        self._offset_ms = int(offset_ms)
        self.update()

    def set_snap_ms(self, snap_ms: int) -> None:
        self._snap_ms = max(0, int(snap_ms))

    def set_follow_playback(self, enabled: bool) -> None:
        self._follow_playback = bool(enabled)
        if self._follow_playback and self._playing:
            self._follow_to_position()
        self.update()

    def follow_playback(self) -> bool:
        return self._follow_playback

    def set_playing(self, playing: bool) -> None:
        self._playing = bool(playing)
        if self._playing and self._follow_playback:
            self._follow_to_position()
        self.update()

    def set_position(self, position_ms: int) -> None:
        self._position_ms = max(0, int(position_ms))
        if self._playing and self._follow_playback:
            self._follow_to_position()
        self.position_changed.emit(self._position_ms)
        self.update()

    def set_waveform(self, data: WaveformData | None) -> None:
        self._waveform = data
        if data is not None:
            self._waveform_status = "ready"
            self._waveform_message = f"波形已生成 · {data.bucket_ms} ms 峰值"
            self._duration_ms = max(self._duration_ms, data.duration_ms)
            self._update_scroll_range()
        else:
            self._waveform_status = "empty"
            self._waveform_message = "暂无波形数据"
        self.update()

    def set_waveform_status(self, status: str, message: str = "") -> None:
        self._waveform_status = status
        self._waveform_message = message
        if status in {"loading", "empty", "error"}:
            self._waveform = None
        self.update()

    def selected_entry(self) -> SubtitleEntry | None:
        if 0 <= self._selected_index < len(self._entries):
            return self._entries[self._selected_index]
        return None

    @property
    def selected_index(self) -> int:
        return self._selected_index

    @property
    def scroll_ms(self) -> float:
        return self._scroll_ms

    @property
    def pixels_per_second(self) -> float:
        return self._px_per_sec

    @property
    def waveform(self) -> WaveformData | None:
        return self._waveform

    @property
    def timeline_duration(self) -> int:
        return self._timeline_duration()

    # -------------------------------------------------------------- geometry
    def sizeHint(self) -> QSize:
        return QSize(920, 286)

    def minimumSizeHint(self) -> QSize:
        return QSize(500, 248)

    def _content_height(self) -> int:
        return max(1, self.height() - self.SCROLLBAR_HEIGHT)

    def _timeline_duration(self) -> int:
        last_end = max(
            (self._display_end(entry) or 0 for entry in self._entries),
            default=0,
        )
        waveform_end = self._waveform.duration_ms if self._waveform is not None else 0
        return max(self._duration_ms, waveform_end, last_end + 1_000)

    def _visible_ms(self) -> float:
        timeline_width = max(1.0, self.width() - self.GUTTER_WIDTH)
        return max(1.0, timeline_width / max(1.0, self._px_per_sec) * 1000.0)

    def ms_to_x(self, milliseconds: float) -> float:
        return self.GUTTER_WIDTH + (milliseconds - self._scroll_ms) / 1000.0 * self._px_per_sec

    def x_to_ms(self, x: float) -> int:
        return int(
            round(
                self._scroll_ms
                + max(0.0, x - self.GUTTER_WIDTH) / max(1.0, self._px_per_sec) * 1000.0
            )
        )

    def _display_start(self, entry: SubtitleEntry) -> int | None:
        value = entry.effective_start_ms
        return None if value is None else max(0, value + self._offset_ms)

    def _display_end(self, entry: SubtitleEntry) -> int | None:
        value = entry.effective_end_ms
        return None if value is None else max(0, value + self._offset_ms)

    def _lane_rects(self) -> tuple[QRectF, QRectF, QRectF]:
        width = max(1, self.width())
        top = self.RULER_HEIGHT + 4
        wave = QRectF(0, top, width, self.WAVEFORM_HEIGHT)
        primary_top = top + self.WAVEFORM_HEIGHT + self.LANE_GAP
        primary = QRectF(0, primary_top, width, self.BLOCK_HEIGHT)
        translation = QRectF(
            0,
            primary_top + self.BLOCK_HEIGHT + self.LANE_GAP,
            width,
            self.TRANSLATION_HEIGHT,
        )
        return wave, primary, translation

    def _block_rect(self, index: int, translation: bool = False) -> QRectF | None:
        if index < 0 or index >= len(self._entries):
            return None
        entry = self._entries[index]
        start = self._display_start(entry)
        end = self._display_end(entry)
        if start is None or end is None:
            return None
        _wave, primary, translation_rect = self._lane_rects()
        lane = translation_rect if translation else primary
        x1 = self.ms_to_x(start)
        x2 = self.ms_to_x(max(start + 1, end))
        width = max(self.MIN_BLOCK_WIDTH, x2 - x1)
        return QRectF(x1, lane.top() + 2, width, lane.height() - 4)

    def _visible_indices(self) -> list[int]:
        left = self._scroll_ms
        right = left + self._visible_ms()
        result: list[int] = []
        for index, entry in enumerate(self._entries):
            start = self._display_start(entry)
            end = self._display_end(entry)
            if start is None or end is None:
                continue
            if end < left - 500 or start > right + 500:
                continue
            result.append(index)
        return result

    def _entry_at(self, position: QPointF) -> int:
        if position.x() < self.GUTTER_WIDTH:
            return -1
        _wave, primary, translation = self._lane_rects()
        if primary.top() <= position.y() <= primary.bottom():
            lane_translation = False
        elif translation.top() <= position.y() <= translation.bottom():
            lane_translation = True
        else:
            return -1
        for index in reversed(self._visible_indices()):
            rect = self._block_rect(index, translation=lane_translation)
            if rect is not None and rect.adjusted(-2, 0, 2, 0).contains(position):
                return index
        return -1

    # ------------------------------------------------------------ hover card
    def _hover_card_blocks(self, index: int) -> list[tuple[QFont, QColor, str]]:
        entry = self._entries[index]
        title_font = QFont(self.font())
        title_font.setPixelSize(13)
        title_font.setBold(True)
        label_font = QFont(self.font())
        label_font.setPixelSize(12)
        body_font = QFont(self.font())
        body_font.setPixelSize(13)
        start = self._display_start(entry) or 0
        end = self._display_end(entry) or 0
        return [
            (
                title_font,
                COLOR_TEXT,
                f"第 {index + 1} 条  ·  {format_timeline_time(start)} – {format_timeline_time(end)}",
            ),
            (label_font, COLOR_MUTED, "原文"),
            (body_font, COLOR_TEXT, entry.text or "（空）"),
            (label_font, COLOR_MUTED, "译文"),
            (body_font, QColor("#e8ddff"), entry.translation_text or "（未翻译）"),
        ]

    def _hover_card_rect(self) -> QRectF | None:
        if (
            self._hover_index < 0
            or self._hover_index >= len(self._entries)
            or self._hover_pos is None
            or self._drag is not None
        ):
            return None
        block = self._block_rect(self._hover_index)
        if block is None:
            return None
        width = min(460.0, max(260.0, self.width() - 24.0))
        padding = 12.0
        gap = 4.0
        inner_width = max(1.0, width - padding * 2)
        flags = (
            int(Qt.TextFlag.TextWordWrap)
            | int(Qt.AlignmentFlag.AlignLeft)
            | int(Qt.AlignmentFlag.AlignTop)
        )
        blocks = self._hover_card_blocks(self._hover_index)
        height = padding * 2
        for font, _color, text in blocks:
            bounds = QFontMetrics(font).boundingRect(
                QRect(0, 0, int(inner_width), 100_000), flags, text or " "
            )
            height += bounds.height()
        height += gap * (len(blocks) - 1)
        available_height = max(1.0, self._content_height() - 16.0)
        height = min(height, available_height)
        x = min(
            max(8.0, self._hover_pos.x() + 16.0),
            max(8.0, self.width() - width - 8.0),
        )
        y = block.top() - height - 8.0
        if y < 8.0:
            y = block.bottom() + 8.0
        if y + height > self._content_height() - 8.0:
            y = max(8.0, self._content_height() - height - 8.0)
        return QRectF(x, y, width, height)

    def _paint_hover_card(self, painter: QPainter) -> None:
        rect = self._hover_card_rect()
        if rect is None or self._hover_index < 0:
            return
        padding = 12.0
        gap = 4.0
        painter.save()
        painter.setClipRect(self.rect())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 90))
        painter.drawRoundedRect(rect.translated(0, 3), 7, 7)
        painter.setPen(QPen(COLOR_BLOCK_BORDER, 1))
        painter.setBrush(QColor(15, 26, 40, 248))
        painter.drawRoundedRect(rect, 7, 7)
        inner = rect.adjusted(padding, padding, -padding, -padding)
        painter.setClipRect(inner)
        flags = (
            int(Qt.TextFlag.TextWordWrap)
            | int(Qt.AlignmentFlag.AlignLeft)
            | int(Qt.AlignmentFlag.AlignTop)
        )
        y = inner.top()
        for font, color, text in self._hover_card_blocks(self._hover_index):
            metrics = QFontMetrics(font)
            text_height = metrics.boundingRect(
                QRect(0, 0, int(inner.width()), 100_000), flags, text or " "
            ).height()
            painter.setFont(font)
            painter.setPen(color)
            painter.drawText(
                QRectF(inner.left(), y, inner.width(), text_height),
                flags,
                text,
            )
            y += text_height + gap
        painter.restore()

    # --------------------------------------------------------------- scrolling
    def _update_scroll_range(self) -> None:
        duration = self._timeline_duration()
        visible = self._visible_ms()
        maximum = max(0, duration - visible)
        self._scroll_ms = _clamp(self._scroll_ms, 0, maximum)
        self._scroll_bar.blockSignals(True)
        self._scroll_bar.setRange(0, int(maximum))
        self._scroll_bar.setPageStep(int(max(1, visible)))
        self._scroll_bar.setSingleStep(int(max(1, visible / 20)))
        self._scroll_bar.setValue(int(self._scroll_ms))
        self._scroll_bar.setEnabled(maximum > 0)
        self._scroll_bar.blockSignals(False)
        self._scroll_bar.setGeometry(
            0, max(0, self.height() - self.SCROLLBAR_HEIGHT), self.width(), self.SCROLLBAR_HEIGHT
        )

    def _on_scroll_value_changed(self, value: int) -> None:
        if abs(self._scroll_ms - value) < 0.5:
            return
        self._scroll_ms = float(value)
        self._disable_follow()
        self.update()

    def _scroll_to(self, milliseconds: float, *, user: bool = False) -> None:
        maximum = max(0, self._timeline_duration() - self._visible_ms())
        value = int(_clamp(milliseconds, 0, maximum))
        if value == int(self._scroll_ms):
            return
        self._scroll_ms = float(value)
        self._scroll_bar.blockSignals(True)
        self._scroll_bar.setValue(value)
        self._scroll_bar.blockSignals(False)
        if user:
            self._disable_follow()
        self.update()

    def _disable_follow(self) -> None:
        if self._follow_playback:
            self._follow_playback = False
            self.follow_playback_changed.emit(False)

    def _follow_to_position(self) -> None:
        width = max(1, self.width())
        x = self.ms_to_x(self._position_ms)
        if x < width * 0.08 or x > width * 0.72:
            self._scroll_to(self._position_ms - self._visible_ms() * 0.30)

    def fit_duration(self) -> None:
        duration = self._timeline_duration()
        if duration <= 0 or self.width() <= 1:
            return
        self._px_per_sec = float(
            _clamp((self.width() - self.GUTTER_WIDTH - 24) / (duration / 1000.0), 0.02, 2_000)
        )
        self._scroll_ms = 0
        self._update_scroll_range()
        self.update()

    def zoom_in(self, anchor_x: float | None = None) -> None:
        self._zoom_by(1.25, anchor_x)

    def zoom_out(self, anchor_x: float | None = None) -> None:
        self._zoom_by(0.8, anchor_x)

    def _zoom_by(self, factor: float, anchor_x: float | None = None) -> None:
        anchor = self.width() / 2 if anchor_x is None else anchor_x
        anchor_ms = self.x_to_ms(anchor)
        self._px_per_sec = float(_clamp(self._px_per_sec * factor, 0.02, 2_000))
        anchor_offset = max(0.0, anchor - self.GUTTER_WIDTH)
        self._scroll_to(anchor_ms - anchor_offset / self._px_per_sec * 1000.0)
        self._update_scroll_range()
        self.update()

    def ensure_entry_visible(self, index: int) -> None:
        rect = self._block_rect(index)
        if rect is None:
            return
        if rect.left() < self.GUTTER_WIDTH or rect.right() > self.width():
            start = self._display_start(self._entries[index]) or 0
            self._scroll_to(start - self._visible_ms() * 0.2)
        self.update()

    # --------------------------------------------------------------- selection
    def select_entry(self, index: int, *, emit: bool = False, ensure_visible: bool = False) -> None:
        if index < 0 or index >= len(self._entries):
            self._selected_index = -1
        else:
            self._selected_index = index
            if ensure_visible:
                self.ensure_entry_visible(index)
        if emit:
            self.entry_selected.emit(self._selected_index)
        self.update()

    # ------------------------------------------------------------------ drag
    def _snap_value(self, value: float) -> int:
        if self._snap_ms <= 0:
            return int(round(value))
        return int(round(value / self._snap_ms) * self._snap_ms)

    def _fence_display(self, index: int) -> tuple[float, float]:
        duration = float(max(1, self._timeline_duration()))
        lower = 0.0
        upper = duration
        if self._fence_provider is not None:
            try:
                raw_lower, raw_upper, _previous_end, _next_start = self._fence_provider(index)
                lower = max(0.0, float(raw_lower + self._offset_ms))
                if raw_upper is not None:
                    upper = min(duration, float(raw_upper + self._offset_ms))
            except (IndexError, TypeError, ValueError):
                pass
        if upper < lower:
            upper = lower
        return lower, upper

    def _clamp_drag(self, index: int, mode: str, start: int, end: int) -> tuple[int, int]:
        lower, upper = self._fence_display(index)
        duration = max(self.MIN_DURATION_MS, end - start)
        if mode == "move":
            if upper - lower >= duration:
                start = int(_clamp(start, lower, upper - duration))
                end = start + duration
            else:
                start = int(lower)
                end = int(upper)
        elif mode == "start":
            start = int(_clamp(start, lower, end - self.MIN_DURATION_MS))
        else:
            end = int(_clamp(end, start + self.MIN_DURATION_MS, upper))
        return max(0, start), max(1, end)

    def _update_drag(self, x: float) -> None:
        drag = self._drag
        if drag is None:
            return
        delta = x - drag.origin_x
        if abs(delta) >= 2:
            drag.moved = True
        delta_ms = delta / max(1.0, self._px_per_sec) * 1000.0
        if drag.mode == "move":
            start = self._snap_value(drag.origin_start + delta_ms)
            end = start + (drag.origin_end - drag.origin_start)
        elif drag.mode == "start":
            start = self._snap_value(drag.origin_start + delta_ms)
            end = drag.origin_end
        else:
            start = drag.origin_start
            end = self._snap_value(drag.origin_end + delta_ms)
        start, end = self._clamp_drag(drag.index, drag.mode, start, end)
        drag.preview_start = start
        drag.preview_end = end
        project_start = max(0, start - self._offset_ms)
        project_end = max(1, end - self._offset_ms)
        drag.error = (
            self._validate_handler(drag.index, project_start, project_end)
            if self._validate_handler is not None
            else None
        )
        if drag.error:
            self.setToolTip(f"无法保存：{drag.error}")
        self.update()

    def _finish_drag(self) -> None:
        drag = self._drag
        self._drag = None
        if drag is None:
            return
        if not drag.moved:
            self.update()
            return
        if drag.error:
            self.status_message.emit(f"未保存：{drag.error}")
            self.setToolTip("")
            self.update()
            return
        project_start = max(0, drag.preview_start - self._offset_ms)
        project_end = max(1, drag.preview_end - self._offset_ms)
        if self._commit_handler is not None:
            accepted = bool(self._commit_handler(drag.index, project_start, project_end))
        else:
            entry = self._entries[drag.index]
            entry.manual_start_ms = project_start
            entry.manual_end_ms = project_end
            accepted = True
        if accepted:
            self.status_message.emit(
                f"第 {drag.index + 1} 条时间："
                f"{format_timeline_time(project_start)}–{format_timeline_time(project_end)}"
            )
        else:
            self.status_message.emit("时间未保存；请检查时间围栏。")
        self.setToolTip("")
        self.update()

    def _nudge_selected(self, delta_ms: int) -> None:
        index = self._selected_index
        if index < 0 or index >= len(self._entries):
            return
        entry = self._entries[index]
        start = self._display_start(entry)
        end = self._display_end(entry)
        if start is None or end is None:
            return
        new_start, new_end = self._clamp_drag(index, "move", start + delta_ms, end + delta_ms)
        project_start = max(0, new_start - self._offset_ms)
        project_end = max(1, new_end - self._offset_ms)
        error = (
            self._validate_handler(index, project_start, project_end)
            if self._validate_handler is not None
            else None
        )
        if error:
            self.status_message.emit(f"未保存：{error}")
            return
        if self._commit_handler is not None:
            accepted = bool(self._commit_handler(index, project_start, project_end))
        else:
            entry.manual_start_ms = project_start
            entry.manual_end_ms = project_end
            accepted = True
        if accepted:
            self.status_message.emit(
                f"第 {index + 1} 条已移动 {delta_ms:+d} ms："
                f"{format_timeline_time(project_start)}–{format_timeline_time(project_end)}"
            )
        self.update()

    def _set_edge_to_position(self, edge: str) -> None:
        index = self._selected_index
        if index < 0 or index >= len(self._entries):
            return
        entry = self._entries[index]
        start = self._display_start(entry)
        end = self._display_end(entry)
        if start is None or end is None:
            return
        position = self._position_ms
        if edge == "start":
            new_start, new_end = self._clamp_drag(index, "start", position, end)
        else:
            new_start, new_end = self._clamp_drag(index, "end", start, position)
        project_start = max(0, new_start - self._offset_ms)
        project_end = max(1, new_end - self._offset_ms)
        error = (
            self._validate_handler(index, project_start, project_end)
            if self._validate_handler is not None
            else None
        )
        if error:
            self.status_message.emit(f"未保存：{error}")
            return
        if self._commit_handler is not None:
            accepted = bool(self._commit_handler(index, project_start, project_end))
        else:
            entry.manual_start_ms = project_start
            entry.manual_end_ms = project_end
            accepted = True
        if accepted:
            self.status_message.emit(
                f"第 {index + 1} 条{('开始' if edge == 'start' else '结束')}时间已对齐播放头。"
            )
        self.update()

    # ------------------------------------------------------------------ paint
    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), COLOR_BACKGROUND)
        content = QRectF(0, 0, self.width(), self._content_height())
        painter.fillRect(content, COLOR_BACKGROUND)
        painter.setClipRect(content)
        self._paint_ruler(painter)
        wave_rect, primary_rect, translation_rect = self._lane_rects()
        self._paint_lane_backgrounds(painter, wave_rect, primary_rect, translation_rect)
        self._paint_waveform(painter, wave_rect)
        self._paint_entries(painter, primary_rect, translation_rect)
        self._paint_playhead(painter)
        painter.setClipping(False)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor("#2b4059"), 1))
        painter.drawRect(content.adjusted(0.5, 0.5, -0.5, -0.5))
        if not self._entries:
            painter.setPen(COLOR_MUTED)
            painter.drawText(
                QRectF(
                    24, primary_rect.top() + 4, max(1, self.width() - 48), primary_rect.height()
                ),
                Qt.AlignmentFlag.AlignCenter,
                "暂无字幕；完成识别或导入 SRT 后会在此显示。",
            )
        self._paint_hover_card(painter)

    def _paint_ruler(self, painter: QPainter) -> None:
        ruler = QRectF(0, 0, self.width(), self.RULER_HEIGHT)
        painter.fillRect(ruler, COLOR_RULER)
        painter.fillRect(QRectF(0, 0, self.GUTTER_WIDTH, self.RULER_HEIGHT), QColor("#0c1723"))
        painter.setPen(QPen(COLOR_GRID, 1))
        painter.drawLine(0, self.RULER_HEIGHT, self.width(), self.RULER_HEIGHT)
        painter.drawLine(self.GUTTER_WIDTH, 0, self.GUTTER_WIDTH, self._content_height())
        font = QFont(self.font())
        font.setPointSize(8)
        painter.setFont(font)
        painter.setPen(COLOR_MUTED)
        painter.drawText(10, 19, "时间")
        step = self._tick_step()
        start = int(self._scroll_ms // step * step)
        end = self._scroll_ms + self._visible_ms() + step
        metrics = QFontMetrics(font)
        for tick in range(start, int(end) + step, step):
            x = self.ms_to_x(tick)
            if x < self.GUTTER_WIDTH - 2 or x > self.width() + 2:
                continue
            painter.setPen(QPen(COLOR_GRID, 1))
            painter.drawLine(int(x), 7, int(x), self._content_height())
            label = format_timeline_time(tick)
            label_width = metrics.horizontalAdvance(label)
            painter.setPen(COLOR_MUTED)
            painter.drawText(int(x + 5), 19, label)
            if label_width > 0 and x + 5 + label_width > self.width():
                break

    def _tick_step(self) -> int:
        candidates = [
            100,
            200,
            500,
            1_000,
            2_000,
            5_000,
            10_000,
            15_000,
            30_000,
            60_000,
            120_000,
            300_000,
            600_000,
            1_800_000,
            3_600_000,
            7_200_000,
        ]
        for step in candidates:
            if step / 1000.0 * self._px_per_sec >= 86:
                return step
        return candidates[-1]

    def _paint_lane_backgrounds(
        self,
        painter: QPainter,
        wave_rect: QRectF,
        primary_rect: QRectF,
        translation_rect: QRectF,
    ) -> None:
        painter.fillRect(wave_rect, COLOR_PANEL)
        painter.fillRect(primary_rect, QColor("#0f1b29"))
        painter.fillRect(translation_rect, QColor("#101827"))
        for rect in (wave_rect, primary_rect, translation_rect):
            painter.setPen(QPen(QColor("#21364c"), 1))
            painter.drawLine(rect.left(), rect.top(), rect.right(), rect.top())
            painter.fillRect(
                QRectF(0, rect.top(), self.GUTTER_WIDTH, rect.height()),
                QColor("#0c1723"),
            )
            painter.drawLine(self.GUTTER_WIDTH, rect.top(), self.GUTTER_WIDTH, rect.bottom())
        painter.setPen(COLOR_MUTED)
        font = QFont(self.font())
        font.setPointSize(8)
        painter.setFont(font)
        painter.drawText(9, int(wave_rect.top() + 18), "声音波形")
        painter.drawText(9, int(primary_rect.top() + 18), "原文字幕")
        painter.drawText(9, int(translation_rect.top() + 18), "译文字幕")

    def _paint_waveform(self, painter: QPainter, rect: QRectF) -> None:
        center = rect.center().y()
        painter.setPen(QPen(COLOR_WAVE_DIM, 1))
        painter.drawLine(rect.left(), int(center), rect.right(), int(center))
        if self._waveform is not None and self._waveform.peaks:
            data = self._waveform
            bucket_ms = max(1, data.bucket_ms)
            peaks = data.peaks
            half = rect.height() * 0.46
            pen = QPen(COLOR_WAVE, 1)
            painter.setPen(pen)
            for x in range(self.GUTTER_WIDTH, max(1, int(rect.width())), 1):
                ms = self.x_to_ms(x)
                index = int(ms // bucket_ms)
                if index < 0 or index >= len(peaks):
                    continue
                amplitude = peaks[index] / 255.0
                if amplitude <= 0:
                    continue
                painter.drawLine(
                    int(rect.left() + x),
                    int(center - amplitude * half),
                    int(rect.left() + x),
                    int(center + amplitude * half),
                )
            return
        painter.setPen(COLOR_MUTED)
        font = QFont(self.font())
        font.setPointSize(9)
        painter.setFont(font)
        painter.drawText(
            rect.adjusted(8, 0, -8, 0), Qt.AlignmentFlag.AlignCenter, self._waveform_message
        )

    def _paint_entries(
        self, painter: QPainter, primary_rect: QRectF, translation_rect: QRectF
    ) -> None:
        del primary_rect, translation_rect
        font = QFont(self.font())
        font.setPointSize(9)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        for index in self._visible_indices():
            entry = self._entries[index]
            selected = index == self._selected_index
            drag = self._drag if self._drag is not None and self._drag.index == index else None
            rect = self._block_rect(index)
            if rect is None:
                continue
            if drag is not None and drag.moved:
                rect = QRectF(
                    self.ms_to_x(drag.preview_start),
                    rect.top(),
                    max(
                        self.MIN_BLOCK_WIDTH,
                        self.ms_to_x(drag.preview_end) - self.ms_to_x(drag.preview_start),
                    ),
                    rect.height(),
                )
            color = COLOR_BLOCK_CONFIRMED if entry.review_confirmed else COLOR_BLOCK
            if selected:
                color = COLOR_BLOCK_SELECTED
            if drag is not None and drag.error:
                color = COLOR_INVALID
            border = (
                COLOR_INVALID_BORDER
                if drag is not None and drag.error
                else (COLOR_BLOCK_BORDER if selected else QColor("#3f6d86"))
            )
            painter.setPen(QPen(border, 1.5 if selected else 1))
            painter.setBrush(color)
            painter.drawRoundedRect(rect, 4, 4)
            text = metrics.elidedText(
                entry.text.replace("\n", " / "),
                Qt.TextElideMode.ElideRight,
                max(1, int(rect.width() - 10)),
            )
            painter.setPen(COLOR_TEXT)
            painter.drawText(
                rect.adjusted(5, 0, -4, 0),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                text,
            )
            translation_rect = self._block_rect(index, translation=True)
            if translation_rect is None:
                continue
            if drag is not None and drag.moved:
                translation_rect = QRectF(
                    self.ms_to_x(drag.preview_start),
                    translation_rect.top(),
                    max(
                        self.MIN_BLOCK_WIDTH,
                        self.ms_to_x(drag.preview_end) - self.ms_to_x(drag.preview_start),
                    ),
                    translation_rect.height(),
                )
            translation_color = COLOR_BLOCK_TRANSLATION
            if selected:
                translation_color = QColor("#69558d")
            painter.setPen(QPen(border if selected else QColor("#4f4269"), 1))
            painter.setBrush(translation_color)
            painter.drawRoundedRect(translation_rect, 4, 4)
            translation = entry.translation_text or "（未翻译；双击编辑译文）"
            translation_text = metrics.elidedText(
                translation.replace("\n", " / "),
                Qt.TextElideMode.ElideRight,
                max(1, int(translation_rect.width() - 10)),
            )
            painter.setPen(QColor("#f0e9ff") if entry.translation_text else QColor("#b9a9d0"))
            painter.drawText(
                translation_rect.adjusted(5, 0, -4, 0),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                translation_text,
            )

    def _paint_playhead(self, painter: QPainter) -> None:
        x = self.ms_to_x(self._position_ms)
        if x < self.GUTTER_WIDTH - 1 or x > self.width() + 1:
            return
        painter.setPen(QPen(COLOR_PLAYHEAD, 1.5))
        painter.drawLine(int(x), self.RULER_HEIGHT - 2, int(x), self._content_height())
        painter.setBrush(COLOR_PLAYHEAD)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawPolygon(
            QPolygonF(
                [
                    QPointF(x - 5, self.RULER_HEIGHT - 2),
                    QPointF(x + 5, self.RULER_HEIGHT - 2),
                    QPointF(x, self.RULER_HEIGHT + 6),
                ]
            )
        )

    # ------------------------------------------------------------------ events
    def resizeEvent(self, event: object) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)  # type: ignore[arg-type]
        self._update_scroll_range()
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        self.setFocus()
        self._hover_index = -1
        self._hover_pos = None
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        position = event.position()
        index = self._entry_at(position)
        if index < 0:
            self._selected_index = -1
            self.seek_requested.emit(max(0, self.x_to_ms(position.x())))
            self.update()
            return
        self.select_entry(index, emit=True)
        start = self._display_start(self._entries[index])
        if start is not None:
            self.seek_requested.emit(start)
        rect = self._block_rect(index)
        mode = "move"
        if rect is not None:
            if abs(position.x() - rect.left()) <= self.EDGE_GRAB_PX:
                mode = "start"
            elif abs(position.x() - rect.right()) <= self.EDGE_GRAB_PX:
                mode = "end"
        start_value = self._display_start(self._entries[index]) or 0
        end_value = self._display_end(self._entries[index]) or start_value + self.MIN_DURATION_MS
        self._drag = _DragState(
            index=index,
            mode=mode,
            origin_x=position.x(),
            origin_start=start_value,
            origin_end=end_value,
            preview_start=start_value,
            preview_end=end_value,
        )
        self.setCursor(
            Qt.CursorShape.SizeHorCursor
            if mode in {"start", "end"}
            else Qt.CursorShape.ClosedHandCursor
        )
        self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        position = event.position()
        if self._drag is not None:
            self._hover_index = -1
            self._hover_pos = None
            self._update_drag(position.x())
            self.update()
            return
        index = self._entry_at(position)
        self._hover_index = index
        self._hover_pos = position if index >= 0 else None
        if index >= 0:
            rect = self._block_rect(index)
            if rect is not None and (
                abs(position.x() - rect.left()) <= self.EDGE_GRAB_PX
                or abs(position.x() - rect.right()) <= self.EDGE_GRAB_PX
            ):
                self.setCursor(Qt.CursorShape.SizeHorCursor)
            else:
                self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        self.update()

    def leaveEvent(self, event: object) -> None:  # noqa: N802 - Qt override
        self._hover_index = -1
        self._hover_pos = None
        self.unsetCursor()
        self.update()
        super().leaveEvent(event)  # type: ignore[arg-type]

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton and self._drag is not None:
            self._finish_drag()
            self.unsetCursor()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            index = self._entry_at(event.position())
            if index >= 0:
                self.select_entry(index, emit=True)
                _wave, _primary, translation = self._lane_rects()
                if translation.top() <= event.position().y() <= translation.bottom():
                    self.entry_translation_activated.emit(index)
                else:
                    self.entry_activated.emit(index)
                return
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:  # noqa: N802 - Qt override
        index = self._entry_at(QPointF(event.pos()))
        if index >= 0:
            self.select_entry(index, emit=True)
            self.context_menu_requested.emit(index, event.globalPos())
            event.accept()
            return
        super().contextMenuEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - Qt override
        self._hover_index = -1
        self._hover_pos = None
        delta = event.angleDelta().y() or event.angleDelta().x()
        if not delta:
            event.ignore()
            return
        modifiers = event.modifiers()
        if modifiers & Qt.KeyboardModifier.ShiftModifier and not modifiers & (
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier
        ):
            self._scroll_to(
                self._scroll_ms - delta / 120.0 * self._visible_ms() * 0.10,
                user=True,
            )
        else:
            factor = 1.15 ** (delta / 120.0)
            self._zoom_by(factor, event.position().x())
        event.accept()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        if self._selected_index >= 0:
            step = self._snap_ms or 10
            if event.key() == Qt.Key.Key_Left:
                self._nudge_selected(
                    -(100 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else step)
                )
                event.accept()
                return
            if event.key() == Qt.Key.Key_Right:
                self._nudge_selected(
                    100 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else step
                )
                event.accept()
                return
            if event.key() == Qt.Key.Key_BracketLeft:
                self._set_edge_to_position("start")
                event.accept()
                return
            if event.key() == Qt.Key.Key_BracketRight:
                self._set_edge_to_position("end")
                event.accept()
                return
        super().keyPressEvent(event)


class TimingEditCommand(QUndoCommand):
    """Undoable manual timing change used by the timeline view."""

    def __init__(
        self,
        apply: Callable[[str, int, int], None],
        entry_id: str,
        old_start: int,
        old_end: int,
        new_start: int,
        new_end: int,
        label: str = "调整字幕时间",
    ) -> None:
        super().__init__(label)
        self._apply = apply
        self._entry_id = entry_id
        self._old_start = int(old_start)
        self._old_end = int(old_end)
        self._new_start = int(new_start)
        self._new_end = int(new_end)

    def redo(self) -> None:
        self._apply(self._entry_id, self._new_start, self._new_end)

    def undo(self) -> None:
        self._apply(self._entry_id, self._old_start, self._old_end)


class TimelinePanel(QFrame):
    """Timeline plus its view controls, embedded in the review page."""

    waveform_reload_requested = Signal()

    def __init__(self, view: TimelineView, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("timelinePanel")
        self.view = view
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)
        header = QHBoxLayout()
        header.setSpacing(8)
        title = QLabel("卷帘时间轴", objectName="subheading")
        title.setToolTip("鼠标滚轮以指针为中心缩放；Shift+滚轮平移；悬停字幕块查看全文。")
        header.addWidget(title)
        self.position_label = QLabel("00:00:00.000")
        self.position_label.setObjectName("mutedLabel")
        self.position_label.setMinimumWidth(105)
        header.addWidget(self.position_label)
        header.addStretch(1)
        self.follow_check = QCheckBox("跟随播放")
        self.follow_check.setChecked(True)
        self.follow_check.setToolTip("播放时让播放头保持在视口约 30% 处；手动滚动后会自动取消。")
        self.follow_check.toggled.connect(self.view.set_follow_playback)
        header.addWidget(self.follow_check)
        self.snap_combo = QComboBox()
        self.snap_combo.addItem("吸附 10 ms", 10)
        self.snap_combo.addItem("吸附 50 ms", 50)
        self.snap_combo.addItem("不吸附", 0)
        self.snap_combo.setToolTip("拖动字幕块或修剪边缘时，时间会对齐到所选吸附间隔。")
        self.snap_combo.currentIndexChanged.connect(
            lambda _index: self.view.set_snap_ms(int(self.snap_combo.currentData() or 0))
        )
        header.addWidget(self.snap_combo)
        self.zoom_out_button = QPushButton("−")
        self.zoom_out_button.setFixedWidth(32)
        self.zoom_out_button.setToolTip("缩小时间轴")
        self.zoom_out_button.clicked.connect(lambda: self.view.zoom_out())
        header.addWidget(self.zoom_out_button)
        self.zoom_in_button = QPushButton("+")
        self.zoom_in_button.setFixedWidth(32)
        self.zoom_in_button.setToolTip("放大时间轴")
        self.zoom_in_button.clicked.connect(lambda: self.view.zoom_in())
        header.addWidget(self.zoom_in_button)
        self.fit_button = QPushButton("适应")
        self.fit_button.setToolTip("缩放至显示整个媒体时长")
        self.fit_button.clicked.connect(lambda: self.view.fit_duration())
        header.addWidget(self.fit_button)
        self.undo_button = QPushButton("撤销")
        self.undo_button.setEnabled(False)
        self.undo_button.setToolTip("撤销上一次时间轴时间调整")
        self.redo_button = QPushButton("重做")
        self.redo_button.setEnabled(False)
        self.redo_button.setToolTip("重做上一次时间轴时间调整")
        header.addWidget(self.undo_button)
        header.addWidget(self.redo_button)
        self.reload_waveform_button = QPushButton("重算波形")
        self.reload_waveform_button.setToolTip("忽略缓存，重新从当前预览音频生成波形。")
        self.reload_waveform_button.clicked.connect(lambda: self.waveform_reload_requested.emit())
        header.addWidget(self.reload_waveform_button)
        layout.addLayout(header)
        layout.addWidget(view, 1)
        self.status_label = QLabel("拖动字幕块移动；拖左右边缘修剪；双击编辑文字；右键更多操作。")
        self.status_label.setObjectName("mutedLabel")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        self.view.status_message.connect(self.status_label.setText)
        self.view.position_changed.connect(
            lambda value: self.position_label.setText(format_timeline_time(value))
        )
        self.view.follow_playback_changed.connect(self._on_follow_changed)

    def set_undo_stack(self, stack: QUndoStack) -> None:
        self.undo_button.clicked.connect(stack.undo)
        self.redo_button.clicked.connect(stack.redo)
        stack.canUndoChanged.connect(self.undo_button.setEnabled)
        stack.canRedoChanged.connect(self.redo_button.setEnabled)
        self.undo_button.setEnabled(stack.canUndo())
        self.redo_button.setEnabled(stack.canRedo())

    def _on_follow_changed(self, enabled: bool) -> None:
        self.follow_check.blockSignals(True)
        self.follow_check.setChecked(enabled)
        self.follow_check.blockSignals(False)
