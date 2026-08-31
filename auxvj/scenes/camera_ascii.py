"""Live camera as ASCII, driven by the music.

Modes (auto-cycled per phrase, or forced with the mode key):
  luma    -- straight luminance ramp
  edges   -- Sobel outlines, which stay legible on a TV across a room
  ghost   -- luminance with motion trails
  thresh  -- hard posterised cut, high contrast for a dark club
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene

MODES = ("luma", "edges", "ghost", "thresh")


class CameraAscii(Scene):
    name = "camera"
    wants_camera = True
    blurb = "live camera -> ascii"

    def setup(self) -> None:
        self.prev = np.zeros((self.rows, self.cols), np.float32)
        self.trail = np.zeros((self.rows, self.cols), np.float32)
        self.mode_i = 0
        self.no_signal_t = 0.0
        self._row_idx = np.arange(self.rows, dtype=np.float32)
        self._col_idx = np.arange(self.cols, dtype=np.int32)

    def cycle_mode(self, delta: int = 1) -> None:
        self.mode_i = (self.mode_i + delta) % len(MODES)

    @property
    def mode(self) -> str:
        return MODES[self.mode_i]

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        cam = self.ctx.camera
        grid = None
        if cam is not None and cam.available:
            aspect = self.ctx.cell_aspect
            if self.mode == "edges":
                grid = cam.edges_grid(self.rows, self.cols, aspect)
            else:
                grid = cam.grid(self.rows, self.cols, aspect)

        if grid is None:
            self._no_signal(dt, f, canvas)
            return

        g = grid.astype(np.float32)

        # Auto-level: the camera's own exposure is unreliable in club lighting.
        lo, hi = np.percentile(g, 2.0), np.percentile(g, 98.0)
        if hi - lo < 0.03:
            # A frame with no contrast means a covered lens or a pitch-dark
            # room. Say so rather than showing an unexplained black screen.
            self._no_signal(dt, f, canvas)
            canvas.text(self.rows // 2 + 2, 0, "(camera has no contrast - lens covered?)",
                        (200, 140, 60), center=True)
            return
        g = np.clip((g - lo) / (hi - lo), 0.0, 1.0)

        if self.mode == "ghost":
            motion = np.abs(g - self.prev)
            self.prev = g
            self.trail = np.maximum(self.trail * (0.86 - 0.2 * f.high), motion * 4.0)
            g = np.clip(g * 0.45 + self.trail, 0.0, 1.0)
        elif self.mode == "thresh":
            cut = 0.45 - 0.18 * f.bass
            g = np.clip((g - cut) * (3.0 + 5.0 * f.energy) + 0.5, 0.0, 1.0)
            g = np.round(g * 3.0) / 3.0

        # Beat makes the image bloom rather than just brighten.
        gamma = 1.0 - 0.45 * f.beat_pulse - 0.15 * f.bass
        g = np.power(np.clip(g, 0.0, 1.0), max(0.25, gamma))

        # Bass ripples the rows horizontally; subtle at low energy, wild at a drop.
        amp = f.bass * (2.0 + 10.0 * max(0.0, f.energy_ratio - 1.0))
        if amp > 0.4:
            shift = (np.sin(self._row_idx * 0.22 + self.t * 3.0) * amp).astype(np.int32)
            cidx = (self._col_idx[None, :] - shift[:, None]) % self.cols
            g = np.take_along_axis(g, cidx, axis=1)

        # Highs sparkle as scattered hits in the bright regions.
        if f.high > 0.35:
            n = int(self.rows * self.cols * 0.02 * f.high)
            if n > 0:
                ys = self.ctx.rng.integers(0, self.rows, n)
                xs = self.ctx.rng.integers(0, self.cols, n)
                g[ys, xs] = np.minimum(1.0, g[ys, xs] + 0.5 * f.high)

        # Colour drifts with the spectral centre of mass, so the picture takes
        # on the character of the track instead of sitting on one hue.
        tone = np.clip(g * 0.75 + 0.25 * (0.3 + 0.7 * f.highmid), 0.0, 1.0)
        canvas.draw_field(g, tone, blend="set")

    def _no_signal(self, dt: float, f: Features, canvas: Canvas) -> None:
        """Camera off or unavailable -- still give the room something reactive."""
        self.no_signal_t += dt
        rng = self.ctx.rng
        noise = rng.random((self.rows, self.cols)).astype(np.float32)
        band = np.interp(
            np.linspace(0, len(f.bands) - 1, self.rows),
            np.arange(len(f.bands)), f.bands,
        ).astype(np.float32)
        g = noise * (0.15 + 0.85 * band[:, None]) * (0.4 + 0.6 * f.energy)
        roll = int(self.no_signal_t * 20) % max(self.rows, 1)
        g = np.roll(g, roll, axis=0)
        canvas.draw_field(np.clip(g, 0, 1), blend="set")
        msg = "NO CAMERA SIGNAL"
        canvas.text(self.rows // 2, 0, msg, (200, 60, 60), center=True)
