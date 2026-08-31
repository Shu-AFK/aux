"""Scrolling spectrum ridgelines -- the "Unknown Pleasures" look.

Each line is one spectrum snapshot; older lines recede upward and shrink, so
the whole history of the track is on screen at once. Reads as motion from the
back of a room even when the music is fairly static.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene, scatter


class Ridges(Scene):
    name = "ridges"
    blurb = "scrolling spectrum ridgelines"

    def setup(self) -> None:
        self.n_lines = max(8, min(40, self.rows - 2))
        self.hist = np.zeros((self.n_lines, self.cols), np.float32)
        self.acc = 0.0
        self.cols_ax = np.arange(self.cols, dtype=np.float32)
        j = np.arange(self.n_lines, dtype=np.float32)[:, None]
        # Newest line at the bottom; older ones recede and compress upward.
        self.base = (self.rows - 1) - (j / self.n_lines) * (self.rows - 1) * 0.92
        self.persp = 1.0 - 0.55 * (j / self.n_lines)
        # 1-D on purpose: j is a column vector, so reusing it here would add an
        # axis and broadcast the weights to (n_lines, n_lines, cols).
        self.fade = (1.0 - 0.75 * (np.arange(self.n_lines, dtype=np.float32)
                                   / self.n_lines)).astype(np.float32)

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        # Push a new line ~24x/sec, a little faster when the track is busy.
        rate = 20.0 + 18.0 * f.energy
        self.acc += dt
        step = 1.0 / rate
        while self.acc >= step:
            self.acc -= step
            n = len(f.bands)
            line = np.interp(np.linspace(0, n - 1, self.cols),
                             np.arange(n), f.bands).astype(np.float32)
            self.hist = np.roll(self.hist, 1, axis=0)
            self.hist[0] = line

        amp = (self.rows * 0.42) * (0.45 + 0.55 * max(f.energy, 0.25)) * (1.0 + 0.5 * f.tension)
        y = self.base - self.hist * amp * self.persp
        x = np.broadcast_to(self.cols_ax[None, :], y.shape)
        bright = (0.30 + 0.70 * self.hist) * self.fade[:, None]

        field = scatter(self.rows, self.cols, y.ravel(), x.ravel(), bright.ravel())
        field = np.clip(field, 0.0, 1.0)
        # Colour by depth so the newest ridge stands clear of the history.
        tone = np.clip(field * 0.55 + 0.45 * f.tension, 0.0, 1.0).astype(np.float32)
        canvas.draw_field(field, tone, blend="set")
