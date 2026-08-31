"""Warp starfield. Onsets fire bursts, energy sets cruising speed."""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene, scatter


class Starfield(Scene):
    name = "starfield"
    blurb = "warp stars, onsets burst"

    N = 1400

    def setup(self) -> None:
        rng = self.ctx.rng
        self.ar = (self.cols * self.ctx.cell_aspect) / max(self.rows, 1)
        self.x = rng.uniform(-1.0, 1.0, self.N).astype(np.float32) * self.ar
        self.y = rng.uniform(-1.0, 1.0, self.N).astype(np.float32)
        self.z = rng.uniform(0.05, 1.0, self.N).astype(np.float32)
        self.boost = 0.0

    def _respawn(self, mask: np.ndarray) -> None:
        n = int(mask.sum())
        if n == 0:
            return
        rng = self.ctx.rng
        self.x[mask] = rng.uniform(-1.0, 1.0, n).astype(np.float32) * self.ar
        self.y[mask] = rng.uniform(-1.0, 1.0, n).astype(np.float32)
        self.z[mask] = 1.0

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        if f.onset and f.onset_strength > 0.4:
            self.boost = min(2.5, self.boost + 1.8 * f.onset_strength)
        self.boost *= max(0.0, 1.0 - 4.0 * dt)

        speed = 0.12 + 0.75 * f.energy + 0.9 * f.bass + self.boost
        prev_z = self.z.copy()
        self.z -= speed * dt
        self._respawn(self.z < 0.04)

        cx, cy = self.cols / 2.0, self.rows / 2.0
        # Near stars dominate, but keep distant ones visible rather than black.
        bright = 0.25 + 0.95 * np.clip(1.0 - self.z, 0.0, 1.0) ** 1.5

        def project(z):
            sx = self.x / np.maximum(z, 0.04)
            sy = self.y / np.maximum(z, 0.04)
            return cy + sy * cy, cx + (sx / self.ar) * cx

        r1, c1 = project(self.z)
        field = scatter(self.rows, self.cols, r1, c1, bright)

        # Streaks: a second sample from where the star just was.
        if speed > 0.5:
            r0, c0 = project(prev_z)
            for a in (0.35, 0.7):
                field += scatter(
                    self.rows, self.cols,
                    r0 + (r1 - r0) * a, c0 + (c1 - c0) * a,
                    bright * (0.55 * (1.0 - a)),
                )

        field = np.clip(field, 0.0, 1.0)
        field *= 0.6 + 0.4 * max(f.energy, 0.3)
        # No separate colour field: letting intensity drive the LUT is exactly
        # the depth cue a starfield wants.
        canvas.draw_field(np.clip(field, 0.0, 1.0), blend="set")
