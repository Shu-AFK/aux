"""Kaleidoscope. Fold count follows the section, so a breakdown looks calm and
a drop shatters into many segments."""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene, coords


class Kaleido(Scene):
    name = "kaleido"
    blurb = "mirrored mandala, folds follow the vibe"

    def setup(self) -> None:
        self.xx, self.yy = coords(self.rows, self.cols, self.ctx.cell_aspect)
        self.r = np.sqrt(self.xx ** 2 + self.yy ** 2)
        self.a = np.arctan2(self.yy, self.xx)
        self.spin = 0.0
        self.folds = 6.0

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        self.spin += dt * (0.15 + 1.4 * f.mid + 0.8 * f.tension)

        target = 4.0 + 12.0 * f.tension + 4.0 * f.highmid
        self.folds += (target - self.folds) * min(1.0, 2.0 * dt)
        n = max(3.0, self.folds)

        seg = 2.0 * np.pi / n
        # Fold the angle into one wedge, then *normalise* it to 0..1 across
        # that wedge. Using the folded angle directly spans only ~pi/n radians,
        # so every sine of it is nearly constant and the whole thing collapses
        # into plain radial banding.
        af = np.abs(((self.a + self.spin) % seg) - seg * 0.5)
        v = af / (seg * 0.5)
        u = self.r

        w1 = np.sin(u * (5.0 + 7.0 * f.bass) - self.t * 1.8)
        w2 = np.sin(v * np.pi * (2.0 + 4.0 * f.highmid) + self.t * 0.9)
        w3 = np.sin((u * 3.0 + v * 5.0) * (1.0 + f.mid) - self.t * 1.2)
        inten = 0.5 + 0.5 * (w1 * 0.40 + w2 * 0.35 + w3 * 0.25)

        contrast = 1.1 + 2.0 * f.beat_pulse + 2.0 * f.tension
        inten = np.clip((inten - 0.5) * contrast + 0.5, 0.0, 1.0)
        inten *= np.clip(1.35 - self.r * 0.5, 0.0, 1.0)      # soften the corners
        inten *= 0.45 + 0.55 * max(f.energy, 0.2)

        tone = np.clip(np.mod(u * 0.35 + self.spin * 0.08, 1.0) * 0.6
                      + 0.4 * inten, 0.0, 1.0).astype(np.float32)
        canvas.draw_field(inten, tone, blend="set")
