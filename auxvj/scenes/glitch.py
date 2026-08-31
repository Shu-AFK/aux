"""Datamosh corruption: block displacement, tearing and channel offset.

Built from a blocky spectrum base rather than an image, so it needs no camera
and stays legible. Onsets tear it, and a drop shreds it completely.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene


class Glitch(Scene):
    name = "glitch"
    blurb = "block displacement and tearing"

    def setup(self) -> None:
        self.corrupt = 0.0
        self.base = np.zeros((self.rows, self.cols), np.float32)
        self.cols_idx = np.arange(self.cols, dtype=np.int32)[None, :]
        self.scroll = 0.0

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        rng = self.ctx.rng
        self.scroll += dt * (2.0 + 12.0 * f.energy)

        if f.onset and f.onset_strength > 0.45:
            self.corrupt = min(1.0, self.corrupt + 0.7 * f.onset_strength)
        if f.drop_event:
            self.corrupt = 1.0
        self.corrupt *= float(np.exp(-dt * 2.2))
        amount = np.clip(self.corrupt * 0.7 + f.tension * 0.4, 0.0, 1.0)

        # Blocky base built from the spectrum, quantised so it reads as data.
        n = len(f.bands)
        b = np.interp(np.linspace(0, n - 1, self.cols), np.arange(n), f.bands).astype(np.float32)
        block = max(2, self.cols // 40)
        b = np.repeat(b[::block], block)[: self.cols]
        rowsv = np.arange(self.rows, dtype=np.float32)[:, None]
        stripe = 0.5 + 0.5 * np.sin((rowsv + self.scroll) * 0.55)
        base = np.clip(b[None, :] * stripe * 2.1, 0.0, 1.0)
        base = np.round(base * 4.0) / 4.0

        # Horizontal tearing: contiguous row bands shifted by different amounts.
        n_bands = max(2, int(3 + 22 * amount))
        edges = np.sort(rng.choice(self.rows, size=min(n_bands, self.rows), replace=False))
        shifts = rng.integers(-int(2 + self.cols * 0.35 * amount),
                              int(3 + self.cols * 0.35 * amount), size=len(edges))
        per_row = np.zeros(self.rows, np.int32)
        for i, start in enumerate(edges):
            end = edges[i + 1] if i + 1 < len(edges) else self.rows
            per_row[start:end] = shifts[i]
        idx = (self.cols_idx - per_row[:, None]) % self.cols
        out = np.take_along_axis(base, idx, axis=1)

        # Dropped rows: replaced by noise, as if the decoder lost them.
        if amount > 0.15:
            lost = rng.random(self.rows) < (0.05 + 0.30 * amount)
            if lost.any():
                out[lost] = (rng.random((int(lost.sum()), self.cols)) < 0.35).astype(np.float32) \
                    * (0.5 + 0.5 * amount)

        out = np.clip(out, 0.0, 1.0) * (0.72 + 0.28 * max(f.energy, 0.25))
        out = np.maximum(out, f.beat_pulse * 0.22)

        # Colour jumps per torn band, which is what sells the corruption.
        tone = np.clip(0.42 + 0.4 * out
                       + 0.35 * (per_row[:, None].astype(np.float32) / max(self.cols, 1)),
                       0.0, 1.0).astype(np.float32)
        canvas.draw_field(out, tone, blend="set")
