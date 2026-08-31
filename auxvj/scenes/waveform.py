"""Oscilloscope and stereo vectorscope.

The lissajous mode is genuinely useful behind the decks as well as pretty: a
vertical line means mono, a wide blob means a wide stereo image, and a hard
diagonal warns of a phase-inverted channel.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene, scatter

MODES = ("scope", "lissajous", "both")


class Waveform(Scene):
    name = "waveform"
    blurb = "scope / stereo vectorscope"

    def setup(self) -> None:
        self.persist = np.zeros((self.rows, self.cols), np.float32)
        self.mode_i = 0
        self.yv = np.arange(self.rows, dtype=np.float32)[:, None]

    def cycle_mode(self, delta: int = 1) -> None:
        self.mode_i = (self.mode_i + delta) % len(MODES)

    @property
    def mode(self) -> str:
        return MODES[self.mode_i]

    def _scope(self, f: Features) -> np.ndarray:
        w = f.waveform
        if w.size < 2:
            return np.zeros((self.rows, self.cols), np.float32)
        y = np.interp(
            np.linspace(0, w.size - 1, self.cols), np.arange(w.size), w
        ).astype(np.float32)
        gain = 0.45 * (1.0 + 1.6 * f.beat_pulse)
        centre = (self.rows - 1) / 2.0
        py = np.clip(centre - y * self.rows * gain, 0, self.rows - 1)

        lo = np.minimum(py[:-1], py[1:])[None, :]
        hi = np.maximum(py[:-1], py[1:])[None, :]
        seg = ((self.yv >= lo - 0.5) & (self.yv <= hi + 0.5)).astype(np.float32)
        out = np.zeros((self.rows, self.cols), np.float32)
        out[:, :-1] = seg
        out[:, -1] = out[:, -2]
        return out

    def _lissajous(self, f: Features) -> np.ndarray:
        st = f.stereo
        if st.ndim != 2 or st.shape[0] < 2:
            return np.zeros((self.rows, self.cols), np.float32)
        l, r = st[:, 0], st[:, 1]
        # Rotate 45 deg: mid on the vertical axis, side on the horizontal.
        mid = (l + r) * 0.7071
        side = (l - r) * 0.7071
        gain = 0.9 * (1.0 + 0.8 * f.beat_pulse)
        cx, cy = self.cols / 2.0, self.rows / 2.0
        xs = cx + side * cx * gain
        ys = cy - mid * cy * gain
        return np.clip(scatter(self.rows, self.cols, ys, xs, np.full(len(l), 0.7, np.float32)), 0, 1)

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        mode = self.mode
        field = np.zeros((self.rows, self.cols), np.float32)
        if mode in ("scope", "both"):
            field = np.maximum(field, self._scope(f))
        if mode in ("lissajous", "both"):
            field = np.maximum(field, self._lissajous(f))

        # Phosphor persistence -- the trail is what makes a scope readable.
        decay = 0.72 - 0.22 * f.high
        self.persist = np.maximum(self.persist * decay, field)
        out = np.clip(self.persist, 0.0, 1.0) * (0.5 + 0.5 * max(f.energy, 0.3))

        tone = np.clip(out * 0.7 + 0.3 * f.mid, 0.0, 1.0).astype(np.float32)
        canvas.draw_field(out, tone, blend="set")
