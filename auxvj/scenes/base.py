"""Scene interface and shared helpers."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from ..analysis import Features
from ..camera import Camera
from ..canvas import Canvas
from ..glyphs import GlyphAtlas


@dataclass
class Context:
    atlas: GlyphAtlas
    camera: Camera | None
    rng: np.random.Generator
    #: Video files offered to the video scene (from the config).
    videos: list = field(default_factory=list)
    #: Banner messages; may contain {bpm} and {section} placeholders.
    messages: list = field(default_factory=list)

    @property
    def cell_aspect(self) -> float:
        """Width/height of one character cell -- scenes need this to draw
        circles that look round rather than squashed."""
        return self.atlas.cell_w / self.atlas.cell_h


class Scene:
    name = "scene"
    wants_camera = False
    #: Short line shown in the HUD.
    blurb = ""

    @classmethod
    def available(cls, ctx: "Context") -> bool:
        """Whether this scene can do anything useful in this session.

        A scene that answers False is left out of the rotation entirely rather
        than showing a placeholder, so the number keys stay dense and
        auto-switching never lands on a dead screen.
        """
        return True

    def __init__(self, ctx: Context, rows: int, cols: int):
        self.ctx = ctx
        self.rows = rows
        self.cols = cols
        self.t = 0.0
        self.setup()

    def setup(self) -> None:
        """Allocate grid-sized state. Called on construction and on resize."""

    def resize(self, rows: int, cols: int) -> None:
        self.rows, self.cols = rows, cols
        self.setup()

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        raise NotImplementedError


def scatter(rows: int, cols: int, ys: np.ndarray, xs: np.ndarray,
            weights: np.ndarray | None = None) -> np.ndarray:
    """Accumulate points into a grid. bincount beats np.add.at by a wide
    margin at the point counts these scenes use."""
    if ys.size == 0:
        return np.zeros((rows, cols), np.float32)
    yi = ys.astype(np.int32)
    xi = xs.astype(np.int32)
    ok = (yi >= 0) & (yi < rows) & (xi >= 0) & (xi < cols)
    if not ok.any():
        return np.zeros((rows, cols), np.float32)
    yi, xi = yi[ok], xi[ok]
    w = None if weights is None else np.asarray(weights, np.float32)[ok]
    flat = yi * cols + xi
    out = np.bincount(flat, weights=w, minlength=rows * cols)
    return out.reshape(rows, cols).astype(np.float32)


def coords(rows: int, cols: int, cell_aspect: float):
    """Centred coordinate grids, aspect-corrected so shapes look right."""
    y = (np.arange(rows, dtype=np.float32) - (rows - 1) / 2.0) / max(rows / 2.0, 1.0)
    x = (np.arange(cols, dtype=np.float32) - (cols - 1) / 2.0) / max(cols / 2.0, 1.0)
    # Stretch x by the true display aspect so circles come out circular.
    x = x * ((cols * cell_aspect) / max(rows, 1))
    xx, yy = np.meshgrid(x, y)
    return xx.astype(np.float32), yy.astype(np.float32)


def smoothstep(a: float, b: float, x: np.ndarray) -> np.ndarray:
    t = np.clip((x - a) / max(b - a, 1e-6), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)
