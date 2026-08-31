"""Conway's life, seeded by the drums.

Generations advance in step with the tempo and each onset injects a fresh
colony, so the pattern keeps regenerating instead of settling into still lifes
the way an unattended board does.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene


class Life(Scene):
    name = "life"
    blurb = "cellular automata driven by drums"

    def setup(self) -> None:
        rng = self.ctx.rng
        self.grid = rng.random((self.rows, self.cols)) < 0.16
        self.age = np.zeros((self.rows, self.cols), np.float32)
        self.acc = 0.0
        self._last_beat = -1

    def _step(self) -> None:
        g = self.grid
        n = np.zeros(g.shape, np.uint8)
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if dy or dx:
                    n += np.roll(np.roll(g, dy, 0), dx, 1)
        self.grid = (n == 3) | (g & (n == 2))

    def _inject(self, strength: float) -> None:
        rng = self.ctx.rng
        k = max(1, int(3 + 5 * strength))
        for _ in range(k):
            cy = int(rng.integers(0, self.rows))
            cx = int(rng.integers(0, self.cols))
            h = int(rng.integers(2, 5))
            w = int(rng.integers(2, 5))
            ys = np.clip(np.arange(cy - h, cy + h), 0, self.rows - 1)
            xs = np.clip(np.arange(cx - w, cx + w), 0, self.cols - 1)
            blob = rng.random((len(ys), len(xs))) < 0.55
            self.grid[np.ix_(ys, xs)] |= blob

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        # Generations per second: locked to the tempo when we have one.
        gps = (f.bpm / 60.0 * 4.0) if f.bpm > 0 else 8.0
        gps *= 0.5 + 1.0 * max(f.energy, 0.2)
        self.acc += dt * gps
        steps = 0
        while self.acc >= 1.0 and steps < 4:
            self.acc -= 1.0
            self._step()
            steps += 1

        if f.beat_count != self._last_beat and f.bpm > 0:
            self._last_beat = f.beat_count
            if f.beat_count % 2 == 0:
                self._inject(0.3 + 0.7 * f.bass)
        elif f.onset and f.onset_strength > 0.55:
            self._inject(f.onset_strength)
        if f.drop_event:
            self._inject(1.0)

        # A live cell brightens fast and fades slowly once it dies, which turns
        # the board from a binary rattle into something with motion trails.
        self.age = np.where(self.grid, np.minimum(self.age + 0.45, 1.0),
                            self.age * (0.80 - 0.15 * f.high))
        field = np.clip(self.age, 0.0, 1.0)
        field *= 0.45 + 0.55 * max(f.energy, 0.25)
        tone = np.clip(field * 0.6 + 0.35 * f.tension, 0.0, 1.0).astype(np.float32)
        canvas.draw_field(field, tone, blend="set")
