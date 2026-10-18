"""ffmpeg-based aspect-ratio change (stretch / squash along one axis).

One side stays as it is and the other is rescaled so the picture fills the
target ratio exactly — nothing is cropped or padded. By default the height
is kept and the width changes (:attr:`ReshapeAxis.WIDTH`); keeping the width
and changing the height instead (:attr:`ReshapeAxis.HEIGHT`) can be the
better choice when it squashes rather than stretches, since squashing
invents no pixels. Square pixels are written (``setsar=1``) so every player
shows the new shape.

Everything else follows :mod:`.rotator`: the video is re-encoded with the
source codec (NVENC + CUDA decoding first, CPU fallback) at the source
bitrate — raised in proportion when stretching, so the extra pixels do not
thin out the bits per pixel; never lowered when squashing. Audio,
subtitles, chapters, and metadata are stream-copied, and the result is
installed with :func:`rotator.install_rotated` (overwrite, or keep
the original in ``.vpbackup/``).

Pure functions + one blocking :func:`reshape_file`: no Qt here — the worker
in ``workers/aspect_worker.py`` runs this off the GUI thread.
"""

from __future__ import annotations

import dataclasses
import threading
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .rotator import SourceInfo, reencode_file


class ReshapeAxis(Enum):
    """The side that is rescaled; the other one is kept."""

    WIDTH = "width"    # keep the height, stretch/squash horizontally
    HEIGHT = "height"  # keep the width, stretch/squash vertically


@dataclass(frozen=True, slots=True)
class AspectRatio:
    width: int
    height: int

    @property
    def label(self) -> str:
        return f"{self.width}:{self.height}"

    def width_for(self, height: int) -> int:
        """Output width at *height* (even, as :meth:`video_filter` makes it)."""
        return int(height * self.width / self.height / 2) * 2

    def height_for(self, width: int) -> int:
        """Output height at *width* (even, as :meth:`video_filter` makes it)."""
        return int(width * self.height / self.width / 2) * 2

    def video_filter(self, axis: ReshapeAxis = ReshapeAxis.WIDTH) -> str:
        # Keep the (display-oriented) other side; even size for 4:2:0 chroma.
        if axis is ReshapeAxis.HEIGHT:
            scale = f"scale=w=iw:h=trunc(iw*{self.height}/{self.width}/2)*2"
        else:
            scale = f"scale=w=trunc(ih*{self.width}/{self.height}/2)*2:h=ih"
        return f"{scale},setsar=1"


#: Context-menu presets, widest first.
PRESETS: tuple[AspectRatio, ...] = (
    AspectRatio(21, 9),
    AspectRatio(16, 9),
    AspectRatio(16, 10),
    AspectRatio(3, 2),
    AspectRatio(4, 3),
    AspectRatio(1, 1),
    AspectRatio(3, 4),
    AspectRatio(9, 16),
)


def _sides(
    info: SourceInfo, ratio: AspectRatio, axis: ReshapeAxis
) -> tuple[int, int] | None:
    """(source, output) length of the rescaled side; None if unknown."""
    w, h = info.display_width, info.display_height
    if not w or not h:
        return None
    if axis is ReshapeAxis.HEIGHT:
        return h, ratio.height_for(w)
    return w, ratio.width_for(h)


def already_at(
    info: SourceInfo, ratio: AspectRatio, axis: ReshapeAxis = ReshapeAxis.WIDTH
) -> bool:
    """True when *info*'s picture already has *ratio* (re-encoding would only
    cost quality). Unknown geometry is never "already there"."""
    sides = _sides(info, ratio, axis)
    # The filter rounds to an even size: within a couple of pixels is a match.
    return sides is not None and abs(sides[1] - sides[0]) <= 2


def target_bitrate(
    info: SourceInfo, ratio: AspectRatio, axis: ReshapeAxis = ReshapeAxis.WIDTH
) -> int | None:
    """Source video bitrate scaled by the pixel gain (never below the source).

    A stretch adds interpolated pixels only; scaling the bitrate with the
    pixel count slightly overshoots what they need, erring toward quality.
    """
    sides = _sides(info, ratio, axis)
    if not info.video_bitrate or sides is None:
        return info.video_bitrate
    return round(info.video_bitrate * max(1.0, sides[1] / sides[0]))


def temp_output_path(src: Path) -> Path:
    """Scratch file next to *src*: dot-prefixed so no scan ever lists it."""
    return src.with_name(f".{src.stem}.reshaping{src.suffix}")


def reshape_file(
    src: Path,
    out: Path,
    ratio: AspectRatio,
    info: SourceInfo | None,
    *,
    axis: ReshapeAxis = ReshapeAxis.WIDTH,
    use_cuda: bool,
    on_progress: Callable[[float], None] | None = None,
    on_encoder: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    ffmpeg: str | None = None,
) -> str:
    """Encode *src* stretched along *axis* to *ratio* into *out*; returns the encoder used.

    Raises :class:`rotator.RotateCancelledError` on cancel and
    :class:`rotator.RotateError` when every encoder failed; *out* never
    survives either.
    """
    if info is not None:
        info = dataclasses.replace(info, video_bitrate=target_bitrate(info, ratio, axis))
    return reencode_file(
        src, out, ratio.video_filter(axis), info,
        use_cuda=use_cuda, on_progress=on_progress, on_encoder=on_encoder,
        cancel_event=cancel_event, ffmpeg=ffmpeg, action="changing ratio of",
    )
