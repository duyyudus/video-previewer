"""Variable-width tiles: one common height, width follows the video's shape."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QImage, QWheelEvent
from PySide6.QtWidgets import QApplication

from video_previewer import config
from video_previewer.cache.cache import ThumbnailCache
from video_previewer.cache.database import Database
from video_previewer.media import metadata, thumbnailer
from video_previewer.media.thumbnailer import ExtractOutcome
from video_previewer.models.video_item import VideoItem
from video_previewer.models.video_model import VideoModel
from video_previewer.ui.main_window import MainWindow
from video_previewer.ui.video_grid import TILE_SCALE_MAX, TILE_SCALE_MIN, VideoGrid
from video_previewer.workers.thumbnail_worker import ThumbnailQueue, ThumbSignals, _ThumbJob
from conftest import HAS_FFMPEG, make_video, pump

THUMB = Path("/t/x.jpg")


def _item(i: int, aspect: float | None = None) -> VideoItem:
    item = VideoItem(Path(f"/v/{i:04d}.mp4"), 10, 1.0)
    return item if aspect is None else item.with_thumbnail(THUMB, aspect)


def _grid(qapp, items: list[VideoItem], width: int = 1000) -> tuple[VideoGrid, VideoModel]:
    model = VideoModel()
    model.add_items(items)
    grid = VideoGrid(model)
    grid.resize(width, 500)
    grid.show()
    qapp.processEvents()
    return grid, model


def test_widths_follow_aspect_at_one_height(qapp):
    grid, model = _grid(qapp, [_item(0, 16 / 9), _item(1, 9 / 16), _item(2, 1.0), _item(3)])
    rects = [grid.visualRect(model.index(r)) for r in range(4)]
    assert len({r.height() for r in rects}) == 1
    image_height = rects[0].height() - config.FILENAME_ROW
    for rect, aspect in zip(rects, (16 / 9, 9 / 16, 1.0, 16 / 9)):
        assert rect.width() == pytest.approx(image_height * aspect, abs=1)
    # Same row, separated by exactly the configured gutter.
    assert rects[1].left() - rects[0].right() - 1 == config.GRID_SPACING


def test_extreme_shapes_are_clamped(qapp):
    grid, model = _grid(qapp, [_item(0, 0.01), _item(1, 100.0)], width=400)
    narrow, wide = (grid.visualRect(model.index(r)) for r in range(2))
    image_height = narrow.height() - config.FILENAME_ROW
    assert narrow.width() == pytest.approx(image_height * config.MIN_TILE_ASPECT, abs=1)
    assert wide.right() < grid.viewport().width()


@pytest.mark.parametrize("width", range(500, 1700, 97))
def test_standard_tiles_still_fill_the_columns(qapp, width):
    grid, model = _grid(qapp, [_item(i) for i in range(60)], width=width)
    view = grid.viewport().width()
    top = grid.visualRect(model.index(0)).top()
    per_row = sum(grid.visualRect(model.index(r)).top() == top for r in range(60))
    assert per_row == view // (config.CELL_WIDTH + config.GRID_SPACING)


def test_late_aspect_reflows_the_neighbours(qapp):
    grid, model = _grid(qapp, [_item(0), _item(1)])
    before = grid.visualRect(model.index(1)).left()
    model.update_item(0, _item(0, 9 / 16))
    assert pump(qapp, lambda: grid.visualRect(model.index(1)).left() < before, timeout=5)


def test_unchanged_width_does_not_reflow(qapp):
    grid, model = _grid(qapp, [_item(0), _item(1)])
    model.update_item(0, _item(0, 16 / 9))
    assert not grid._reflow.isActive()


def test_reflow_keeps_the_scrolled_position(qapp):
    grid, model = _grid(qapp, [_item(i) for i in range(400)])
    bar = grid.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    anchor = grid.indexAt(QPoint(config.GRID_SPACING + 1, config.GRID_SPACING + 1))
    assert anchor.isValid()
    row, top = anchor.row(), grid.visualRect(anchor).top()
    for r in range(0, row, 2):  # everything above gets narrower
        model.update_item(r, _item(r, 9 / 16))
    grid._reflow_tiles()
    assert grid.visualRect(model.index(row)).top() == pytest.approx(top, abs=1)


@pytest.fixture
def db(cache_dir):
    d = Database(cache_dir / "metadata.sqlite")
    yield d
    d.close()


def test_aspect_survives_store_hydrate_and_rename(db):
    cache = ThumbnailCache(db)
    old, new = _item(0), _item(1)
    thumb = cache.thumbnail_path_for(old.vid)
    thumb.write_bytes(b"jpeg")
    cache.store(old, thumb, 1000, 1920, 1080, "h264", 0.5625)
    assert cache.hydrate(old).display_aspect == 0.5625  # beats the coded size
    cache.rename(old, new)
    assert cache.hydrate(new).aspect == 0.5625


def test_old_cache_row_is_measured_without_ffmpeg(qapp, db, tmp_path, monkeypatch):
    """Rows cached before shapes were recorded are backfilled from the JPEG."""
    def boom(*args, **kwargs):
        raise AssertionError("a cached thumbnail must not touch ffmpeg")

    monkeypatch.setattr(
        metadata, "probe_video",
        lambda path: metadata.ProbeResult(1000, 90, 160, "h264"),
    )
    monkeypatch.setattr(thumbnailer, "extract_thumbnail", boom)
    video = tmp_path / "a.mp4"
    video.write_bytes(b"x")
    item = VideoItem(video, 1, 1.0)
    cache = ThumbnailCache(db)
    thumb = cache.thumbnail_path_for(item.vid)
    image = QImage(90, 160, QImage.Format.Format_RGB32)
    image.fill(0)
    assert image.save(str(thumb))
    cache.store(item, thumb, 1000, 1920, 1080, "h264")

    signals = ThumbSignals()
    ready: list[VideoItem] = []
    signals.ready.connect(ready.append)
    _ThumbJob(cache.hydrate(item), db, cache, signals).run()
    assert ready[0].aspect == pytest.approx(90 / 160)
    assert db.get_video(item.vid).aspect == pytest.approx(90 / 160)
    assert db.get_video(item.vid).duration_ms == 1000


def _anamorphic_with_old_thumb(db, tmp_path) -> tuple[ThumbnailCache, VideoItem, Path]:
    """A 9:16 video coded as 16:9, with the stretched JPEG of older versions."""
    video = tmp_path / "tall.mp4"
    subprocess.run(
        [config.ffmpeg_path(), "-v", "error", "-f", "lavfi",
         "-i", "testsrc=duration=1:size=320x180:rate=24", "-vf", "setsar=81/256",
         "-c:v", "libx264", "-preset", "ultrafast", str(video)],
        check=True, capture_output=True, timeout=60,
    )
    st = video.stat()
    item = VideoItem(video, st.st_size, st.st_mtime)
    cache = ThumbnailCache(db)
    thumb = cache.thumbnail_path_for(item.vid)
    image = QImage(320, 180, QImage.Format.Format_RGB32)
    image.fill(0)
    assert image.save(str(thumb))
    cache.store(item, thumb, 1000, 320, 180, "h264")
    return cache, item, thumb


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe not available")
def test_old_stretched_thumbnail_is_regenerated(qapp, db, tmp_path):
    cache, item, thumb = _anamorphic_with_old_thumb(db, tmp_path)
    signals = ThumbSignals()
    ready: list[VideoItem] = []
    signals.ready.connect(ready.append)
    _ThumbJob(cache.hydrate(item), db, cache, signals).run()
    assert ready[0].aspect == pytest.approx(9 / 16, rel=0.01)
    assert thumbnailer.thumbnail_aspect(thumb) == pytest.approx(9 / 16, rel=0.01)
    assert db.get_video(item.vid).aspect == pytest.approx(9 / 16, rel=0.01)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe not available")
def test_failed_regeneration_keeps_the_old_thumbnail(qapp, db, tmp_path, monkeypatch):
    cache, item, thumb = _anamorphic_with_old_thumb(db, tmp_path)
    monkeypatch.setattr(
        thumbnailer, "extract_thumbnail", lambda *a, **k: ExtractOutcome.FAILED
    )
    signals = ThumbSignals()
    ready: list[VideoItem] = []
    signals.ready.connect(ready.append)
    _ThumbJob(cache.hydrate(item), db, cache, signals).run()
    assert ready[0].thumb_ready and thumb.exists()
    row = db.get_video(item.vid)
    assert not row.failed and row.aspect is None  # retried next launch


def test_unverified_shapes_are_reset_once(cache_dir):
    path = cache_dir / "v0.sqlite"
    d = Database(path)
    d.upsert_video("v", "/v/a.mp4", 1, 1.0, "/t/v.jpg", aspect=1.78)
    d._conn.execute("PRAGMA user_version = 0")
    d._conn.commit()
    d.close()
    d = Database(path)
    assert d.get_video("v").aspect is None
    d.upsert_video("v", "/v/a.mp4", 1, 1.0, "/t/v.jpg", aspect=0.5625)
    d.close()
    d = Database(path)
    assert d.get_video("v").aspect == 0.5625
    d.close()


def test_rewritten_thumbnail_is_decoded_again(qapp, tmp_path):
    grid, _ = _grid(qapp, [_item(0)])
    path = tmp_path / "t.png"
    image = QImage(64, 64, QImage.Format.Format_RGB32)
    colors = []
    for color in (0xFFFF0000, 0xFF0000FF):
        image.fill(color)
        assert image.save(str(path))
        grid.delegate().forget_pixmap(str(path))
        pix = grid.delegate()._load_pixmap(str(path), image.size())
        colors.append(pix.toImage().pixel(5, 5))
    assert colors == [0xFFFF0000, 0xFF0000FF]


def test_queue_accepts_ready_items_without_aspect(qapp, db, monkeypatch):
    monkeypatch.setattr(config, "THUMB_CONCURRENCY", 0)
    queue = ThumbnailQueue(db, ThumbnailCache(db))
    queue.request(_item(0).with_thumbnail(THUMB))
    queue.request(_item(1, 1.0))
    assert queue.pending_count() == 1


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe not available")
@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["-display_rotation", "90"], 180 / 320),  # phone-style rotation flag
        ([], 320 / 180),
    ],
)
def test_thumbnail_has_the_displayed_shape(tmp_path, args, expected):
    src = make_video(tmp_path / "src.mp4", seconds=1)
    out = tmp_path / "out.mp4"
    subprocess.run(
        [config.ffmpeg_path(), "-v", "error", *args, "-i", str(src), "-c", "copy", str(out)],
        check=True, capture_output=True, timeout=60,
    )
    thumb = tmp_path / "t.jpg"
    assert thumbnailer.extract_thumbnail(out, thumb, 1000) is ExtractOutcome.OK
    assert thumbnailer.thumbnail_aspect(thumb) == pytest.approx(expected, rel=0.01)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe not available")
def test_anamorphic_thumbnail_uses_square_pixels(tmp_path):
    out = tmp_path / "dvd.mp4"
    subprocess.run(
        [config.ffmpeg_path(), "-v", "error", "-f", "lavfi",
         "-i", "testsrc=duration=1:size=360x288:rate=24", "-vf", "setsar=64/45",
         "-c:v", "libx264", "-preset", "ultrafast", str(out)],
        check=True, capture_output=True, timeout=60,
    )
    thumb = tmp_path / "t.jpg"
    assert thumbnailer.extract_thumbnail(out, thumb, 1000) is ExtractOutcome.OK
    assert thumbnailer.thumbnail_aspect(thumb) == pytest.approx(16 / 9, rel=0.01)


# -- thumbnail size control --------------------------------------------------------


def _wheel(grid: VideoGrid, delta: int, modifiers=Qt.KeyboardModifier.ControlModifier) -> None:
    pos = QPointF(grid.viewport().rect().center())
    QApplication.sendEvent(grid.viewport(), QWheelEvent(
        pos, grid.viewport().mapToGlobal(pos), QPoint(), QPoint(0, delta),
        Qt.MouseButton.NoButton, modifiers, Qt.ScrollPhase.NoScrollPhase, False,
    ))


def test_scale_resizes_tiles_proportionally(qapp):
    grid, model = _grid(qapp, [_item(0, 9 / 16)])
    before = grid.visualRect(model.index(0))
    grid.set_tile_scale(200)
    after = grid.visualRect(model.index(0))
    name = config.FILENAME_ROW
    assert after.height() - name == 2 * (before.height() - name)
    assert after.width() == pytest.approx(2 * before.width(), abs=2)


def test_ctrl_wheel_scales_and_plain_wheel_scrolls(qapp):
    grid, _ = _grid(qapp, [_item(i) for i in range(200)])
    _wheel(grid, 120)
    assert grid.tile_scale == 110 and grid.verticalScrollBar().value() == 0
    _wheel(grid, -60)
    assert grid.tile_scale == 110  # half a notch is not a step yet
    _wheel(grid, -60)
    assert grid.tile_scale == 100
    _wheel(grid, -120, Qt.KeyboardModifier.NoModifier)
    assert grid.tile_scale == 100 and grid.verticalScrollBar().value() > 0
    _wheel(grid, 120 * 100)
    assert grid.tile_scale == TILE_SCALE_MAX
    _wheel(grid, -120 * 100)
    assert grid.tile_scale == TILE_SCALE_MIN


def test_slider_drag_does_not_creep_away(qapp):
    grid, model = _grid(qapp, [_item(i, [16 / 9, 9 / 16, 1.0][i % 3]) for i in range(600)])
    bar = grid.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    row = grid._first_visible_index().row()
    for scale in (*range(100, 201, 5), *range(200, 59, -5), *range(60, 101, 5)):
        grid.set_tile_scale(scale)
        rect = grid.visualRect(model.index(row))
        assert rect.intersects(grid.viewport().rect()), scale


def test_size_slider_is_wired_and_remembered(qapp, cache_dir, file_settings):
    win = MainWindow()
    win.show()
    try:
        slider = win.info_bar.size_slider
        slider.setValue(170)
        assert win.grid.tile_scale == 170
        win.grid.set_tile_scale(150)
        assert slider.value() == 150
    finally:
        win.close()
    again = MainWindow()
    try:
        assert again.grid.tile_scale == 150
        assert again.info_bar.size_slider.value() == 150
        again._settings.setValue(config.SETTING_TILE_SCALE, "junk")
    finally:
        again._settings.sync()
    junk = MainWindow()
    try:
        assert junk.grid.tile_scale == 100
    finally:
        junk.close()
        again.close()
