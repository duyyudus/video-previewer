"""Custom delegate: paints one video tile (thumbnail + filename).

Only visible items are painted (QListView virtualizes), and decoded
thumbnails are kept in a small LRU pixmap cache — decoded at tile size —
so scrolling never hits disk more than once per video.
"""

from __future__ import annotations

from collections import OrderedDict

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFontMetrics,
    QImageReader,
    QPainter,
    QPen,
    QPolygon,
    QPixmap,
)
from PySide6.QtWidgets import QStyle, QStyledItemDelegate

from .. import config
from ..models.video_model import VideoModel

_TILE_BG = QColor(28, 28, 34)
_TILE_BORDER = QColor(60, 60, 70)
_PLACEHOLDER_BG = QColor(38, 38, 46)
_PLACEHOLDER_GLYPH = QColor(110, 110, 125)
_NAME_COLOR = QColor(225, 225, 232)
_NAME_COLOR_DIM = QColor(150, 150, 160)
_SELECTION_RING = QColor(70, 140, 230)
_SELECTION_FILL = QColor(70, 140, 230, 36)

_PIXMAP_CACHE_LIMIT = 256
# Decoded pixmaps are cached per *quantized* tile width so a window resize
# does not invalidate every entry, while keeping the cache small and bounded.
_PIXMAP_SIZE_BUCKET = 32


class VideoDelegate(QStyledItemDelegate):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._pixmaps: OrderedDict[tuple[str, int], QPixmap] = OrderedDict()
        # Common thumbnail height of all tiles, and the widest a tile may get.
        self._image_height = max(1, int(config.CELL_WIDTH * config.CELL_ASPECT))
        self._max_width: int | None = None
        # Tile size per shape: a layout asks for every row's size, and a
        # folder holds few distinct shapes.
        self._sizes: dict[float | None, QSize] = {}

    # -- sizing ---------------------------------------------------------------

    def set_tile_metrics(self, image_height: int, max_width: int) -> bool:
        """Set the common thumbnail height and width cap; True if changed."""
        metrics = (max(1, image_height), max(1, max_width))
        if metrics == (self._image_height, self._max_width):
            return False
        self._image_height, self._max_width = metrics
        self._sizes.clear()
        return True

    def tile_width(self, aspect: float | None) -> int:
        """Tile width for a video of shape *aspect* (None: standard tile)."""
        if not aspect:
            aspect = 1.0 / config.CELL_ASPECT
        aspect = max(config.MIN_TILE_ASPECT, min(config.MAX_TILE_ASPECT, aspect))
        width = max(1, round(self._image_height * aspect))
        return width if self._max_width is None else min(width, self._max_width)

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        aspect = index.data(VideoModel.AspectRole)
        size = self._sizes.get(aspect)
        if size is None:
            size = self._sizes[aspect] = QSize(
                self.tile_width(aspect), self._image_height + config.FILENAME_ROW
            )
        return size

    # -- painting ---------------------------------------------------------------

    def paint(self, painter: QPainter, option, index) -> None:
        item_rect = QRect(option.rect)
        img_rect = QRect(
            item_rect.left(),
            item_rect.top(),
            item_rect.width(),
            max(1, item_rect.height() - config.FILENAME_ROW),
        )
        name_rect = item_rect.adjusted(2, img_rect.height() + 2, -2, 0)

        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        # Tile background
        painter.setPen(QPen(_TILE_BORDER, 1))
        painter.setBrush(_TILE_BG)
        painter.drawRoundedRect(item_rect, 8, 8)

        thumb_path = index.data(VideoModel.ThumbnailPathRole)
        ready = bool(index.data(VideoModel.ThumbReadyRole))
        if ready and thumb_path:
            pix = self._load_pixmap(str(thumb_path), img_rect.size())
            if not pix.isNull():
                painter.setClipRect(img_rect)
                painter.drawPixmap(img_rect, pix, cover_source(pix, img_rect))
                painter.setClipping(False)
        else:
            self._paint_placeholder(painter, img_rect)

        # Selection ring: the grid is the only place a tile can be
        # selected, so a clear accent border + tint marks the action target.
        if option.state & QStyle.StateFlag.State_Selected:
            # drawRoundedRect() strokes AND fills with the current brush —
            # without NoBrush the leftover tile-background fill would paint
            # an opaque card over the thumbnail we just drew.
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(_SELECTION_FILL, 6))
            painter.drawRoundedRect(item_rect.adjusted(3, 3, -3, -3), 6, 6)
            painter.setPen(QPen(_SELECTION_RING, 2))
            painter.drawRoundedRect(item_rect.adjusted(1, 1, -1, -1), 7, 7)

        # Filename
        filename = str(index.data(VideoModel.FilenameRole) or "")
        font = option.font
        font.setPointSizeF(font.pointSizeF() - 0.5)
        painter.setFont(font)
        fm = QFontMetrics(font)
        text = fm.elidedText(filename, Qt.TextElideMode.ElideMiddle, name_rect.width())
        painter.setPen(_NAME_COLOR if ready else _NAME_COLOR_DIM)
        painter.drawText(
            name_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text
        )

    # -- helpers ------------------------------------------------------------------

    def _paint_placeholder(self, painter: QPainter, img_rect: QRect) -> None:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_PLACEHOLDER_BG)
        painter.drawRect(img_rect)
        # centered "play" glyph
        side = min(img_rect.width(), img_rect.height()) // 5
        cx, cy = img_rect.center().x(), img_rect.center().y()
        painter.setBrush(_PLACEHOLDER_GLYPH)
        tri = QPolygon(
            [
                QPoint(cx - side // 2, cy - side // 2),
                QPoint(cx - side // 2, cy + side // 2),
                QPoint(cx + side // 2, cy),
            ]
        )
        painter.drawPolygon(tri)

    def _load_pixmap(self, path: str, tile: QSize) -> QPixmap:
        """Decode *path* at (roughly) tile size and LRU-cache it.

        ``QImageReader.setScaledSize`` lets the JPEG decoder downscale
        during decode (DCT scaling) instead of handing the GUI thread a
        full 320 px bitmap per tile, which roughly halves the resident
        memory of the LRU. The cache key carries a quantized tile width so
        resizing does not thrash it; ``cover_source`` center-crops the
        aspect-preserving result exactly as it would the full-size one.
        """
        bucket = max(
            _PIXMAP_SIZE_BUCKET,
            -(-max(tile.width(), 1) // _PIXMAP_SIZE_BUCKET) * _PIXMAP_SIZE_BUCKET,
        )
        key = (path, bucket)
        pix = self._pixmaps.get(key)
        if pix is not None:
            self._pixmaps.move_to_end(key)
            return pix
        pix = self._decode(path, bucket)
        if pix.isNull():
            return pix  # don't cache failures
        self._pixmaps[key] = pix
        self._pixmaps.move_to_end(key)
        while len(self._pixmaps) > _PIXMAP_CACHE_LIMIT:
            self._pixmaps.popitem(last=False)
        return pix

    @staticmethod
    def _decode(path: str, bucket: int) -> QPixmap:
        reader = QImageReader(path)
        source = reader.size()
        if source.isValid() and source.width() > bucket:
            height = max(1, round(source.height() * bucket / source.width()))
            reader.setScaledSize(QSize(bucket, height))
        image = reader.read()
        if image.isNull():
            return QPixmap()
        return QPixmap.fromImage(image)

    def forget_pixmap(self, path: str) -> None:
        """Drop decoded copies of *path* (its JPEG may have been rewritten)."""
        for key in [k for k in self._pixmaps if k[0] == path]:
            del self._pixmaps[key]

    def clear_pixmap_cache(self) -> None:
        self._pixmaps.clear()


def cover_source(pix: QPixmap, dst: QRect) -> QRect:
    """Source rect of *pix* that covers *dst* 1:1 after scaling (center crop)."""
    sw, sh = pix.width(), pix.height()
    dw, dh = dst.width(), dst.height()
    if sw <= 0 or sh <= 0 or dw <= 0 or dh <= 0:
        return QRect()
    scale = max(dw / sw, dh / sh)
    crop_w = max(1, int(dw / scale))
    crop_h = max(1, int(dh / scale))
    x = (sw - crop_w) // 2
    y = (sh - crop_h) // 2
    return QRect(x, y, crop_w, crop_h)
