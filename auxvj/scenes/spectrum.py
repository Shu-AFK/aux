"""Symmetric spectrum analyser with peak-hold caps.

The most literal scene in the set, and the one that best sells to a room that
the visuals really are following the music.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene


class Spectrum(Scene):
    name = "spectrum"
    blurb = "mirrored spectrum + peak hold"

    def setup(self) -> None:
        self.level = np.zeros(self.cols, np.float32)
        self.peak = np.zeros(self.cols, np.float32)
        self.rowsv = np.arange(self.rows, dtype=np.float32)[:, None]
        self.colpos = (np.arange(self.cols, dtype=np.float32) / max(self.cols - 1, 1))

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        n = len(f.bands)
        b = np.interp(
            np.linspace(0, n - 1, self.cols), np.arange(n), f.bands
        ).astype(np.float32)
        # Slight tilt so highs aren't perpetually dwarfed by the kick.
        b = np.clip(b * (0.75 + 0.55 * self.colpos), 0.0, 1.0)

        rising = b > self.level
        self.level += (b - self.level) * np.where(rising, 0.55, min(1.0, 5.0 * dt))
        self.peak = np.maximum(self.peak - (0.55 + 1.2 * dt) * dt, self.level)

        centre = (self.rows - 1) / 2.0
        dy = np.abs(self.rowsv - centre)
        half = self.level[None, :] * (self.rows / 2.0)

        inside = np.clip(half - dy, 0.0, 1.0)
        grad = np.clip(dy / np.maximum(half, 1e-3), 0.0, 1.0)
        inten = inside * (0.4 + 0.6 * grad)

        # Peak caps.
        cap = self.peak[None, :] * (self.rows / 2.0)
        capmask = np.clip(1.0 - np.abs(dy - cap), 0.0, 1.0)
        inten = np.maximum(inten, capmask * 0.95)

        # Centre line glows with the kick; the whole field lifts on a beat.
        inten = np.maximum(inten, np.clip(1.0 - dy, 0.0, 1.0) * (0.25 + 0.75 * f.bass))
        inten *= 0.75 + 0.25 * f.beat_pulse

        # Colour by frequency: bass and air read as different colours.
        tone = np.broadcast_to(self.colpos[None, :] * 0.8 + 0.2, inten.shape)
        canvas.draw_field(np.clip(inten, 0, 1), tone.copy(), blend="set")
