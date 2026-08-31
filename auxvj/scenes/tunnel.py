"""Infinite tunnel. Bass drives forward speed, mids drive the twist.

Reads as motion even from the back of a room, which is why it earns its place
as the default no-camera scene.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene, coords


class Tunnel(Scene):
    name = "tunnel"
    blurb = "forward tunnel, bass = speed"

    def setup(self) -> None:
        self.xx, self.yy = coords(self.rows, self.cols, self.ctx.cell_aspect)
        r = np.sqrt(self.xx ** 2 + self.yy ** 2)
        self.r = np.maximum(r, 0.04)
        self.depth = 1.0 / self.r
        self.ang = (np.arctan2(self.yy, self.xx) / (2 * np.pi)) + 0.5
        self.vignette = np.clip(self.r * 2.2, 0.0, 1.0)
        self.z = 0.0
        self.twist = 0.0

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        self.z += dt * (1.2 + 7.0 * f.bass + 3.0 * f.energy)
        self.twist += dt * (0.25 + 2.2 * f.mid) * (1.0 if (f.beat_count // 8) % 2 == 0 else -1.0)

        sides = 6 + 2 * int(6 * f.highmid)
        z = self.depth * 2.0 - self.z

        stripe = 0.5 + 0.5 * np.sin(self.ang * (2 * np.pi) * sides + self.twist)
        ring = 0.5 + 0.5 * np.sin(z * (3.0 * np.pi))

        inten = stripe * 0.45 + ring * 0.55
        inten *= self.vignette
        inten *= 0.3 + 0.7 * max(f.energy, 0.15)

        # A bright ring races outward on every beat.
        if f.beat_pulse > 0.01:
            band = np.clip(1.0 - np.abs(np.sin(z * np.pi)) * 3.0, 0.0, 1.0)
            inten += band * f.beat_pulse * 0.5

        tone = np.mod(z * 0.35, 1.0)
        canvas.draw_field(np.clip(inten, 0, 1), tone.astype(np.float32), blend="set")
