"""Falling glyph rain.

Columns are seeded across the spectrum: a column's fall speed follows the band
it sits on, so hats drive the right of the screen and the kick drives the left.
Writes literal random glyphs through the overlay rather than the density ramp,
because the randomness *is* the look.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from ..glyphs import MATRIX_CHARS
from ..palette import LUTS
from .base import Scene

ASCII_FALLBACK = "01<>[]{}/\\|=+*#$%&@!?~^"


class Matrix(Scene):
    name = "matrix"
    blurb = "glyph rain, per-column bands"

    def setup(self) -> None:
        rng = self.ctx.rng
        atlas = self.ctx.atlas
        pool = atlas.supported(MATRIX_CHARS)
        if len(pool) < 8:  # font has no katakana -- ASCII noise reads fine too
            pool = atlas.supported(ASCII_FALLBACK)
        self.pool = np.array(pool or [atlas.space], np.int32)

        self.head = rng.uniform(-self.rows, 0, self.cols).astype(np.float32)
        self.length = rng.integers(max(4, self.rows // 6), max(6, self.rows), self.cols).astype(np.float32)
        self.rate = rng.uniform(0.6, 1.6, self.cols).astype(np.float32)
        self.glyphs = rng.choice(self.pool, size=(self.rows, self.cols))
        self.rowsv = np.arange(self.rows, dtype=np.float32)[:, None]

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        n = len(f.bands)
        colband = np.interp(
            np.linspace(0, n - 1, self.cols), np.arange(n), f.bands
        ).astype(np.float32)

        speed = self.rate * (6.0 + 30.0 * (0.25 + 0.75 * colband)) * (0.35 + 0.65 * max(f.energy, 0.2))
        self.head += speed * dt

        done = self.head - self.length > self.rows
        if done.any():
            rng = self.ctx.rng
            k = int(done.sum())
            self.head[done] = -rng.uniform(0, self.rows * 0.5, k).astype(np.float32)
            self.length[done] = rng.integers(
                max(4, self.rows // 6), max(6, self.rows), k
            ).astype(np.float32)

        # Onsets restart a handful of columns so hits are visible immediately.
        if f.onset and f.onset_strength > 0.45:
            rng = self.ctx.rng
            k = max(1, int(self.cols * 0.12 * f.onset_strength))
            sel = rng.integers(0, self.cols, k)
            self.head[sel] = 0.0

        # Churn a slice of the glyph field each frame; highs churn it faster.
        churn = 0.02 + 0.18 * f.high
        mask = self.ctx.rng.random((self.rows, self.cols)) < churn
        if mask.any():
            self.glyphs[mask] = self.ctx.rng.choice(self.pool, size=int(mask.sum()))

        d = self.rowsv - self.head[None, :]
        inten = np.where((d >= 0) & (d < self.length[None, :]),
                         1.0 - d / np.maximum(self.length[None, :], 1e-3), 0.0)
        inten = np.clip(inten, 0.0, 1.0) ** 1.4
        headmask = (d >= 0) & (d < 1.2)

        canvas.draw_field(inten, blend="set")
        live = inten > 0.04
        canvas.ov_idx[live] = self.glyphs[live]
        # Colour comes from the active palette so the rain restyles with the rest.
        lut = canvas.active_lut if canvas.active_lut is not None else LUTS["phosphor"]
        col = lut[np.clip(inten * 255.0, 0, 255).astype(np.uint8)]
        col[headmask] = (255, 255, 255)
        canvas.ov_fg[live] = col[live]
