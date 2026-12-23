"""Main application window.

Owns folder selection, the grid, and application state. All media work
(scanning, probing, thumbnailing, playback) is delegated to workers and
the shared player; this class only handles UI state.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from enum import StrEnum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TypeVar

from PySide6.QtCore import (
    QCoreApplication,
    QObject,
    QSettings,
    QStandardPaths,
    Qt,
    QThreadPool,
    QTimer,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QCloseEvent,
    QKeySequence,
    QShortcut,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .. import config
from ..cache.cache import ThumbnailCache
from ..cache.database import open_database
from ..file_deletion import move_to_trash
from ..media.aspect import AspectRatio
from ..media.player import PreviewPlayer
from ..media.converter import is_mp4_like
from ..media.rotator import RotateDirection
from ..models.sorting import SortKey, SortOrder
from ..models.video_item import VideoItem, normalize_path
from ..models.video_model import VideoModel
from ..ui import delete_dialog, exit_dialog, rename_dialog, rotate_dialog
from ..ui.folder_sidebar import FolderSidebar
from ..ui.info_bar import InfoBar
from ..ui.quick_access import QuickAccessList
from ..ui.settings_dialog import CacheClearJob, SettingsDialog
from ..ui.video_grid import TILE_SCALE_DEFAULT, VideoGrid
from ..workers.aspect_worker import AspectJob, AspectReport, AspectSignals
from ..workers.convert_worker import ConvertJob, ConvertReport, ConvertSignals
from ..workers.encode_job import EncodeJob
from ..workers.frames_worker import FramesJob, FramesReport, FramesSignals
from ..workers.move_worker import MoveJob, MoveReport, MoveRequest, MoveSignals
from ..workers.rotate_worker import RotateJob, RotateReport, RotateSignals
from ..workers.scanner import ScanResult, ScanSignals, Scanner
from ..workers.thumbnail_worker import ThumbnailQueue

log = logging.getLogger(__name__)

_E = TypeVar("_E", bound=StrEnum)


def _saved_enum(raw: object, enum: type[_E], default: _E) -> _E:
    """Read a persisted enum setting back (fail soft: junk means *default*)."""
    try:
        return enum(str(raw))
    except ValueError:
        return default


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(config.APP_NAME)
        self.resize(config.DEFAULT_WINDOW_WIDTH, config.DEFAULT_WINDOW_HEIGHT)

        # --- persistence + cache -------------------------------------------------
        self._settings = QSettings()
        # Fail soft (rule 8): a corrupt metadata DB or broken cache dir must
        # never kill startup; open_database quarantines/retries and falls
        # back to an empty in-memory cache, ThumbnailCache degrades to "no
        # thumbnails" if its directory is unwritable.
        self._db = open_database(config.database_path())
        self._cache = ThumbnailCache(self._db)

        # --- model / view / player -------------------------------------------------
        self._model = VideoModel(self)
        self._grid = VideoGrid(self._model, self)
        self._player = PreviewPlayer(self._grid.viewport(), self)
        self._grid.set_player(self._player)
        # Double-clicking empty grid space (no video under the pointer) is a
        # shortcut for the "Open Folder…" picker.
        self._grid.open_folder_requested.connect(self._browse)
        # F2 on a selected tile renames the video file in place.
        self._grid.rename_requested.connect(self._rename_selected)
        # Delete moves the selection to Trash; Shift+Delete permanently
        # deletes it after an explicit confirmation.
        self._grid.delete_requested.connect(self._delete_selected)
        # Tile context menu -> Rotate: re-encode the selection rotated 90°
        # behind an app-modal progress dialog.
        self._grid.rotate_requested.connect(self._rotate_selected)
        # Tile context menu -> Change ratio: same flow, one-axis stretch.
        self._grid.aspect_requested.connect(self._change_ratio_selected)
        # Tile context menu -> Convert to MP4: same flow (remux or re-encode).
        self._grid.convert_requested.connect(self._convert_selected)
        # Tile context menu -> Extract frames: image sequences, behind
        # the same progress dialog (the videos themselves are only read).
        self._grid.extract_frames_requested.connect(self._extract_frames_selected)
        # The one running rotate/ratio/convert/extract job and its progress dialog.
        self._encode_job: EncodeJob | None = None
        self._encode_dialog: rotate_dialog.JobProgressDialog | None = None
        # The one running drag-to-move job and its progress dialog. Moving
        # happens off the GUI thread so the dialog can paint progress; the
        # cache/model migration lands back here when the job reports.
        self._move_job: MoveJob | None = None
        self._move_dialog: rotate_dialog.JobProgressDialog | None = None
        self._move_pre_failed: list[str] = []
        # The sidebar tree is created here too: its double-click loads a
        # folder into the grid through the same funnel as the picker.
        self._sidebar = FolderSidebar(self)
        self._sidebar.folder_activated.connect(self._on_sidebar_folder_activated)
        # Quick access: pinned folders above the tree; a click loads one,
        # and the tree's context menu pins/unpins.
        self._quick_access = QuickAccessList(self._settings, self)
        self._quick_access.folder_activated.connect(self._on_sidebar_folder_activated)
        self._sidebar.is_pinned = self._quick_access.is_pinned
        self._sidebar.pin_toggled.connect(self._quick_access.toggle_pin)
        self._rescan_action = QAction("Rescan Folder", self)
        self._rescan_action.setShortcut(QKeySequence("F5"))
        self._rescan_action.triggered.connect(self._rescan_current_folder)
        self.addAction(self._rescan_action)
        # Drag-to-move: a drop on a sidebar folder moves the files here
        # (cache + scan migrate); a drag that ends elsewhere and executes a
        # Move means a file manager moved the files out on disk, so the grid
        # must drop those tiles. The ``_drop_handled_internally`` latch tells
        # the two cases apart (a sidebar drop lands before ``drag_finished``).
        self._sidebar.files_dropped.connect(self._on_files_dropped)
        self._grid.drag_started.connect(self._on_drag_started)
        self._grid.drag_finished.connect(self._on_drag_finished)
        self._drop_handled_internally = False

        self._thumbs = ThumbnailQueue(self._db, self._cache, self)
        self._settings_dialog: SettingsDialog | None = None
        self._cache_clear_job: CacheClearJob | None = None
        self._cache_clear_in_progress = False
        self._cache_clear_timer = QTimer(self)
        self._cache_clear_timer.setInterval(50)
        self._cache_clear_timer.timeout.connect(self._start_cache_clear_when_idle)
        self._scan_signals = ScanSignals(self)
        self._scan_gen = 0
        self._active_scans: set[int] = set()
        # A scan that finishes while a move job is running is held back until
        # the move has migrated its cache/scan rows: its ``fresh`` list was
        # captured before the move, so applying it mid-flight would purge the
        # rows the move is about to migrate.
        self._pending_scan_result: tuple[ScanResult, int] | None = None
        # Renames done since the current folder was opened:
        # normalized old path -> new path. A scan's fresh-file list is
        # captured while walking, but its purge runs when it finishes, so a
        # rename landing in between would otherwise make the purge treat the
        # renamed file as deleted (dropping the migrated row + JPEG) and a
        # late batch would re-add the dead old path as a ghost tile. Scan
        # results are therefore remapped through this map.
        self._renamed: dict[str, str] = {}
        # Successful deletions in the current folder session. A scanner or
        # thumbnail job may already hold the old file in a worker result;
        # these tombstones stop those late results resurrecting tiles/cache.
        self._removed: set[str] = set()
        # Set at the start of closeEvent: while the window is closing, the
        # drain loop still runs the event queue, and mutations coming in
        # through queued events (clicks, late scan results) must be no-ops.
        self._closing = False
        self._scan_signals.items.connect(self._on_scan_items)
        self._scan_signals.finished.connect(self._on_scan_finished)
        self._scan_signals.error.connect(self._on_scan_error)
        self._scan_signals.settled.connect(self._on_scan_settled)
        self._thumbs.signals.ready.connect(self._on_thumb_ready)
        self._thumbs.signals.failed.connect(self._on_thumb_failed)

        # --- layout -----------------------------------------------------------------
        self._current_folder: Path | None = None
        central = QWidget(self)
        vbox = QVBoxLayout(central)
        vbox.setContentsMargins(10, 8, 10, 10)
        vbox.setSpacing(8)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self._settings_btn = QPushButton("Settings", self)
        self._settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._settings_btn.clicked.connect(self._show_settings)
        self._browse_btn = QPushButton("Open Folder\u2026", self)
        self._browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._browse_btn.clicked.connect(self._browse)
        self._sidebar_btn = QPushButton("Sidebar", self)
        self._sidebar_btn.setCheckable(True)
        self._sidebar_btn.toggled.connect(self._on_sidebar_toggled)
        self._folder_label = QLabel("No folder selected", self)
        self._folder_label.setToolTip("Currently scanned folder")
        self._recursive_chk = QCheckBox("Subfolders", self)
        self._recursive_chk.toggled.connect(self._on_recursive_toggled)
        self._search_edit = QLineEdit(self)
        self._search_edit.setObjectName("videoSearch")
        self._search_edit.setFixedWidth(config.SEARCH_BOX_WIDTH)
        self._search_edit.setPlaceholderText("Search videos (glob)")
        self._search_edit.setToolTip(
            "Filters filenames as you type. Supports glob patterns such as *.mp4 "
            "and clip-??; plain text matches anywhere. Enter applies immediately; "
            "Esc clears."
        )
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(config.SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._apply_search)
        self._search_edit.textChanged.connect(self._on_search_text_changed)
        self._search_edit.returnPressed.connect(self._apply_search)
        self._search_shortcut = QShortcut(
            QKeySequence(Qt.Key.Key_Escape), self._search_edit
        )
        self._search_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        self._search_shortcut.activated.connect(self._clear_search)
        self._search_pattern = ""
        self._sort_btn = QPushButton(self)
        self._sort_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sort_btn.setToolTip(
            "Sort the thumbnails by name, modification date, or file size"
        )
        self._sort_actions: dict[SortKey | SortOrder, QAction] = {}
        self._sort_btn.setMenu(self._build_sort_menu())
        self._status_label = QLabel("", self)
        self._status_label.setStyleSheet("color: #9a9aa5;")
        bar.addWidget(self._settings_btn)
        bar.addWidget(self._browse_btn)
        bar.addWidget(self._sidebar_btn)
        bar.addWidget(self._folder_label, 0, Qt.AlignmentFlag.AlignVCenter)
        bar.addStretch(1)
        bar.addWidget(self._search_edit)
        bar.addWidget(self._recursive_chk)
        bar.addWidget(self._sort_btn)
        bar.addWidget(self._status_label, 0, Qt.AlignmentFlag.AlignVCenter)

        vbox.addLayout(bar)
        # Sidebar + grid share the content area: the grid absorbs any extra
        # width, and dragging the handle can never collapse the tree to zero
        # (hiding it is the toggle button's job, not the splitter's).
        self._splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self._splitter.setChildrenCollapsible(False)
        # Left pane: Quick access over the folder tree, split vertically.
        self._sidebar_pane = QSplitter(Qt.Orientation.Vertical, self)
        self._sidebar_pane.setChildrenCollapsible(False)
        self._sidebar_pane.addWidget(
            self._titled("Quick access", self._quick_access)
        )
        self._sidebar_pane.addWidget(self._titled("Folders", self._sidebar))
        self._sidebar_pane.setStretchFactor(0, 0)
        self._sidebar_pane.setStretchFactor(1, 1)
        self._splitter.addWidget(self._sidebar_pane)
        # The grid sits above a thin info bar (selection size, ...); both
        # share the splitter's right pane.
        grid_pane = QWidget(self)
        grid_vbox = QVBoxLayout(grid_pane)
        grid_vbox.setContentsMargins(0, 0, 0, 0)
        grid_vbox.setSpacing(2)
        grid_vbox.addWidget(self._grid, 1)
        self._info_bar = InfoBar(self._grid, self._model, grid_pane)
        grid_vbox.addWidget(self._info_bar)
        self._splitter.addWidget(grid_pane)
        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)
        vbox.addWidget(self._splitter, 1)
        self.setCentralWidget(central)

        # A search remains active while a scan streams in. Filter new rows
        # as they arrive, then re-apply it once if sorting permutes the rows.
        self._model.rowsInserted.connect(self._on_filter_rows_inserted)
        self._model.layoutChanged.connect(self._refresh_search_filter)

        unavailable: list[str] = []
        if not config.ffmpeg_path() or not config.ffprobe_path():
            unavailable.append("ffmpeg/ffprobe not found")
        if not self._cache.usable:
            unavailable.append(f"cannot write {self._cache.directory}")
        if unavailable:
            self._status_label.setText(
                "; ".join(unavailable) + " \u2014 thumbnails unavailable"
            )

        # Restore the remembered window geometry (size, position, maximized
        # state). A missing or invalid blob leaves the default size above.
        geometry = self._settings.value(config.SETTING_WINDOW_GEOMETRY)
        if geometry:
            self.restoreGeometry(geometry)

        # Sidebar visibility and split sizes. restoreState ignores a corrupt
        # or mismatched blob (fail soft), leaving the configured default.
        visible = self._settings.value(config.SETTING_SIDEBAR_VISIBLE, True, type=bool)
        # setVisible directly: setChecked only fires `toggled` on a state
        # *change*, so a persisted "hidden" (the button's default) would
        # never reach the sidebar otherwise.
        self._sidebar_btn.setChecked(visible)
        self._sidebar_pane.setVisible(visible)
        state = self._settings.value(config.SETTING_QUICK_ACCESS_SPLITTER)
        if state:
            self._sidebar_pane.restoreState(state)
        else:
            self._sidebar_pane.setSizes([config.QUICK_ACCESS_HEIGHT, 1])
        state = self._settings.value(config.SETTING_SIDEBAR_SPLITTER)
        if state:
            self._splitter.restoreState(state)
        else:
            # First run: sidebar at its configured width; the grid's stretch
            # factor soaks up everything else.
            self._splitter.setSizes([config.SIDEBAR_WIDTH, 1])

        # Restore the remembered sort *before* the folder: the first scan
        # batch should already land in the right order.
        self._apply_sort(
            _saved_enum(
                self._settings.value(config.SETTING_SORT_KEY), SortKey, SortKey.NAME
            ),
            _saved_enum(
                self._settings.value(config.SETTING_SORT_ORDER),
                SortOrder,
                SortOrder.ASC,
            ),
        )

        # Restore the remembered thumbnail size (junk means the default).
        try:
            scale = int(self._settings.value(
                config.SETTING_TILE_SCALE, TILE_SCALE_DEFAULT
            ))
        except (TypeError, ValueError):
            scale = TILE_SCALE_DEFAULT
        self._grid.set_tile_scale(scale)

        # Restore the last opened folder (if it still exists).
        last = self._settings.value(config.SETTING_LAST_FOLDER)
        if last:
            candidate = Path(str(last))
            if candidate.is_dir():
                self._recursive_chk.setChecked(
                    bool(self._settings.value(config.SETTING_RECURSIVE, False, type=bool))
                )
                self._open_folder(candidate)

    # -- folder selection ------------------------------------------------------------

    def _browse(self) -> None:
        if self._closing:
            return
        start = str(self._current_folder or
                    QStandardPaths.writableLocation(QStandardPaths.HomeLocation))
        folder = QFileDialog.getExistingDirectory(
            self, "Select a folder with videos", start
        )
        if folder:
            self._open_folder(Path(folder))

    # -- settings -------------------------------------------------------------------

    def _show_settings(self) -> None:
        if self._closing:
            return
        if self._settings_dialog is not None:
            self._settings_dialog.show()
            self._settings_dialog.raise_()
            self._settings_dialog.activateWindow()
            return
        dialog = SettingsDialog(config.app_cache_dir(), self, self._settings)
        dialog.clear_cache_requested.connect(self._clear_cache)
        dialog.destroyed.connect(self._on_settings_dialog_destroyed)
        self._settings_dialog = dialog
        if self._cache_clear_in_progress:
            dialog.set_cache_busy(True)
        dialog.show()

    def _on_settings_dialog_destroyed(self) -> None:
        self._settings_dialog = None

    def _clear_cache(self) -> None:
        """Coordinate workers before deleting all derived cache data."""
        if self._closing or self._cache_clear_in_progress:
            return
        self._cache_clear_in_progress = True
        if self._settings_dialog is not None:
            self._settings_dialog.set_cache_busy(True)
        self._player.leave()
        self._grid.clear_hover()
        self._thumbs.pause()
        self._start_cache_clear_when_idle()

    def _start_cache_clear_when_idle(self) -> None:
        if not self._cache_clear_in_progress or self._cache_clear_job is not None:
            self._cache_clear_timer.stop()
            return
        if self._thumbs.pending_count() > 0 or self._active_scans:
            self._cache_clear_timer.start()
            return
        self._cache_clear_timer.stop()
        job = CacheClearJob(self._cache)
        self._cache_clear_job = job
        job.signals.finished.connect(self._on_cache_cleared)
        job.signals.failed.connect(self._on_cache_clear_failed)
        QThreadPool.globalInstance().start(job)

    def _finish_cache_clear(self) -> None:
        self._cache_clear_job = None
        self._cache_clear_in_progress = False
        self._thumbs.resume()

    def _on_cache_cleared(self, removed: int) -> None:
        self._finish_cache_clear()
        if self._closing:
            return
        cleared = [
            item.without_cached_data()
            for row in range(self._model.count())
            if (item := self._model.item_at(row)) is not None
        ]
        self._model.update_items(cleared)
        self._grid.delegate().clear_pixmap_cache()
        self._grid.viewport().update()
        if self._settings_dialog is not None:
            self._settings_dialog.set_cache_busy(False)
            self._settings_dialog.refresh_cache_size()
        log.info("cleared application cache (%d thumbnail file(s))", removed)

    def _on_cache_clear_failed(self, message: str) -> None:
        self._finish_cache_clear()
        if self._closing:
            return
        if self._settings_dialog is not None:
            self._settings_dialog.show_cache_error()
        log.warning("could not clear application cache: %s", message)

    def _open_folder(self, folder: Path) -> None:
        if self._closing:
            return
        self._scan_gen += 1  # invalidate any in-flight scan of another folder
        gen = self._scan_gen
        self._renamed.clear()  # renames belong to the folder session
        self._removed.clear()  # deletions belong to the folder session
        self._current_folder = folder
        self._folder_label.setText(str(folder))
        self._folder_label.setToolTip(str(folder))
        self._sidebar.select_path(folder)  # reveal it in the tree
        self._settings.setValue(config.SETTING_LAST_FOLDER, str(folder))
        self._settings.setValue(config.SETTING_RECURSIVE, self._recursive_chk.isChecked())

        self._player.leave()
        self._grid.clear_hover()  # model resets; cursor tile must not stay "hovered"
        self._model.clear()
        # The scan arrives in small batches; hold reorders back until it ends
        # so a big folder costs one relayout instead of one per batch.
        self._model.set_layout_deferred(True)
        self._thumbs.clear_pending()  # abandoned folder's queued jobs never start
        self._grid.delegate().clear_pixmap_cache()
        self._update_status()

        scanner = Scanner(
            folder, self._recursive_chk.isChecked(), self._db, self._cache,
            self._scan_signals, gen,
            is_stale=self._scan_stale(gen),
        )
        self._active_scans.add(gen)
        QThreadPool.globalInstance().start(scanner)
        log.info("scanning %s (recursive=%s)", folder, self._recursive_chk.isChecked())

    def _scan_stale(self, generation: int) -> Callable[[], bool]:
        """Cancellation hook polled by a scan of *generation*'s worker thread.

        The scan is obsolete once a newer one has taken over *or* the window
        starts closing (otherwise it outlives the database it writes to and
        keeps stat()-ing the tree during teardown). Plain attribute reads
        only: no Qt state is touched off the GUI thread.
        """
        return lambda: generation != self._scan_gen or self._closing

    def _on_recursive_toggled(self, checked: bool) -> None:
        self._settings.setValue(config.SETTING_RECURSIVE, checked)
        if self._current_folder is not None:
            self._open_folder(self._current_folder)

    # -- sorting ---------------------------------------------------------------

    def _build_sort_menu(self) -> QMenu:
        """Sort-by choices, then direction; one checkable action per option.

        Two exclusive groups (key / order) rather than one entry per
        key+direction pair: the menu stays two short lists however many
        options exist, and Qt maintains the checked state for us.
        """
        menu = QMenu(self._sort_btn)
        self._add_sort_options(menu, SortKey)
        menu.addSeparator()
        self._add_sort_options(menu, SortOrder)
        return menu

    def _add_sort_options(self, menu: QMenu, options: type[StrEnum]) -> None:
        group = QActionGroup(self)
        group.setExclusive(True)
        for option in options:
            action = menu.addAction(option.label)
            action.setCheckable(True)
            action.triggered.connect(self._on_sort_selected)
            group.addAction(action)
            self._sort_actions[option] = action

    def _on_sort_selected(self) -> None:
        """A menu entry was clicked: push the (already checked) pair into effect."""
        self._apply_sort(
            next(key for key in SortKey if self._sort_actions[key].isChecked()),
            next(o for o in SortOrder if self._sort_actions[o].isChecked()),
        )

    def _apply_sort(self, key: SortKey, order: SortOrder) -> None:
        """Make *key*/*order* the sort: model, menu, button label, settings."""
        self._sort_actions[key].setChecked(True)
        self._sort_actions[order].setChecked(True)
        self._sort_btn.setText(f"Sort: {key.label} {order.arrow}")
        self._model.set_sort(key, order)
        self._settings.setValue(config.SETTING_SORT_KEY, str(key))
        self._settings.setValue(config.SETTING_SORT_ORDER, str(order))

    # -- sidebar -----------------------------------------------------------------------

    def _titled(self, title: str, body: QWidget) -> QWidget:
        """*body* under a small caption (one sidebar section)."""
        section = QWidget(self)
        box = QVBoxLayout(section)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(2)
        caption = QLabel(title, section)
        caption.setStyleSheet("color: #9a9aa5;")
        box.addWidget(caption)
        box.addWidget(body, 1)
        return section

    def _on_sidebar_toggled(self, visible: bool) -> None:
        self._sidebar_pane.setVisible(visible)
        if visible:
            self._quick_access.refresh()
        self._settings.setValue(config.SETTING_SIDEBAR_VISIBLE, visible)

    def _on_sidebar_folder_activated(self, path: str) -> None:
        """Load the double-clicked sidebar folder through the shared funnel."""
        self._open_folder(Path(path))

    def _rescan_current_folder(self) -> None:
        """F5: reload the current folder just like activating it in the sidebar."""
        if self._current_folder is not None:
            self._open_folder(self._current_folder)

    # -- searching -------------------------------------------------------------

    def _on_search_text_changed(self, text: str) -> None:
        """Queue live filtering; an empty box restores every row now."""
        self._search_timer.stop()
        if not text:
            self._apply_search()
            return
        self._search_timer.start()

    def _apply_search(self) -> None:
        """Apply the search box as a case-insensitive filename glob."""
        self._search_timer.stop()
        query = self._search_edit.text().strip()
        if query and not any(char in query for char in "*?["):
            query = f"*{query}*"
        self._search_pattern = query.casefold()
        self._grid.clear_hover()
        self._grid.selectionModel().clear()
        self._refresh_search_filter()
        self._update_status()

    def _clear_search(self) -> None:
        """Esc in the search field clears both its text and active filter."""
        self._search_timer.stop()
        if self._search_edit.text():
            self._search_edit.clear()  # textChanged applies the empty filter
        else:
            self._apply_search()

    def _on_filter_rows_inserted(
        self, _parent, first: int, last: int
    ) -> None:
        """Apply an active search only to a newly streamed scan batch."""
        if not self._search_pattern:
            return
        for row in range(first, last + 1):
            self._filter_row(row)

    def _refresh_search_filter(self) -> None:
        """Re-evaluate all row visibility after search or a row permutation."""
        for row in range(self._model.count()):
            self._filter_row(row)

    def _filter_row(self, row: int) -> None:
        item = self._model.item_at(row)
        visible = item is not None and (
            not self._search_pattern
            or fnmatchcase(item.filename.casefold(), self._search_pattern)
        )
        hidden = not visible
        if self._grid.isRowHidden(row) != hidden:
            self._grid.setRowHidden(row, hidden)

    # -- drag to move ---------------------------------------------------------------

    def _on_drag_started(self, paths: list) -> None:
        # New gesture: forget whether the *previous* drag ended internally;
        # only a sidebar drop during *this* drag counts.
        self._drop_handled_internally = False

    def _on_files_dropped(self, paths: list, folder: str) -> None:
        """A sidebar drop: move the dropped files into the target folder."""
        # The sidebar handled the drop, so drag_finished must not treat the
        # same gesture as an external move.
        self._drop_handled_internally = True
        if self._closing or self._move_job is not None:
            return
        self._move_videos([Path(p) for p in paths], Path(folder))

    def _on_drag_finished(self, paths: list, action: Qt.DropAction) -> None:
        if self._closing or self._drop_handled_internally:
            return
        if action == Qt.DropAction.MoveAction:
            self._finish_source_move(paths)
        # The drop left the app: a file manager copied or moved the files
        # itself. The executed action is a poor signal across platforms
        # (Finder defaults drags to copy, and even a move can land back as
        # something else), so reconcile against the disk instead: a dragged
        # file that no longer exists was moved out, and its tile must go
        # now, not on the next scan. Its scan-cache entry goes too, or the
        # cache replay would resurrect the tile as a ghost on reopen.
        gone = [Path(p) for p in paths if not Path(p).exists()]
        if gone:
            self._model.remove_items(gone)
            self._db.remove_scan_entries([p.as_posix() for p in gone])
            self._grid.clear_hover()
            self._refresh_search_filter()
            self._update_status()

    def _finish_source_move(self, paths: list) -> None:
        """Delete originals after a drag target accepted a source-side move.

        Qt's drag contract makes the source responsible for removing its data
        when ``QDrag.exec()`` returns ``MoveAction``. Explorer can implement
        that by copying the files to the destination and returning the move
        result, leaving this source to finish the operation. A plain
        ``CopyAction`` never lands here. Neither does Windows-only
        ``TargetMoveAction``: that value explicitly transfers ownership to
        the target and tells the source *not* to delete its data.

        The tiles themselves go in the reconciliation that follows, which
        sees the files are gone.
        """
        for p in paths:
            src = Path(p)
            try:
                src.unlink()
            except FileNotFoundError:
                continue  # an optimized move after all
            except OSError as exc:
                log.warning(
                    "could not delete %s after a drag-out move: %s",
                    src,
                    exc.strerror or exc,
                )

    def _move_videos(self, paths: list[Path], target: Path) -> None:
        """Move the given files into *target* behind a progress dialog.

        The filesystem work runs in :class:`MoveJob` so the GUI thread keeps
        painting the app-modal progress dialog (a cross-volume copy of several
        large videos used to freeze the window for the whole operation). The
        GUI thread resolves the candidates up front, then migrates each
        finished file's cache identity (``vid`` hashes the path), patches the
        scan cache, records the in-flight-scan remap, and replaces/removes the
        model row. A cancel keeps the files already moved consistent and
        leaves the rest untouched.
        """
        if self._closing or self._move_job is not None or not target.is_dir():
            return
        requests: list[MoveRequest] = []
        items: list[VideoItem] = []
        failed: list[str] = []
        for src in paths:
            row = self._model.row_for(src)
            if row is None:
                continue  # not one of ours (external drag or already moved)
            item = self._model.item_at(row)
            if item is None:
                continue
            new_path = target / item.filename
            if normalize_path(new_path) == normalize_path(item.path):
                continue  # dropped onto its own folder: nothing to do
            if new_path.exists():
                failed.append(f"{item.filename} (target already exists)")
                continue
            requests.append(MoveRequest(item.path, new_path, item.size))
            items.append(item)
        if not requests:
            if failed:
                QMessageBox.warning(
                    self,
                    config.APP_NAME,
                    "Could not move:\n" + "\n".join(failed),
                )
            return

        # The shared player must not hold a file that is about to move
        # (Windows refuses the operation while the preview owns the handle).
        self._player.leave()
        self._grid.clear_hover()
        # A queued thumbnail job for the old identity would write a stale
        # cache row after the move migrates it.
        self._thumbs.cancel_pending(items)

        signals = MoveSignals(self)
        dialog = rotate_dialog.JobProgressDialog(self, "Moving videos")
        signals.progress.connect(dialog.set_progress)
        signals.finished.connect(self._on_move_finished)
        job = MoveJob(requests, signals)
        dialog.cancel_requested.connect(job.cancel)
        self._move_job = job
        self._move_dialog = dialog
        self._move_pre_failed = failed
        dialog.show()  # application-modal: the rest of the app is locked
        # Ahead of queued thumbnail jobs sharing the global pool.
        QThreadPool.globalInstance().start(job, 1)
        log.info("moving %d video(s) into %s", len(requests), target)

    def _on_move_finished(self, report: MoveReport) -> None:
        """Reconcile the cache/model after the background move reports."""
        if self._move_job is None:
            return
        if not self._end_move_job():
            return
        for old_path, new_path in report.moved:
            self._apply_moved_file(old_path, new_path)
        if report.moved:
            log.info("moved %d video(s)", len(report.moved))
        if report.cancelled:
            log.info("move cancelled after %d video(s)", len(report.moved))
        # A scan that finished mid-move was held back so its pre-move
        # ``fresh`` list cannot purge the migrated cache rows.
        pending, self._pending_scan_result = self._pending_scan_result, None
        if pending is not None:
            self._on_scan_finished(*pending)
        failed = self._move_pre_failed + report.failed
        self._move_pre_failed = []
        if failed:
            QMessageBox.warning(
                self,
                config.APP_NAME,
                "Could not move:\n" + "\n".join(failed),
            )
        self._refresh_search_filter()
        self._update_status()

    def _apply_moved_file(self, old_path: Path, new_path: Path) -> None:
        """Migrate one moved file's cache/scan rows and its model tile."""
        if self._closing:
            return
        row = self._model.row_for(old_path)
        if row is None:
            return  # the folder switched under us; the next scan reconciles it
        item = self._model.item_at(row)
        if item is None:
            return
        try:
            st = new_path.stat()
        except OSError as exc:
            log.warning("moved file vanished before cache update: %s (%s)",
                        new_path, exc)
            return
        new_item = VideoItem(new_path, st.st_size, st.st_mtime)
        thumb = self._cache.rename(item, new_item)
        if thumb is not None:
            new_item = new_item.with_thumbnail(thumb, item.aspect)
        stays = self._stays_in_grid(new_path)
        if stays:
            self._db.rename_scan_entry(item.path.as_posix(), new_path.as_posix())
        else:
            # Leaving the folder for good: no scan cache may keep replaying
            # the old path as a ghost tile. (The destination folder picks the
            # file up on its next real walk.)
            self._db.remove_scan_entries([item.path.as_posix()])
        self._note_moved(old_path, new_path)
        # Re-resolve right before the mutation (the contract: a row is only
        # valid immediately after ``row_for``).
        row = self._model.row_for(old_path)
        if row is None:
            return
        if stays:
            self._model.rename_item(row, new_item)
            if not new_item.thumb_ready:
                self._thumbs.request(new_item)
        else:
            # The file left the shown folder: the tile goes with it.
            self._model.remove_items([old_path])
            self._grid.clear_hover()

    def _end_move_job(self) -> bool:
        """Release the app after a move; False when the window is closing."""
        self._move_job = None
        dialog, self._move_dialog = self._move_dialog, None
        if dialog is not None:
            dialog.finish()
            dialog.deleteLater()
        return not self._closing

    def _stays_in_grid(self, new_path: Path) -> bool:
        """Whether a file at *new_path* still belongs to the folder shown.

        Mirrors the scan's scope: flat scans cover the folder itself,
        recursive ones its whole subtree. A file moved elsewhere drops its
        tile instead of lingering as a claim that the folder still holds it.
        """
        folder = self._current_folder
        if folder is None:
            return False
        if self._recursive_chk.isChecked():
            return folder in new_path.parents
        return new_path.parent == folder

    def _note_moved(self, old_path: Path, new_path: Path) -> None:
        """Record an old -> new path hop for in-flight scan reconciliation.

        A scan's fresh-file list is captured while walking but its purge runs
        when it finishes, so a mutation landing in between would otherwise
        make the purge treat the moved file as deleted (dropping the migrated
        row + JPEG) and a late batch would re-add the dead old path as a
        ghost tile. Chain a->b then b->c: rewrite any earlier hop that ended
        at this file's old path.
        """
        self._renamed = {
            k: (new_path.as_posix() if v == old_path.as_posix() else v)
            for k, v in self._renamed.items()
        }
        self._renamed[normalize_path(old_path)] = new_path.as_posix()

    # -- scanner results (main thread, queued from worker) -----------------------------

    def _on_scan_items(self, items: list[VideoItem], gen: int) -> None:
        if gen != self._scan_gen or self._closing:
            return  # stale scan, or the window is draining for close
        to_add: list[VideoItem] = []
        to_update: list[VideoItem] = []
        for item in items:
            path_key = normalize_path(item.path)
            if path_key in self._renamed or path_key in self._removed:
                continue  # walked before a rename; the old path is dead
            row = self._model.row_for(item.path)
            if row is None:
                to_add.append(item)
            else:
                current = self._model.item_at(row)
                if current is not None and current.vid != item.vid:
                    # file changed (size/mtime) -> refresh metadata + thumbnail
                    to_update.append(item)
        if to_add:
            # One batched insertion per signal keeps the view cheap even
            # with thousands of items.
            rows = self._model.add_items(to_add)
            for r in rows:
                self._thumbs.request(self._model.item_at(r))
        if to_update:
            # By path, never by the rows resolved above: inserting the batch
            # above may already have moved them.
            self._model.update_items(to_update)
            for item in to_update:
                self._thumbs.request(item)  # a changed file needs a new thumb
        self._update_status()

    def _on_scan_finished(self, result: ScanResult, gen: int) -> None:
        if gen != self._scan_gen or self._closing:
            return
        if self._move_job is not None:
            # The walk predates the move(s): applying its ``fresh`` list now
            # would purge the cache rows the move is about to migrate. Settle
            # it once the move has recorded its path hops.
            self._pending_scan_result = (result, gen)
            return
        for old_key, new_p in self._renamed.items():
            # A scan that walked before the rename writes its scan row when
            # it *finishes* — possibly after the rename-time patch in
            # _rename_selected. Repair it now so the next launch does not
            # replay the dead path from the scan cache.
            self._db.rename_scan_entry(Path(old_key).as_posix(), new_p)
        fresh = result.fresh
        if self._renamed:
            # The walk predated the rename(s): swap the old paths for the
            # current files, re-stat'd now so the vid the purge compares
            # matches what cache.rename stored. A file that vanished after
            # the rename simply drops out of the list — purging it is right.
            fixed: dict[str, tuple[int, float]] = {}
            for p, sm in fresh.items():
                new_p = self._renamed.get(normalize_path(Path(p)))
                if new_p is None:
                    fixed[p] = sm
                    continue
                try:
                    st = Path(new_p).stat()
                except OSError:
                    continue
                fixed[Path(new_p).as_posix()] = (st.st_size, st.st_mtime)
            fresh = fixed
        if self._removed:
            # The worker saved its scan row before emitting ``finished`` and
            # may have walked a file just before this window deleted it.
            # Repair both its in-memory truth and the just-written scan row.
            fresh = {
                p: sm
                for p, sm in fresh.items()
                if normalize_path(Path(p)) not in self._removed
            }
            self._db.remove_scan_entries(
                [Path(p).as_posix() for p in self._removed]
            )
        removed = self._cache.purge_folder(
            result.folder, fresh, recursive=result.recursive
        )
        if removed:
            log.info("purged %d stale cache entries", removed)
        # Converge the grid with the disk: rows the walk did not find —
        # files moved or deleted externally (file-manager drag, another
        # window, the Trash) — must not linger as ghost tiles. The scan
        # cache replay re-adds them on every reopen and nothing else ever
        # removes model rows, so this is the reconciliation point; *fresh*
        # is the walk's truth (renames already remapped above).
        present = {normalize_path(Path(p)) for p in fresh}
        stale = [
            item.path
            for r in range(self._model.count())
            if (item := self._model.item_at(r)) is not None
            and normalize_path(item.path) not in present
        ]
        if stale:
            log.info("dropping %d vanished tile(s) after scan", len(stale))
            self._model.remove_items(stale)
            self._grid.clear_hover()
        self._model.set_layout_deferred(False)  # settle into the sort order
        self._refresh_search_filter()
        self._update_status()

    def _on_scan_error(self, message: str) -> None:
        if self._closing:
            return  # a dying scan's error is not something the user can act on
        self._model.set_layout_deferred(False)  # never leave the order pending
        self._status_label.setText(f"Scan failed: {message}")

    def _on_scan_settled(self, gen: int) -> None:
        """Retire scanner bookkeeping regardless of how the worker ended."""
        self._active_scans.discard(gen)
        if self._cache_clear_in_progress:
            self._start_cache_clear_when_idle()

    def _update_status(self) -> None:
        n = self._model.count()
        if self._search_pattern:
            shown = sum(not self._grid.isRowHidden(row) for row in range(n))
            self._status_label.setText(
                f"{shown} of {n} video{'s' if n != 1 else ''}"
            )
            return
        self._status_label.setText(f"{n} video{'s' if n != 1 else ''}")

    # -- thumbnail results --------------------------------------------------------------

    def _on_thumb_ready(self, item: VideoItem) -> None:
        if self._closing:
            return  # no model mutation while the window drains for close
        if normalize_path(item.path) in self._removed:
            # The job may have written its DB row after deletion cleaned the
            # cache. Retire that late row/JPEG instead of stranding it.
            self._cache.remove_items([item])
            return
        row = self._model.row_for(item.path)
        if row is None:
            return
        current = self._model.item_at(row)
        if current is None or current.vid != item.vid:
            return  # folder moved on underneath us; ignore stale result
        self._grid.delegate().forget_pixmap(str(item.thumbnail_path))
        self._model.update_item(row, item)

    def _on_thumb_failed(self, path: str) -> None:
        log.warning("thumbnail failed for %s", path)

    # -- tile actions (selection-driven) --------------------------------------------------

    def _delete_selected(self, permanent: bool) -> None:
        """Delete the selected files and reconcile every local cache.

        Plain Delete uses Qt's native Trash/Recycle Bin integration.
        Shift+Delete unlinks only after an irreversible-action warning.
        Individual failures are reported together; successful siblings are
        still removed from the grid and caches.
        """
        if self._closing:
            return
        items = [
            item
            for index in self._grid.selectionModel().selectedRows()
            if (item := self._model.item_at(index.row())) is not None
        ]
        if not items:
            return
        if permanent and not delete_dialog.confirm_permanent_delete(
            self, [item.filename for item in items]
        ):
            return

        # Windows cannot rename, trash, or unlink the file while the shared
        # player still owns it. Release before touching any selected path.
        self._player.leave()
        self._grid.clear_hover()

        deleted: list[VideoItem] = []
        failed: list[str] = []
        for item in items:
            try:
                if permanent:
                    try:
                        item.path.unlink()
                    except FileNotFoundError:
                        pass  # already gone: still reconcile its ghost tile
                    success = True
                else:
                    success = move_to_trash(item.path)
            except OSError as exc:
                failed.append(f"{item.filename}: {exc.strerror or exc}")
                continue
            if success:
                deleted.append(item)
            else:
                failed.append(f"{item.filename}: the system refused the operation")

        if deleted:
            paths = [item.path for item in deleted]
            self._removed.update(normalize_path(path) for path in paths)
            self._thumbs.cancel_pending(deleted)
            self._cache.remove_items(deleted)
            self._db.remove_scan_entries([path.as_posix() for path in paths])
            self._model.remove_items(paths)
            self._refresh_search_filter()
            self._update_status()
            log.info(
                "%s %d video(s)",
                "permanently deleted" if permanent else "moved to trash",
                len(deleted),
            )
        if failed:
            action = "permanently delete" if permanent else "move to Trash"
            QMessageBox.warning(
                self,
                config.APP_NAME,
                f"Could not {action}:\n" + "\n".join(failed),
            )

    def _rotate_selected(self, direction: RotateDirection) -> None:
        """Rotate the selected videos 90° in *direction*.

        Asks whether to overwrite the originals (otherwise they move to
        ``.vpbackup/``), then runs the encode off the GUI thread while an
        application-modal progress dialog locks the app; closing that dialog
        cancels. Each finished file is reconciled right away (its identity
        changed, so the old cache row + JPEG go and a new thumbnail is
        queued), so a cancel keeps what was already rotated consistent.
        """
        items = self._encode_candidates("Rotating")
        if not items:
            return
        overwrite = rotate_dialog.ask_overwrite(
            self, [item.filename for item in items], direction
        )
        if overwrite is None:
            return
        signals = RotateSignals(self)
        signals.file_done.connect(self._on_video_reencoded)
        signals.finished.connect(self._on_rotate_finished)
        job = RotateJob([item.path for item in items], direction, overwrite, signals)
        self._start_encode_job(items, job, signals, "Rotating videos")

    def _encode_candidates(self, verb: str) -> list[VideoItem]:
        """Selected items (by name) for an encode job; [] = stop."""
        if self._closing or self._encode_job is not None or self._cache_clear_in_progress:
            return []
        items = [
            item
            for index in self._grid.selectionModel().selectedRows()
            if (item := self._model.item_at(index.row())) is not None
        ]
        if not items:
            return []
        if not config.ffmpeg_path() or not config.ffprobe_path():
            QMessageBox.warning(
                self, config.APP_NAME,
                f"{verb} videos requires ffmpeg and ffprobe on PATH.",
            )
            return []
        items.sort(key=lambda item: item.filename.casefold())
        return items

    def _start_encode_job(
        self, items: list[VideoItem], job: EncodeJob, signals: QObject, title: str
    ) -> None:
        """Run *job* off the GUI thread behind an app-modal progress dialog."""
        # The shared player must not hold any file that is about to be
        # replaced (Windows refuses to replace an open file).
        self._player.leave()
        self._grid.clear_hover()
        self._thumbs.cancel_pending(items)
        dialog = rotate_dialog.JobProgressDialog(self, title)
        signals.progress.connect(dialog.set_progress)
        dialog.cancel_requested.connect(job.cancel)
        self._encode_job = job
        self._encode_dialog = dialog
        dialog.show()  # application-modal: the rest of the app is locked
        # Ahead of queued thumbnail jobs sharing the global pool.
        QThreadPool.globalInstance().start(job, 1)

    def _end_encode_job(self) -> bool:
        """Release the app after a job; False when the window is closing."""
        self._encode_job = None
        dialog, self._encode_dialog = self._encode_dialog, None
        if dialog is not None:
            dialog.finish()
            dialog.deleteLater()
        if self._closing:
            return False
        self._refresh_search_filter()
        self._update_status()
        return True

    def _on_video_reencoded(self, path_str: str) -> None:
        """A file was re-encoded in place: refresh its identity + tile."""
        if self._closing:
            return
        path = Path(path_str)
        row = self._model.row_for(path)
        old = self._model.item_at(row) if row is not None else None
        try:
            st = path.stat()
        except OSError:
            return
        new_item = VideoItem(path, st.st_size, st.st_mtime)
        if old is not None:
            self._thumbs.cancel_pending([old])
            self._cache.remove_items([old])
        # The scan cache still holds the old size: replaying it would queue a
        # thumbnail for an identity that no longer exists. The next walk
        # re-adds the entry with the real one.
        self._db.remove_scan_entries([path.as_posix()])
        self._model.update_items([new_item])
        self._thumbs.request(new_item)

    def _on_rotate_finished(self, report: RotateReport) -> None:
        if not self._end_encode_job():
            return
        log.info(
            "rotation %s: %d rotated, %d failed",
            "cancelled" if report.cancelled else "finished",
            len(report.rotated), len(report.failed),
        )
        if report.failed:
            QMessageBox.warning(
                self, config.APP_NAME,
                "Could not rotate:\n" + "\n".join(report.failed),
            )

    def _change_ratio_selected(self, ratio: AspectRatio) -> None:
        """Stretch/squash the selected videos to *ratio*, horizontally or
        vertically as the prompt says.

        Same flow as :meth:`_rotate_selected`: overwrite-or-backup prompt,
        then an off-thread re-encode behind the app-modal progress dialog.
        """
        items = self._encode_candidates("Changing the ratio of")
        if not items:
            return
        answer = rotate_dialog.ask_aspect_overwrite(
            self, [item.filename for item in items], ratio
        )
        if answer is None:
            return
        overwrite, axis = answer
        signals = AspectSignals(self)
        signals.file_done.connect(self._on_video_reencoded)
        signals.finished.connect(self._on_aspect_finished)
        job = AspectJob(
            [item.path for item in items], ratio, overwrite, signals, axis=axis
        )
        self._start_encode_job(items, job, signals, f"Changing ratio to {ratio.label}")

    def _on_aspect_finished(self, report: AspectReport) -> None:
        if not self._end_encode_job():
            return
        log.info(
            "ratio change %s: %d changed, %d skipped, %d failed",
            "cancelled" if report.cancelled else "finished",
            len(report.changed), len(report.skipped), len(report.failed),
        )
        skipped = ""
        if report.skipped:
            n = len(report.skipped)
            skipped = (
                f"{n} video{' was' if n == 1 else 's were'} already "
                f"{report.ratio} and left unchanged:\n" + "\n".join(report.skipped)
            )
        if report.failed:
            text = "Could not change the ratio of:\n" + "\n".join(report.failed)
            QMessageBox.warning(
                self, config.APP_NAME, f"{text}\n\n{skipped}" if skipped else text
            )
        elif skipped:
            QMessageBox.information(self, config.APP_NAME, skipped)

    def _convert_selected(self) -> None:
        """Convert the selected non-MP4 videos to MP4 (MP4-like ones skipped).

        Same flow as :meth:`_rotate_selected`: asks whether to delete the
        originals (otherwise they move to ``.vpbackup/``), then converts off
        the GUI thread behind an application-modal progress dialog; closing
        it cancels. Each finished file swaps its tile over to the new .mp4.
        """
        selected = self._encode_candidates("Converting")
        items = [item for item in selected if not is_mp4_like(item.path)]
        if not items:
            if selected:
                QMessageBox.information(
                    self, config.APP_NAME, "The selected videos already are MP4."
                )
            return
        overwrite = rotate_dialog.ask_convert_overwrite(
            self, [item.filename for item in items], len(selected) - len(items)
        )
        if overwrite is None:
            return
        signals = ConvertSignals(self)
        signals.file_done.connect(self._on_video_converted)
        signals.finished.connect(self._on_convert_finished)
        job = ConvertJob([item.path for item in items], overwrite, signals)
        self._start_encode_job(items, job, signals, "Converting videos to MP4")

    def _on_video_converted(self, src_str: str, dest_str: str) -> None:
        """*src* was converted to *dest* (.mp4): move its tile to the new file."""
        if self._closing:
            return
        src, dest = Path(src_str), Path(dest_str)
        try:
            st = dest.stat()
        except OSError:
            return
        new_item = VideoItem(dest, st.st_size, st.st_mtime)
        if src.exists():
            # The original could not be deleted: show both files.
            self._model.add_items([new_item])
            self._thumbs.request(new_item)
            return
        row = self._model.row_for(src)
        old = self._model.item_at(row) if row is not None else None
        if old is not None:
            self._thumbs.cancel_pending([old])
            self._cache.remove_items([old])
        # A replayed scan cache must not resurrect the dead source path.
        self._db.remove_scan_entries([src.as_posix()])
        self._note_moved(src, dest)
        row = self._model.row_for(src)
        if row is not None and self._model.row_for(dest) is None:
            # In place: the tile keeps its selection (and, sorted by date,
            # its position — the timestamps carried over).
            self._model.rename_item(row, new_item)
        else:
            self._model.remove_items([src])
            self._model.add_items([new_item])
        self._thumbs.request(new_item)

    def _on_convert_finished(self, report: ConvertReport) -> None:
        if not self._end_encode_job():
            return
        log.info(
            "conversion %s: %d converted, %d failed",
            "cancelled" if report.cancelled else "finished",
            len(report.converted), len(report.failed),
        )
        if report.failed:
            QMessageBox.warning(
                self, config.APP_NAME,
                "Could not convert:\n" + "\n".join(report.failed),
            )

    def _frames_root(self) -> Path | None:
        """Custom folder for frames folders (Settings); None = next to the video."""
        value = self._settings.value(config.SETTING_FRAMES_DIR)
        if isinstance(value, str) and value.strip():
            return Path(value)
        return None

    def _extract_frames_selected(self) -> None:
        """Extract the frames of the selected videos as images.

        Asks for the image format (PNG, fast PNG, JPEG) and how many frames
        per second to keep (a typed rate, or all of them). Each video gets a
        ``<name>_frames`` folder next to it, or inside the custom location
        chosen in Settings. Runs off the GUI thread behind
        the application-modal progress dialog; closing it cancels and
        removes the partial folder. The videos are not modified.
        """
        items = self._encode_candidates("Extracting frames from")
        if not items:
            return
        root = self._frames_root()
        options = rotate_dialog.ask_frame_options(
            self, [item.filename for item in items], root
        )
        if options is None:
            return
        signals = FramesSignals(self)
        signals.finished.connect(self._on_frames_finished)
        job = FramesJob([item.path for item in items], signals, root, options)
        # No items handed over: the sources stay as they are, so their
        # queued thumbnails must not be dropped.
        self._start_encode_job([], job, signals, "Extracting frames")

    def _on_frames_finished(self, report: FramesReport) -> None:
        if not self._end_encode_job():
            return
        log.info(
            "frame extraction %s: %d extracted, %d failed",
            "cancelled" if report.cancelled else "finished",
            len(report.extracted), len(report.failed),
        )
        if report.failed:
            QMessageBox.warning(
                self, config.APP_NAME,
                "Could not extract frames from:\n" + "\n".join(report.failed),
            )

    def _rename_selected(self) -> None:
        """F2: rename the one selected video file (stem only, ext fixed).

        Renaming changes the file's cache identity (``vid`` hashes the
        path), so the cached row + JPEG are migrated to the new identity
        (rule 4: no re-extraction), the scan cache is patched (a reopening
        must not replay the dead path), and the model row is replaced —
        its resort moves the tile into the new sort position and the
        persistent-index remap carries the selection along.
        """
        if self._closing:
            return
        rows = sorted(
            i.row() for i in self._grid.selectionModel().selectedRows()
        )
        if len(rows) != 1:
            return  # rename is a single-file action (v1)
        row = rows[0]
        item = self._model.item_at(row)
        if item is None:
            return
        stem = rename_dialog.ask_new_stem(self, item.filename)
        if stem is None:
            return
        _, ext = rename_dialog.split_stem(item.filename)
        new_path = item.path.with_name(stem + ext)
        # Exact string compare: Path equality is case-insensitive on
        # Windows, where a case-only rename IS a real change.
        if new_path.name == item.path.name:
            return
        self._player.leave()
        self._grid.clear_hover()
        try:
            item.path.rename(new_path)
        except FileExistsError:
            # A different file already owns the name. exists() cannot make
            # this call before the rename: on a case-insensitive filesystem
            # it also answers True for a case-only rename of this very file
            # (a.mp4 -> A.mp4), which is legal. The rename itself is the
            # race-free check.
            QMessageBox.warning(
                self,
                config.APP_NAME,
                f"A file named {new_path.name} already exists.",
            )
            return
        except OSError as exc:
            QMessageBox.warning(
                self, config.APP_NAME, f"Rename failed: {exc}"
            )
            return

        st = new_path.stat()
        new_item = VideoItem(new_path, st.st_size, st.st_mtime)
        thumb = self._cache.rename(item, new_item)
        if thumb is not None:
            new_item = new_item.with_thumbnail(thumb, item.aspect)
        self._db.rename_scan_entry(
            item.path.as_posix(), new_path.as_posix()
        )
        # Re-resolve: nothing between ask_new_stem and here should have
        # moved rows, but the model's contract says a row is only valid
        # immediately after row_for().
        row = self._model.row_for(item.path)
        if row is None:
            return  # the folder switched under the dialog; file is renamed
        # Record only after the bail-out: _open_folder cleared the map for
        # the new folder, and an entry for the OLD folder must not leak into
        # the new session's scan remapping.
        self._note_moved(item.path, new_path)
        self._model.rename_item(row, new_item)
        if not new_item.thumb_ready:
            self._thumbs.request(new_item)
        self._refresh_search_filter()
        self._update_status()

    # -- shutdown ------------------------------------------------------------------------

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        # Re-entrancy guard: the drain loop below keeps processing the event
        # queue, so from here on every mutation reachable through a queued
        # event (_browse, _open_folder, late scan results/errors, thumb
        # updates, and every pointer gesture in the grid) is a no-op. Nothing
        # can start new workers or change the model mid-close.
        self._closing = True
        # Remember the window geometry + sidebar split no matter what the exit
        # dialog decides below; sync now so it is on disk even if teardown
        # hits a snag.
        self._settings.setValue(config.SETTING_WINDOW_GEOMETRY, self.saveGeometry())
        self._settings.setValue(
            config.SETTING_SIDEBAR_SPLITTER, self._splitter.saveState()
        )
        self._settings.setValue(
            config.SETTING_QUICK_ACCESS_SPLITTER, self._sidebar_pane.saveState()
        )
        self._settings.setValue(config.SETTING_TILE_SCALE, self._grid.tile_scale)
        self._settings.sync()
        folder = self._current_folder
        # Ask before draining so the user is not kept waiting for workers.
        choices = (
            exit_dialog.ask_exit_choices(self, folder, self._model.count())
            if folder is not None
            else None
        )
        self._player.leave()
        if self._encode_job is not None:
            # Stop ffmpeg; the drain below waits for the job to report back
            # (the original of the file being encoded stays untouched).
            self._encode_job.cancel()
        if self._move_job is not None:
            # Stop the copy; the drain below waits for it to remove any
            # partial destination and leave the source intact.
            self._move_job.cancel()
        # The window is still on screen while we pump events: make the grid
        # stop answering the pointer so a stray hover cannot restart the
        # player we just stopped, nor a press pair launch an external player.
        self._grid.set_closing()
        # Let in-flight worker jobs (probing/thumbnailing) drain so they do
        # not race the database close. Bounded so closing stays snappy; the
        # database fails soft for anything that still lingers. processEvents
        # is safe here because _closing turns every queued mutation into a
        # no-op; the sleep only caps the spin between event pumps.
        deadline = time.time() + 5.0
        while (
            self._thumbs.pending_count() > 0
            or self._cache_clear_in_progress
            or self._encode_job is not None
            or self._move_job is not None
        ) and time.time() < deadline:
            QCoreApplication.processEvents()
            time.sleep(0.02)
        if self._move_job is not None:
            # Bounded drain expired: release the modal dialog anyway. The
            # worker only touches the filesystem, so a late signal into the
            # closing window is ignored (``_closing``).
            self._end_move_job()
        # Resolve both independent persistence choices after the drain: no
        # workers are still writing cache rows if the user discards them.
        if folder is not None and choices is not None:
            if choices.remember_folder:
                # Re-assert + sync so the choice is on disk, not just in this
                # QSettings instance's buffer.
                self._settings.setValue(config.SETTING_LAST_FOLDER, str(folder))
                self._settings.setValue(
                    config.SETTING_RECURSIVE, self._recursive_chk.isChecked()
                )
                self._settings.sync()
            else:
                self._forget_folder_setting()
            if not choices.keep_cache:
                self._discard_folder_cache(folder)
        self._db.close()
        super().closeEvent(event)

    def _forget_folder_setting(self) -> None:
        """Stop restoring the selected folder without touching its cache."""
        self._settings.remove(config.SETTING_LAST_FOLDER)
        self._settings.remove(config.SETTING_RECURSIVE)
        self._settings.sync()

    def _discard_folder_cache(self, folder: Path) -> None:
        """Drop cached thumbnails, metadata, and scans for *folder*."""
        removed = self._cache.purge_folder_all(folder)
        if removed:
            log.info("discarded %d cached video(s) for %s", removed, folder)

    # -- test helpers ----------------------------------------------------------------------

    @property
    def model(self) -> VideoModel:
        return self._model

    @property
    def grid(self) -> VideoGrid:
        return self._grid

    @property
    def player(self) -> PreviewPlayer:
        return self._player

    @property
    def info_bar(self) -> InfoBar:
        return self._info_bar

    @property
    def sidebar(self) -> FolderSidebar:
        return self._sidebar

    @property
    def quick_access(self) -> QuickAccessList:
        return self._quick_access
