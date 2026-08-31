"""Concentric shockwaves fired by the beat.

Every kick launches a ring; drops launch a bright one. Because rings are
spawned by *events* rather than by a continuous field, this is the scene where
the audience most clearly sees the visuals hitting with the music.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene, coords

MAX_RINGS = 28


class Rings(Scene):
    name = "rings"
    blurb = "shockwaves on every kick"

    def setup(self) -> None:
        self.xx, self.yy = coords(self.rows, self.cols, self.ctx.cell_aspect)
        self.r = np.sqrt(self.xx ** 2 + self.yy ** 2)
        self.rad = np.zeros(MAX_RINGS, np.float32)
        self.amp = np.zeros(MAX_RINGS, np.float32)
        self.width = np.full(MAX_RINGS, 0.05, np.float32)
        self.alive = np.zeros(MAX_RINGS, bool)
        self._last_beat = -1

    def _spawn(self, amp: float, width: float) -> None:
        free = np.flatnonzero(~self.alive)
        i = int(free[0]) if free.size else int(np.argmax(self.rad))
        self.rad[i] = 0.0
        self.amp[i] = amp
        self.width[i] = width
        self.alive[i] = True

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        if f.beat_count != self._last_beat and f.bpm > 0:
            self._last_beat = f.beat_count
            downbeat = (f.beat_count % 4) == 0
            self._spawn(0.9 if downbeat else 0.55, 0.05 if downbeat else 0.035)
        elif f.onset and f.onset_strength > 0.6 and f.bpm <= 0:
            self._spawn(0.7 * f.onset_strength, 0.04)
        if f.drop_event:
            self._spawn(1.0, 0.12)

        speed = 0.55 + 0.9 * f.energy + 0.5 * f.tension
        self.rad += speed * dt
        self.amp *= np.exp(-dt * 0.85)
        self.alive &= (self.rad < 2.6) & (self.amp > 0.03)

        field = np.zeros((self.rows, self.cols), np.float32)
        idx = np.flatnonzero(self.alive)
        if idx.size:
            d = self.r[None, :, :] - self.rad[idx][:, None, None]
            w = self.width[idx][:, None, None]
            contrib = np.exp(-(d * d) / (2.0 * w * w)) * self.amp[idx][:, None, None]
            field = contrib.max(axis=0).astype(np.float32)

        # A dim radar sweep keeps the screen alive between hits.
        ang = np.arctan2(self.yy, self.xx)
        sweep = np.cos(ang - self.t * (0.6 + 1.5 * f.mid))
        field = np.maximum(field, np.clip(sweep, 0, 1) ** 14 * 0.35 * (0.3 + 0.7 * f.energy))
        field *= 0.65 + 0.35 * max(f.energy, 0.25)

        tone = np.clip(0.35 + field * 0.45 + 0.25 * f.tension, 0.0, 1.0).astype(np.float32)
        canvas.draw_field(np.clip(field, 0, 1), tone, blend="set")
