"""Vertical media filmstrip for triage navigation.

Tiles paint as placeholders; posters arrive later from :mod:`triage.thumbs`.
Only rows near the viewport are requested.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import (
    QItemSelection,
    QItemSelectionModel,
    QPoint,
    QRect,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QBrush, QColor, QIcon, QImage, QPainter, QPixmap, QPolygon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from triage.db import MediaItem
from triage.formatters import _fmt_duration
from triage.thumbs import (
    KIND_IMAGE,
    KIND_POSTER,
    KIND_PROBE,
    ThumbnailService,
    ThumbRequest,
    cache_key,
    poster_seek_sec,
)
from triage.tools import ffmpeg_available

_THUMB = 88
_THUMB_CACHE_CAP = 500
_PLACEHOLDER_CACHE_CAP = 400
_PREFETCH_ROWS = 20  # warm beyond the viewport; do not ffmpeg the whole catalog
_SCROLL_DEBOUNCE_MS = 150  # wait for scroll to settle; mid-flick rows are noise
_MAX_VISIBLE_WALK = 400  # ceiling if an odd layout never terminates

_STATUS_COLORS = {
    "hero": QColor(196, 92, 38),
    "keep": QColor(45, 106, 79),
    "skip": QColor(70, 100, 140),  # Ignore: distinct from unreviewed
    "unreviewed": QColor(95, 95, 90),
}
# Ignore is a decision; unreviewed is not. Height + hatch, not colour alone.
_BAR_HEIGHTS = {"skip": 9, "unreviewed": 4}
_BAR_DEFAULT_HEIGHT = 6
_BAR_MAX_HEIGHT = max(*_BAR_HEIGHTS.values(), _BAR_DEFAULT_HEIGHT)
_SKIP_TROUGH = QColor(26, 36, 50)

_PROCESSED_TINT_ALPHA = 72  # rating wash; distinct from missing-file grey
_MISSING_SCRIM = QColor(0, 0, 0, 110)
_MISSING_BAND = QColor(72, 72, 72)
_CHIP_BG = QColor(0, 0, 0, 175)

_PLACEHOLDER_CACHE: OrderedDict[tuple, QPixmap] = OrderedDict()


class _PlaylistList(QListWidget):
    """Vertical tiles with Explorer-like range select (Shift+drag)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._drag_anchor = -1

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            hit = self.indexAt(event.position().toPoint())
            mods = event.modifiers()
            if mods & Qt.ShiftModifier:
                if self._drag_anchor < 0:
                    self._drag_anchor = max(0, self.currentRow())
            elif hit.isValid():
                self._drag_anchor = hit.row()
            else:
                self._drag_anchor = -1
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if event.buttons() & Qt.LeftButton and (
            event.modifiers() & Qt.ShiftModifier
        ):
            hit = self.indexAt(event.position().toPoint())
            if hit.isValid() and self._drag_anchor >= 0:
                self._select_span(
                    self._drag_anchor,
                    hit.row(),
                    additive=bool(event.modifiers() & Qt.ControlModifier),
                )
                self.selectionModel().setCurrentIndex(
                    hit, QItemSelectionModel.NoUpdate
                )
                return
        super().mouseMoveEvent(event)

    def _select_span(self, a: int, b: int, *, additive: bool) -> None:
        count = self.count()
        if count <= 0:
            return
        lo = max(0, min(a, b, count - 1))
        hi = max(0, min(max(a, b), count - 1))
        model = self.model()
        span = QItemSelection(model.index(lo, 0), model.index(hi, 0))
        flags = (
            QItemSelectionModel.Select
            if additive
            else QItemSelectionModel.ClearAndSelect
        )
        self.selectionModel().select(span, flags)


@dataclass(frozen=True)
class _TileSpec:
    """Everything painted on top of a tile, independent of the imagery."""

    badge: str
    status: str
    processed: bool
    offline: bool
    duration: str
    draft_accents: frozenset[str] = frozenset()


def _kind_badge(item: MediaItem) -> str:
    if item.is_segment:
        if item.extract_kind == "audio" or item.media_kind == "audio":
            return "AUDIO"
        return "VIDEO"
    if item.media_kind == "audio":
        return "AUD"
    if item.media_kind == "image":
        return "IMG"
    if item.media_kind == "caption":
        return "CAP"
    return "VID"


def _draft_accents(item: MediaItem) -> frozenset[str]:
    accents: set[str] = set()
    if item.draft_hero:
        accents.add("hero")
    if item.draft_keep:
        accents.add("keep")
    return frozenset(accents)


def _tile_spec(item: MediaItem, *, offline: bool) -> _TileSpec:
    return _TileSpec(
        badge=_kind_badge(item),
        status=item.status,
        processed=item.is_processed,
        offline=offline,
        duration=_fmt_duration(item.segment_duration_sec),
        draft_accents=_draft_accents(item),
    )


def _small_bold_font(painter: QPainter, points: int) -> None:
    font = painter.font()
    font.setBold(True)
    font.setPointSize(points)
    painter.setFont(font)


def _paint_barber_pole(painter: QPainter, rect: QRect, colors: list[QColor]) -> None:
    """Diagonal candy-stripe bands (barber-pole) across the status bar."""
    if not colors:
        return
    painter.save()
    painter.setClipRect(rect)
    painter.fillRect(rect, _SKIP_TROUGH)
    painter.setPen(Qt.NoPen)
    stripe = max(5, rect.height())
    # Walk far enough that every diagonal covers the clipped bar.
    x = -rect.height()
    i = 0
    while x < rect.width() + rect.height():
        color = colors[i % len(colors)]
        painter.setBrush(QBrush(color))
        painter.drawPolygon(
            QPolygon(
                [
                    QPoint(rect.left() + x, rect.top()),
                    QPoint(rect.left() + x + stripe, rect.top()),
                    QPoint(rect.left() + x + stripe - rect.height(), rect.bottom() + 1),
                    QPoint(rect.left() + x - rect.height(), rect.bottom() + 1),
                ]
            )
        )
        x += stripe
        i += 1
    painter.restore()


def _paint_status_bar(
    painter: QPainter, status: str, accents: frozenset[str] = frozenset()
) -> None:
    height = _BAR_HEIGHTS.get(status, _BAR_DEFAULT_HEIGHT)
    if status == "skip" and accents:
        height = _BAR_HEIGHTS["skip"]
    rect = QRect(0, _THUMB - height, _THUMB, height)
    color = _STATUS_COLORS.get(status, _STATUS_COLORS["unreviewed"])
    if status == "skip" and accents:
        # Ignore + pending crop ratings: grey with keep green / hero orange.
        band_colors = [_STATUS_COLORS["skip"]]
        if "keep" in accents:
            band_colors.append(_STATUS_COLORS["keep"])
        if "hero" in accents:
            band_colors.append(_STATUS_COLORS["hero"])
        _paint_barber_pole(painter, rect, band_colors)
    elif status == "skip":
        painter.fillRect(rect, _SKIP_TROUGH)
        painter.fillRect(rect, QBrush(color, Qt.BDiagPattern))
        painter.fillRect(QRect(0, rect.top(), _THUMB, 2), color)  # cap so hatch still reads as a bar
    else:
        painter.fillRect(rect, color)


def _paint_processed_tint(painter: QPainter, status: str) -> None:
    """Light wash in the clip's rating color — readable at a distance, not a label."""
    base = QColor(_STATUS_COLORS.get(status, _STATUS_COLORS["unreviewed"]))
    tint = QColor(base.red(), base.green(), base.blue(), _PROCESSED_TINT_ALPHA)
    painter.fillRect(0, 0, _THUMB, _THUMB, tint)


def _paint_duration(painter: QPainter, text: str) -> None:
    if not text:
        return
    _small_bold_font(painter, 7)
    height = 13
    width = min(_THUMB - 4, painter.fontMetrics().horizontalAdvance(text) + 8)
    rect = QRect(
        _THUMB - width - 2, _THUMB - _BAR_MAX_HEIGHT - height - 2, width, height  # above tallest bar
    )
    painter.fillRect(rect, _CHIP_BG)
    painter.setPen(QColor(235, 235, 235))
    painter.drawText(rect, Qt.AlignCenter, text)


def _paint_missing(painter: QPainter) -> None:
    """Grey dim + band. Replaces the duration chip rather than crowding it."""
    painter.fillRect(0, 0, _THUMB, _THUMB, _MISSING_SCRIM)
    height = 14
    rect = QRect(0, _THUMB - _BAR_MAX_HEIGHT - height - 1, _THUMB, height)
    painter.fillRect(rect, _MISSING_BAND)
    painter.setPen(QColor(210, 210, 210))
    _small_bold_font(painter, 7)
    painter.drawText(rect, Qt.AlignCenter, "MISSING")


def _base_pixmap(source: QPixmap | None, badge: str) -> QPixmap:
    """Undecorated tile art: the poster, or a badge-lettered blank."""
    if source is None:
        pix = QPixmap(_THUMB, _THUMB)
        pix.fill(QColor(34, 34, 34))
        painter = QPainter(pix)
        painter.setPen(QColor(200, 200, 200))
        _small_bold_font(painter, 11)
        painter.drawText(pix.rect(), Qt.AlignCenter, badge)
        painter.end()
        return pix
    if source.width() == _THUMB and source.height() == _THUMB:
        return source.copy()
    scaled = source.scaled(
        _THUMB, _THUMB, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation
    )
    x = max(0, (scaled.width() - _THUMB) // 2)
    y = max(0, (scaled.height() - _THUMB) // 2)
    return scaled.copy(x, y, _THUMB, _THUMB)


def _compose_tile(source: QPixmap | None, spec: _TileSpec) -> QPixmap:
    pix = _base_pixmap(source, spec.badge)
    painter = QPainter(pix)
    if source is not None:
        painter.setPen(QColor(255, 255, 255))  # corner badge; blanks already letter the middle
        _small_bold_font(painter, 8)
        painter.drawText(4, 14, spec.badge)
    if spec.processed:
        _paint_processed_tint(painter, spec.status)
    if spec.offline:
        _paint_missing(painter)
    else:
        _paint_duration(painter, spec.duration)
    _paint_status_bar(painter, spec.status, spec.draft_accents)
    painter.end()
    return pix


def _placeholder_pixmap(spec: _TileSpec) -> QPixmap:
    """Cached blank tile — a pure function of the spec, so worth memoising."""
    cached = _PLACEHOLDER_CACHE.get(spec)
    if cached is not None:
        _PLACEHOLDER_CACHE.move_to_end(spec)
        return cached
    pix = _compose_tile(None, spec)
    _PLACEHOLDER_CACHE[spec] = pix
    while len(_PLACEHOLDER_CACHE) > _PLACEHOLDER_CACHE_CAP:
        _PLACEHOLDER_CACHE.popitem(last=False)
    return pix


def _thumb_pixmap(image: QImage) -> QPixmap | None:
    """Downscale an arriving poster to tile size before it enters the LRU."""
    if image.isNull():
        return None
    if image.width() != _THUMB or image.height() != _THUMB:
        image = image.scaled(
            _THUMB, _THUMB, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation
        )
        x = max(0, (image.width() - _THUMB) // 2)
        y = max(0, (image.height() - _THUMB) // 2)
        image = image.copy(x, y, _THUMB, _THUMB)
    pix = QPixmap.fromImage(image)
    return None if pix.isNull() else pix


def _job_kind(item: MediaItem) -> str:
    """Which worker path a row needs — or just an availability probe.

    Audio keeps its AUD placeholder. Without ffmpeg there is no frame grab.
    """
    if item.media_kind == "image":
        return KIND_IMAGE
    if item.media_kind in ("audio", "caption"):
        return KIND_PROBE
    if item.is_segment and item.extract_kind == "audio":
        return KIND_PROBE
    return KIND_POSTER if ffmpeg_available() else KIND_PROBE


class MediaFilmstrip(QWidget):
    """Vertical list of filtered media tiles; emits selection by index."""

    index_activated = Signal(int)
    selection_changed = Signal(list)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[MediaItem] = []
        self._keys: list[str] = []
        self._rows_by_key: dict[str, list[int]] = {}
        self._suppress = False
        self._generation = 0
        self._thumb_cache: OrderedDict[str, QPixmap] = OrderedDict()  # keyed by path+stat
        self._offline: set[str] = set()  # cleared each generation so volumes/ffmpeg get another try
        self._resolved: set[str] = set()

        self._service = ThumbnailService(self)
        self._service.ready.connect(self._on_thumb_ready)

        self._scroll_timer = QTimer(self)
        self._scroll_timer.setSingleShot(True)
        self._scroll_timer.setInterval(_SCROLL_DEBOUNCE_MS)
        self._scroll_timer.timeout.connect(self._scan_window)

        self.list = _PlaylistList()
        self.list.setViewMode(QListWidget.IconMode)
        self.list.setFlow(QListWidget.TopToBottom)
        self.list.setWrapping(False)
        self.list.setResizeMode(QListWidget.Adjust)
        self.list.setMovement(QListWidget.Static)
        self.list.setIconSize(QSize(_THUMB, _THUMB))
        self.list.setSpacing(4)
        self.list.setUniformItemSizes(True)
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.setSelectionRectVisible(True)
        self.list.setDragEnabled(False)
        self.list.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.list.setWordWrap(True)
        self.list.setMinimumWidth(_THUMB + 28)
        self.list.setMaximumWidth(_THUMB + 48)
        self.list.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        self.list.setStyleSheet(
            """
            QListWidget {
                background: transparent;
                border: none;
                outline: none;
            }
            QListWidget::item {
                color: #c8c8c8;
                padding: 3px;
                border: 2px solid transparent;
                border-radius: 4px;
                background: transparent;
            }
            QListWidget::item:selected {
                color: #ffffff;
                background: #1b4332;
                border: 2px solid #95d5b2;
            }
            QListWidget::item:hover:!selected {
                background: #3a3a3a;
                border: 2px solid #555;
            }
            """
        )
        self.list.currentRowChanged.connect(self._on_row)
        self.list.itemSelectionChanged.connect(self._on_selection_changed)
        self.list.verticalScrollBar().valueChanged.connect(self._on_scrolled)

        self._empty_hint = QLabel(
            "Drop folders or files here\n\nor Add media above."
        )
        self._empty_hint.setObjectName("filmstripEmptyHint")
        self._empty_hint.setWordWrap(True)
        self._empty_hint.setAlignment(Qt.AlignCenter)
        self._empty_hint.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._empty_hint.setStyleSheet(
            """
            QLabel#filmstripEmptyHint {
                color: #bbb;
                padding: 12px 8px;
                border: 2px dashed #555;
                border-radius: 6px;
                background: #242424;
            }
            """
        )

        self._pages = QStackedWidget()
        self._pages.setObjectName("filmstripPages")
        self._pages.setMinimumWidth(_THUMB + 28)
        self._pages.setMaximumWidth(_THUMB + 48)
        self._pages.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        self._pages.addWidget(self._empty_hint)
        self._pages.addWidget(self.list)

        self._catalog_empty = False
        self._sync_empty_page()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._pages)

    def set_cache_dir(self, catalog_dir: Path | str | None) -> None:
        """Point the on-disk poster cache at the open catalog's folder."""
        self._thumb_cache.clear()
        self._service.set_cache_dir(catalog_dir)
        self._generation = self._service.generation
        self._offline.clear()
        self._resolved.clear()

    def shutdown(self) -> None:
        self._scroll_timer.stop()
        self._service.shutdown()

    def set_catalog_empty(self, empty: bool) -> None:
        """Show the drop hint only when the catalog has no media at all."""
        self._catalog_empty = empty
        self._sync_empty_page()

    def is_empty_hint_visible(self) -> bool:
        return self._pages.currentWidget() is self._empty_hint

    def _sync_empty_page(self) -> None:
        if self._catalog_empty and not self._items:
            self._pages.setCurrentWidget(self._empty_hint)
        else:
            self._pages.setCurrentWidget(self.list)

    def selected_rows(self) -> list[int]:
        rows = sorted(idx.row() for idx in self.list.selectedIndexes())
        return [row for row in rows if 0 <= row < len(self._items)]

    def set_items(self, items: list[MediaItem], current_index: int) -> None:
        self._generation = self._service.new_generation()
        self._items = list(items)
        self._offline.clear()
        self._resolved.clear()
        self._keys = [self._key_for(item) for item in self._items]
        self._rows_by_key = {}
        for row, key in enumerate(self._keys):
            self._rows_by_key.setdefault(key, []).append(row)

        self._suppress = True
        self.list._drag_anchor = -1
        self.list.clear()
        for row, item in enumerate(self._items):
            spec = _tile_spec(item, offline=False)
            source = self._cache_get(self._keys[row])
            entry = QListWidgetItem(
                QIcon(
                    _compose_tile(source, spec)
                    if source is not None
                    else _placeholder_pixmap(spec)
                ),
                _label(item),
            )
            entry.setData(Qt.UserRole, item.path)
            entry.setSizeHint(QSize(_THUMB + 12, _THUMB + 36))
            self.list.addItem(entry)
        if self._items:
            row = max(0, min(current_index, len(self._items) - 1))
            self.list.setCurrentRow(row)
            self.list.scrollToItem(self.list.item(row))
        self._suppress = False
        self._emit_selection()
        self._sync_empty_page()
        QTimer.singleShot(0, self._scan_window)  # layout is not final until the event loop turns

    def set_current_index(self, index: int) -> None:
        if not self._items:
            return
        row = max(0, min(index, len(self._items) - 1))
        multi = len(self.selected_rows()) > 1
        target = self.list.item(row)
        # ExtendedSelection + ClearAndSelect would wipe a Ctrl/Shift range.
        if self.list.currentRow() == row and (
            multi or (target is not None and target.isSelected())
        ):
            self.list.scrollToItem(target)
            self._schedule_scan()
            return
        self._suppress = True
        idx = self.list.model().index(row, 0)
        flags = (
            QItemSelectionModel.NoUpdate
            if multi
            else QItemSelectionModel.ClearAndSelect
        )
        self.list.selectionModel().setCurrentIndex(idx, flags)
        self.list.scrollToItem(target)
        self._suppress = False
        self._schedule_scan()

    def select_all(self) -> None:
        if not self._items:
            return
        self.list.selectAll()

    def focus_list(self) -> None:
        """Give keyboard focus to the playlist; ensure a row is current."""
        if not self._items:
            return
        if self.list.currentRow() < 0:
            self.list.setCurrentRow(0)
        self.list.setFocus()

    def update_item_at(self, index: int, item: MediaItem) -> None:
        """Refresh one tile (status bar / label) without rebuilding the list."""
        if index < 0 or index >= len(self._items):
            return
        self._items[index] = item
        entry = self.list.item(index)
        if entry is None:
            return
        key = self._key_for(item)  # can change when a crop is materialized in-place
        if key != self._keys[index]:
            self._rebind_key(index, key)
            self._schedule_scan()
        spec = self._spec_for(index)
        entry.setText(_label(item))
        entry.setIcon(QIcon(self._tile_pixmap(index, spec)))
        entry.setData(Qt.UserRole, item.path)

    def _key_for(self, item: MediaItem) -> str:
        return cache_key(
            item.path, item.file_size, item.date_modified, item.in_ms
        )

    def _spec_for(self, row: int) -> _TileSpec:
        return _tile_spec(
            self._items[row], offline=self._keys[row] in self._offline
        )

    def _tile_pixmap(self, row: int, spec: _TileSpec) -> QPixmap:
        source = self._cache_get(self._keys[row])
        if source is None:
            return _placeholder_pixmap(spec)
        return _compose_tile(source, spec)

    def _repaint_row(self, row: int) -> None:
        entry = self.list.item(row)
        if entry is None:
            return
        spec = self._spec_for(row)
        entry.setIcon(QIcon(self._tile_pixmap(row, spec)))

    def _rebind_key(self, row: int, key: str) -> None:
        old = self._keys[row]
        rows = self._rows_by_key.get(old)
        if rows and row in rows:
            rows.remove(row)
            if not rows:
                del self._rows_by_key[old]
        self._keys[row] = key
        self._rows_by_key.setdefault(key, []).append(row)

    def _cache_get(self, key: str) -> QPixmap | None:
        pix = self._thumb_cache.get(key)
        if pix is None:
            return None
        self._thumb_cache.move_to_end(key)
        return pix

    def _cache_put(self, key: str, pix: QPixmap) -> None:
        if key in self._thumb_cache:
            self._thumb_cache.move_to_end(key)
        self._thumb_cache[key] = pix
        while len(self._thumb_cache) > _THUMB_CACHE_CAP:
            self._thumb_cache.popitem(last=False)

    def _on_scrolled(self, _value: int) -> None:
        self._schedule_scan()

    def _schedule_scan(self) -> None:
        self._scroll_timer.start()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._schedule_scan()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._schedule_scan()

    def _visible_range(self) -> tuple[int, int]:
        count = len(self._items)
        if count == 0:
            return 0, -1
        rect = self.list.viewport().rect()
        first = self._row_at_top(rect, count)
        last = first
        walked = 0
        for row in range(first, count):
            entry = self.list.item(row)
            if entry is None:
                break
            if self.list.visualItemRect(entry).top() > rect.bottom():
                break
            last = row
            walked += 1
            if walked >= _MAX_VISIBLE_WALK:
                break
        return first, last

    def _row_at_top(self, rect: QRect, count: int) -> int:
        centre_x = rect.center().x()
        for offset in (1, 6, 14):  # top edge can land in inter-item spacing
            index = self.list.indexAt(QPoint(centre_x, rect.top() + offset))
            if index.isValid():
                return max(0, index.row())
        bar = self.list.verticalScrollBar()
        span = max(1, bar.maximum() - bar.minimum() + bar.pageStep())
        fraction = (bar.value() - bar.minimum()) / span
        return max(0, min(count - 1, int(count * fraction)))

    def _scan_window(self) -> None:
        """Enqueue work for the viewport plus its prefetch margin."""
        if not self._items or not self.isVisible():
            return
        first, last = self._visible_range()
        if last < first:
            return
        low = max(0, first - _PREFETCH_ROWS)
        high = min(len(self._items) - 1, last + _PREFETCH_ROWS)
        requests: list[ThumbRequest] = []
        seen: set[str] = set()
        for row in range(low, high + 1):
            key = self._keys[row]
            if key in seen or key in self._resolved:
                continue
            if self._cache_get(key) is not None:
                continue
            seen.add(key)
            item = self._items[row]
            requests.append(
                ThumbRequest(
                    key=key,
                    path=item.path,
                    kind=_job_kind(item),
                    generation=self._generation,
                    seek_sec=poster_seek_sec(item.duration_sec, item.in_ms),
                )
            )
        if requests:
            self._service.request(requests)

    def _on_thumb_ready(
        self, generation: int, key: str, image: object, available: bool
    ) -> None:
        if generation != self._generation:
            return
        self._resolved.add(key)
        if not available:
            self._offline.add(key)
        elif isinstance(image, QImage):
            pix = _thumb_pixmap(image)
            if pix is not None:
                self._cache_put(key, pix)
        for row in self._rows_by_key.get(key, ()):
            if 0 <= row < len(self._items):
                self._repaint_row(row)

    def _emit_selection(self) -> None:
        self.selection_changed.emit(self.selected_rows())

    def _on_selection_changed(self) -> None:
        if self._suppress:
            return
        self._emit_selection()

    def _on_row(self, row: int) -> None:
        if self._suppress or row < 0:
            return
        self.index_activated.emit(row)


def _label(item: MediaItem) -> str:
    label = item.display_name
    return label if len(label) <= 22 else label[:19] + "…"
