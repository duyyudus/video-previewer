"""Background file moves for a drag-and-drop batch (QRunnable).

The sidebar hands a batch of source/target pairs to this job. A move within
one volume is an atomic rename; crossing volumes copies the bytes in chunks
and then removes the source, reporting byte-level progress. The GUI thread
stays free to paint the progress dialog, and a cancellation removes a partial
copy while leaving the source untouched.
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Signal, Slot

log = logging.getLogger(__name__)

#: Read/write block for a cross-volume copy (also the progress granularity).
_CHUNK_SIZE = 1024 * 1024
#: Throttle progress signals during a copy; start/end updates are forced.
_PROGRESS_INTERVAL_S = 0.05


@dataclass(slots=True, frozen=True)
class MoveRequest:
    """One file to move; *size* weights the overall progress."""

    source: Path
    target: Path
    size: int


@dataclass(slots=True)
class MoveReport:
    moved: list[tuple[Path, Path]] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)  # "name: reason"
    cancelled: bool = False


class MoveSignals(QObject):
    progress = Signal(int, str)  # overall permille, status text
    finished = Signal(object)    # MoveReport


class _MoveCancelledError(Exception):
    """Internal: unwinds a copy and removes the partial destination."""


class MoveJob(QRunnable):
    """Move a batch of files off the GUI thread, reporting overall progress."""

    def __init__(self, requests: list[MoveRequest], signals: MoveSignals) -> None:
        super().__init__()
        self._requests = list(requests)
        self._signals = signals
        self._cancel = threading.Event()
        # Progress bookkeeping (worker thread only).
        self._total = 1.0
        self._done = 0.0
        self._weight = 0.0
        self._base = ""
        self._status = ""
        self._last_emit = 0.0
        self.setAutoDelete(True)

    def cancel(self) -> None:
        """Thread-safe: stops a running copy and skips remaining files."""
        self._cancel.set()

    @Slot()
    def run(self) -> None:
        report = MoveReport()
        try:
            self._move_all(report)
        except Exception as exc:  # noqa: BLE001 - never lose the finished signal
            log.exception("move job failed")
            report.failed.append(f"unexpected error: {exc}")
        finally:
            report.cancelled = self._cancel.is_set()
            self._signals.finished.emit(report)

    # -- driver ---------------------------------------------------------------------

    def _move_all(self, report: MoveReport) -> None:
        count = len(self._requests)
        self._total = float(sum(max(1, r.size) for r in self._requests) or 1)
        self._done = 0.0
        for n, request in enumerate(self._requests, 1):
            if self._cancel.is_set():
                return
            self._weight = float(max(1, request.size))
            self._base = f"Moving {n} of {count}: {request.source.name}"
            self._status = self._base
            self._emit(0.0, force=True)
            try:
                self._move_one(request.source, request.target)
            except _MoveCancelledError:
                return
            except OSError as exc:
                report.failed.append(
                    f"{request.source.name}: {exc.strerror or exc}"
                )
            else:
                report.moved.append((request.source, request.target))
                log.info("moved %s -> %s", request.source, request.target)
            self._done += self._weight
            self._status = self._base
            self._emit(0.0, force=True)

    def _move_one(self, src: Path, dst: Path) -> None:
        """Rename *src* to *dst*, falling back to a chunked copy across volumes."""
        if dst.exists():
            raise FileExistsError(f"{dst} already exists")
        try:
            os.rename(src, dst)
            return
        except OSError as exc:
            if not _is_cross_device(exc):
                raise
        # A different volume cannot be renamed: copy, then remove the source.
        self._status = f"{self._base}\nCopying to {dst.parent}"
        self._emit(0.0, force=True)
        self._copy_across(src, dst)
        self._status = self._base

    def _copy_across(self, src: Path, dst: Path) -> None:
        size = max(1, src.stat().st_size)
        created = False
        try:
            with src.open("rb") as fin:
                with dst.open("xb") as fout:
                    created = True
                    copied = 0
                    while True:
                        if self._cancel.is_set():
                            raise _MoveCancelledError
                        chunk = fin.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        fout.write(chunk)
                        copied += len(chunk)
                        self._emit(min(1.0, copied / size))
            if self._cancel.is_set():
                raise _MoveCancelledError
            try:
                shutil.copystat(src, dst)
            except OSError as exc:
                log.warning("could not copy metadata to %s: %s", dst, exc)
            try:
                os.unlink(src)
            except OSError:
                # Do not leave a duplicate behind when the source could not be
                # removed; the original is still intact.
                if created:
                    _remove_partial(dst)
                raise
        except _MoveCancelledError:
            if created:
                _remove_partial(dst)
            raise
        except OSError:
            if created:
                _remove_partial(dst)
            raise

    def _emit(self, fraction: float, force: bool = False) -> None:
        """Overall progress: finished files plus *fraction* of the current one."""
        now = time.monotonic()
        if not force and now - self._last_emit < _PROGRESS_INTERVAL_S:
            return
        self._last_emit = now
        permille = int(1000 * (self._done + self._weight * fraction) / self._total)
        self._signals.progress.emit(min(1000, max(0, permille)), self._status)


def _is_cross_device(exc: OSError) -> bool:
    """True for the platform's "cannot rename across volumes" error."""
    return exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17


def _remove_partial(path: Path) -> None:
    """Best-effort removal of a partially copied destination."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("could not remove partial copy %s: %s", path, exc)
