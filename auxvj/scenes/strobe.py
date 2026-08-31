"""Hard geometric flashes locked to the beat.

Deliberately brutal and near-monochrome: full-field on the downbeat, partial
geometry on the other beats, near-black in between.

Flashes fire **only on beats, never on subdivisions**. At club tempos that caps
the flash rate at roughly 2 to 3 Hz, which stays under the ~3 Hz threshold
usually cited for photosensitive epilepsy. Do not "improve" this by strobing on
eighths or sixteenths: at 140 BPM that is 9.3 Hz, squarely in the risky band.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene

PATTERNS = ("full", "hbands", "vbands", "checker", "quads")


class Strobe(Scene):
    name = "strobe"
    blurb = "beat-locked geometric flashes"

    def setup(self) -> None:
        self.rowsv = np.arange(self.rows, dtype=np.float32)[:, None]
        self.colsv = np.arange(self.cols, dtype=np.float32)[None, :]
        self.flash = 0.0
        self.mask = np.zeros((self.rows, self.cols), np.float32)
        self._last_beat = -1
        self.scan = 0.0

    def _pattern(self, kind: str, scale: int) -> np.ndarray:
        if kind == "full":
            return np.ones((self.rows, self.cols), np.float32)
        if kind == "hbands":
            return ((self.rowsv // max(1, self.rows // (scale * 2))) % 2
                    ).astype(np.float32) * np.ones((1, self.cols), np.float32)
        if kind == "vbands":
            return ((self.colsv // max(1, self.cols // (scale * 3))) % 2
                    ).astype(np.float32) * np.ones((self.rows, 1), np.float32)
        if kind == "checker":
            rb = self.rowsv // max(1, self.rows // (scale * 2))
            cb = self.colsv // max(1, self.cols // (scale * 3))
            return ((rb + cb) % 2).astype(np.float32)
        half_r = self.rowsv > self.rows / 2
        half_c = self.colsv > self.cols / 2
        return (half_r ^ half_c).astype(np.float32)

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        self.scan += dt * (6.0 + 30.0 * f.energy)

        if f.bpm > 0 and f.beat_count != self._last_beat:
            self._last_beat = f.beat_count
            downbeat = (f.beat_count % 4) == 0
            rng = self.ctx.rng
            if downbeat or f.drop_event:
                kind = "full"
            else:
                kind = PATTERNS[1 + int(rng.integers(0, len(PATTERNS) - 1))]
            scale = 1 + int(rng.integers(0, 3)) + int(2 * f.tension)
            self.mask = self._pattern(kind, scale)
            self.flash = 1.0 if downbeat else 0.75
        elif f.bpm <= 0 and f.onset and f.onset_strength > 0.6:
            self.mask = self._pattern("full", 1)
            self.flash = f.onset_strength

        # Fast decay: the gap between flashes is what makes them hit.
        self.flash *= float(np.exp(-dt * (4.2 - 1.2 * f.tension)))

        field = self.mask * self.flash

        # A thin sweeping line so the screen is never completely dead.
        pos = (self.scan % (self.rows + 8)) - 4
        sweep = np.clip(1.0 - np.abs(self.rowsv - pos) * 0.9, 0.0, 1.0)
        field = np.maximum(field, sweep * (0.35 + 0.45 * f.energy))

        # Bass adds a low floor so the room still sees something between hits.
        field = np.maximum(field, f.bass * 0.30)

        tone = np.clip(0.62 + 0.38 * field, 0.0, 1.0).astype(np.float32)
        canvas.draw_field(np.clip(field, 0, 1), tone, blend="set")
