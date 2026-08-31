"""A live hex dump of the audio itself.

The bytes are not decoration: they are the actual waveform quantised to 0-255,
scrolling a row at a time in step with the tempo. Bright bytes are loud ones.
Cold, machine-readout aesthetic, and it genuinely shows you the signal.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from ..palette import LUTS
from .base import Scene

HEX = "0123456789ABCDEF"
ADDR_W = 7          # "0000:  "


class HexDump(Scene):
    name = "hexdump"
    blurb = "live hex dump of the waveform"

    def setup(self) -> None:
        atlas = self.ctx.atlas
        self.hex_glyphs = np.array([atlas.index_of(c) for c in HEX], np.int32)
        self.bpr = max(1, (self.cols - ADDR_W) // 3)      # bytes per row
        # Seed with plausible data. Starting from zeros leaves the pane blank
        # for the ~10 s it takes to scroll a full screen of rows into view.
        rng = self.ctx.rng
        self.data = rng.integers(0, 256, (self.rows, self.bpr), dtype=np.uint8)
        self.level = rng.uniform(0.35, 0.6, (self.rows, self.bpr)).astype(np.float32)
        self.addr = 0
        self.acc = 0.0
        # Column positions for the two nibbles of each byte.
        base = ADDR_W + np.arange(self.bpr, dtype=np.int32) * 3
        self.col_hi = base
        self.col_lo = base + 1
        self.ok = (self.col_lo < self.cols)
        self.col_hi = self.col_hi[self.ok]
        self.col_lo = self.col_lo[self.ok]

    def _push(self, f: Features) -> None:
        w = f.waveform
        if w.size < self.bpr:
            w = np.zeros(self.bpr, np.float32)
        # Decimate the window down to one byte per column.
        idx = np.linspace(0, w.size - 1, self.bpr).astype(np.int32)
        samp = w[idx]
        row = np.clip((samp * 0.5 + 0.5) * 255.0, 0, 255).astype(np.uint8)
        # A floor so every byte stays readable. Taking brightness straight from
        # |sample| leaves half of them at zero crossings and the dump looks empty.
        lvl = np.clip(0.42 + np.abs(samp) * 2.6, 0.0, 1.0).astype(np.float32)

        self.data = np.roll(self.data, -1, axis=0)
        self.level = np.roll(self.level, -1, axis=0)
        self.data[-1] = row
        self.level[-1] = lvl
        self.addr = (self.addr + self.bpr) & 0xFFFF

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        # Rows scroll fast: a screen holds ~50 of them, so a slow feed just
        # looks static. This is roughly a row per 32nd note.
        rate = (f.bpm / 60.0 * 8.0) if f.bpm > 0 else 20.0
        rate *= 0.6 + 0.8 * max(f.energy, 0.2)
        self.acc += dt * rate
        pushed = 0
        while self.acc >= 1.0 and pushed < 12:
            self.acc -= 1.0
            self._push(f)
            pushed += 1

        # Older rows dim toward the top, so the newest data leads the eye.
        age = np.linspace(0.55, 1.0, self.rows, dtype=np.float32)[:, None]
        bright = np.clip(self.level * age, 0.0, 1.0)
        bright = np.clip(bright * (0.7 + 0.5 * f.beat_pulse), 0.0, 1.0)

        field = np.zeros((self.rows, self.cols), np.float32)
        field[:, self.col_hi] = bright[:, self.ok]
        field[:, self.col_lo] = bright[:, self.ok]
        canvas.draw_field(field, blend="set")

        # Literal hex glyphs go through the overlay, coloured by the palette.
        lut = canvas.active_lut if canvas.active_lut is not None else LUTS["acid"]
        col = lut[np.clip(bright * 255.0, 0, 255).astype(np.uint8)]
        hi = self.hex_glyphs[(self.data >> 4)[:, self.ok]]
        lo = self.hex_glyphs[(self.data & 0x0F)[:, self.ok]]
        canvas.ov_idx[:, self.col_hi] = hi
        canvas.ov_idx[:, self.col_lo] = lo
        canvas.ov_fg[:, self.col_hi] = col[:, self.ok]
        canvas.ov_fg[:, self.col_lo] = col[:, self.ok]

        # Address gutter.
        dim = (110, 120, 130)
        start = (self.addr - self.rows * self.bpr) & 0xFFFF
        for r in range(self.rows):
            a = (start + r * self.bpr) & 0xFFFF
            canvas.text(r, 0, f"{a:04X}:", dim)
