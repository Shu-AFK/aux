"""Infinite perspective grid, the warehouse-stage backdrop.

A ground plane (and optionally a ceiling) receding to a horizon, rushing toward
the viewer at a speed the kick sets. Purely geometric and relentlessly
repetitive, which is exactly the register techno wants.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene


class GridFloor(Scene):
    name = "grid"
    blurb = "perspective floor grid, bass drives speed"

    def setup(self) -> None:
        self.z = 0.0
        self.drift = 0.0
        self.cols_ax = np.arange(self.cols, dtype=np.float32)
        self.rows_ax = np.arange(self.rows, dtype=np.float32)

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        self.z += dt * (1.6 + 9.0 * f.bass + 4.0 * f.tension)
        self.drift += dt * (0.25 + 1.2 * f.mid) * (1 if (f.beat_count // 8) % 2 == 0 else -1)

        horizon = self.rows * 0.5
        cx = (self.cols - 1) * 0.5

        # Distance from the horizon, as a depth. Rows at the horizon are
        # infinitely far away, so guard the divide.
        dy = np.abs(self.rows_ax - horizon)[:, None]
        depth = 1.0 / np.maximum(dy, 0.8)

        # Horizontal lines: evenly spaced in world depth, so they bunch up
        # toward the horizon exactly as perspective demands.
        world_z = depth * 12.0 - self.z
        hline = np.abs(np.sin(world_z * np.pi))
        hline = np.clip(1.0 - hline * 1.8, 0.0, 1.0) ** 0.7

        # Vertical lines: world x is screen x scaled by depth.
        world_x = (self.cols_ax[None, :] - cx) * depth * 0.55 + self.drift
        vline = np.abs(np.sin(world_x * np.pi))
        vline = np.clip(1.0 - vline * 1.6, 0.0, 1.0) ** 0.7

        field = np.maximum(hline, vline * 0.85)
        # Fade toward the horizon and hide the singularity itself.
        fade = np.clip(dy / (self.rows * 0.32), 0.0, 1.0) ** 0.7
        field = field * fade
        field *= 0.70 + 0.30 * max(f.energy, 0.2)

        # A bright band races out from the horizon on each beat.
        if f.beat_pulse > 0.01:
            band = np.clip(1.0 - np.abs(np.sin(world_z * np.pi * 0.5)) * 6.0, 0.0, 1.0)
            field = np.maximum(field, band * f.beat_pulse * 0.85 * fade)

        tone = np.clip(0.45 + 0.4 * np.broadcast_to(fade, field.shape)
                       + 0.3 * f.tension, 0.0, 1.0).astype(np.float32)
        canvas.draw_field(np.clip(field, 0, 1), tone, blend="set")
