"""Topographic isolines over a slowly churning field.

Line work rather than fills, which reads as technical and cold instead of
psychedelic. The number of contour levels rises with tension, so the image gets
denser as a track builds.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene, coords


class Contours(Scene):
    name = "contours"
    blurb = "moving topographic isolines"

    def setup(self) -> None:
        self.xx, self.yy = coords(self.rows, self.cols, self.ctx.cell_aspect)
        self.phase = 0.0
        self.levels = 3.5

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        self.phase += dt * (0.3 + 1.8 * f.bass)

        # Keep the contour spacing well above the cell size. The field swings
        # about +/-2, so more than ~7 levels puts lines closer together than the
        # grid can resolve and they alias into speckle instead of reading as
        # lines at all.
        target = 2.5 + 3.0 * f.tension + 1.5 * f.highmid
        self.levels += (target - self.levels) * min(1.0, 2.0 * dt)

        # A few drifting hills; cheap, and smooth enough for clean isolines.
        h = np.sin(self.xx * 1.7 + self.phase * 0.8) * np.cos(self.yy * 1.9 - self.phase * 0.6)
        h += 0.7 * np.sin((self.xx * 0.9 + self.yy * 1.3) * 1.6 + self.t * 0.7)
        h += 0.5 * np.sin(np.sqrt(self.xx ** 2 + self.yy ** 2) * 3.0 - self.phase * 1.4)
        h *= 0.45 + 0.55 * (0.5 + 0.5 * f.lowmid)

        # Isolines: bright wherever the field crosses a level.
        u = h * self.levels
        edge = np.abs(u - np.round(u))
        field = np.clip(1.0 - edge * 4.2, 0.0, 1.0) ** 0.8
        field *= 0.72 + 0.28 * max(f.energy, 0.2)
        field = np.clip(field * (0.85 + 0.35 * f.beat_pulse), 0.0, 1.0)

        tone = np.clip(np.mod(h * 0.4 + 0.5, 1.0) * 0.7 + 0.3 * f.tension,
                       0.0, 1.0).astype(np.float32)
        canvas.draw_field(field, tone, blend="set")
