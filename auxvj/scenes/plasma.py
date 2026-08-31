"""Band-modulated plasma field.

Each macro band bends a different sine term, so the texture visibly changes
character between a bassline, a pad and a hi-hat pattern.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene, coords


class Plasma(Scene):
    name = "plasma"
    blurb = "bands warp the field"

    def setup(self) -> None:
        self.xx, self.yy = coords(self.rows, self.cols, self.ctx.cell_aspect)
        self.d = np.sqrt(self.xx ** 2 + self.yy ** 2)
        self.warp = 0.0

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        self.warp += dt * (0.3 + 2.5 * f.bass)
        t = self.t

        v = np.sin(self.xx * (2.5 + 3.0 * f.lowmid) + t * 1.1)
        v += np.sin(self.yy * (3.0 + 3.5 * f.mid) + t * 1.37)
        v += np.sin((self.xx + self.yy) * (2.0 + 2.0 * f.highmid) + t * 0.83)
        v += 2.0 * np.sin(self.d * (4.0 + 7.0 * f.sub) - self.warp * 2.0)

        v = v / 5.0                     # -> roughly -1..1
        inten = 0.5 + 0.5 * v

        # Beat sharpens the field into bands instead of just brightening it.
        contrast = 1.0 + 2.5 * f.beat_pulse + 1.5 * max(0.0, f.energy_ratio - 1.0)
        inten = np.clip((inten - 0.5) * contrast + 0.5, 0.0, 1.0)
        inten *= 0.35 + 0.65 * max(f.energy, 0.2)

        tone = np.mod(inten * 0.6 + self.warp * 0.08, 1.0).astype(np.float32)
        canvas.draw_field(inten, tone, blend="set")
