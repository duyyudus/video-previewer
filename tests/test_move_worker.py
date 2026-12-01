"""Background move job: progress, cross-volume copy, collision, cancellation."""

from __future__ import annotations

import errno

from video_previewer.workers import move_worker
from video_previewer.workers.move_worker import MoveJob, MoveRequest, MoveSignals


def _run(job: MoveJob, signals: MoveSignals) -> list:
    reports: list = []
    signals.finished.connect(reports.append)
    job.run()
    return reports


def test_move_job_renames_and_reports_overall_progress(qapp, tmp_path):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x" * 4096)
    target = tmp_path / "out"
    target.mkdir()
    dst = target / "a.mp4"

    signals = MoveSignals()
    progress: list[tuple[int, str]] = []
    signals.progress.connect(lambda p, t: progress.append((p, t)))
    job = MoveJob([MoveRequest(src, dst, src.stat().st_size)], signals)
    reports = _run(job, signals)

    assert not src.exists()
    assert dst.read_bytes() == b"x" * 4096
    assert reports[0].moved == [(src, dst)]
    assert reports[0].failed == []
    assert not reports[0].cancelled
    assert progress[0][0] == 0
    assert progress[-1][0] == 1000
    assert "Moving 1 of 1: a.mp4" in progress[-1][1]


def test_move_job_cross_volume_copy_reports_byte_progress(
    qapp, tmp_path, monkeypatch
):
    src = tmp_path / "big.mp4"
    src.write_bytes(b"x" * (move_worker._CHUNK_SIZE * 2 + 123))
    target = tmp_path / "out"
    target.mkdir()
    dst = target / "big.mp4"

    # Force the cross-volume path: the destination is still on the same test
    # volume, but the worker sees the platform's "cannot rename" error.
    def cross_device_rename(_src, _dst):
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(move_worker.os, "rename", cross_device_rename)
    monkeypatch.setattr(move_worker, "_PROGRESS_INTERVAL_S", 0.0)

    signals = MoveSignals()
    progress: list[tuple[int, str]] = []
    signals.progress.connect(lambda p, t: progress.append((p, t)))
    job = MoveJob([MoveRequest(src, dst, src.stat().st_size)], signals)
    reports = _run(job, signals)

    assert not src.exists()
    assert dst.stat().st_size == move_worker._CHUNK_SIZE * 2 + 123
    assert reports[0].moved == [(src, dst)]
    assert any(0 < p < 1000 for p, _ in progress)
    assert any("Copying to" in text for _, text in progress)
    assert progress[-1][0] == 1000


def test_move_job_cancel_mid_copy_removes_partial_and_keeps_source(
    qapp, tmp_path, monkeypatch
):
    src = tmp_path / "big.mp4"
    src.write_bytes(b"x" * (move_worker._CHUNK_SIZE * 2 + 123))
    target = tmp_path / "out"
    target.mkdir()
    dst = target / "big.mp4"

    def cross_device_rename(_src, _dst):
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(move_worker.os, "rename", cross_device_rename)
    monkeypatch.setattr(move_worker, "_PROGRESS_INTERVAL_S", 0.0)

    signals = MoveSignals()
    job = MoveJob([MoveRequest(src, dst, src.stat().st_size)], signals)
    signals.progress.connect(
        lambda p, _t: job.cancel() if 0 < p < 1000 else None
    )
    reports = _run(job, signals)

    assert reports[0].cancelled
    assert reports[0].moved == []
    assert src.exists()  # the source is untouched
    assert not dst.exists()  # the partial copy was removed


def test_move_job_reports_collision_without_touching_either_file(qapp, tmp_path):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"source")
    target = tmp_path / "out"
    target.mkdir()
    dst = target / "a.mp4"
    dst.write_bytes(b"taken")

    signals = MoveSignals()
    job = MoveJob([MoveRequest(src, dst, src.stat().st_size)], signals)
    reports = _run(job, signals)

    assert reports[0].failed
    assert "already exists" in reports[0].failed[0]
    assert src.read_bytes() == b"source"
    assert dst.read_bytes() == b"taken"
