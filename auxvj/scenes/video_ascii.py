"""Your own video clips, rendered as ASCII and driven by the music.

Playback speed follows the energy, clips advance on phrase boundaries, and a
drop cuts straight to the next clip.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from ..video import VideoPlayer, expand_paths
from .base import Scene

MODES = ("luma", "edges", "thresh")


class VideoAscii(Scene):
    name = "video"
    blurb = "your clips as ascii"

    @classmethod
    def available(cls, ctx) -> bool:
        """Only offered when clips are actually configured and present."""
        return bool(expand_paths(ctx.videos))

    def setup(self) -> None:
        self.player: VideoPlayer | None = None
        self.mode_i = 0
        self._last_phrase = -1
        self._started = False

    def cycle_mode(self, delta: int = 1) -> None:
        self.mode_i = (self.mode_i + delta) % len(MODES)

    @property
    def mode(self) -> str:
        return MODES[self.mode_i]

    def _ensure(self) -> None:
        if self._started:
            return
        self._started = True
        paths = expand_paths(self.ctx.videos)
        if paths:
            p = VideoPlayer(paths)
            if p.start():
                self.player = p

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        self._ensure()
        p = self.player
        if p is None or not p.available:
            self._placeholder(f, canvas)
            return

        p.speed = 0.55 + 1.1 * max(f.energy, 0.2) + 0.6 * f.tension

        phrase = f.beat_count // 16
        if phrase != self._last_phrase and f.bpm > 0:
            if self._last_phrase >= 0 and phrase % 2 == 0:
                p.next_clip()
            self._last_phrase = phrase
        if f.drop_event:
            p.next_clip()

        aspect = self.ctx.cell_aspect
        g = (p.edges_grid(self.rows, self.cols, aspect) if self.mode == "edges"
             else p.grid(self.rows, self.cols, aspect))
        if g is None:
            self._placeholder(f, canvas)
            return

        lo, hi = np.percentile(g, 2.0), np.percentile(g, 98.0)
        if hi - lo > 0.03:
            g = np.clip((g - lo) / (hi - lo), 0.0, 1.0)

        if self.mode == "thresh":
            cut = 0.5 - 0.2 * f.bass
            g = np.round(np.clip((g - cut) * (3.0 + 5.0 * f.energy) + 0.5, 0, 1) * 3.0) / 3.0

        g = np.power(np.clip(g, 0, 1), max(0.25, 1.0 - 0.45 * f.beat_pulse - 0.15 * f.bass))

        amp = f.bass * (1.5 + 9.0 * f.tension)
        if amp > 0.4:
            rowsv = np.arange(self.rows, dtype=np.float32)
            shift = (np.sin(rowsv * 0.25 + self.t * 3.0) * amp).astype(np.int32)
            cidx = (np.arange(self.cols, dtype=np.int32)[None, :] - shift[:, None]) % self.cols
            g = np.take_along_axis(g, cidx, axis=1)

        tone = np.clip(g * 0.7 + 0.3 * f.tension, 0, 1).astype(np.float32)
        canvas.draw_field(g, tone, blend="set")

    def _placeholder(self, f: Features, canvas: Canvas) -> None:
        rng = self.ctx.rng
        noise = rng.random((self.rows, self.cols)).astype(np.float32)
        canvas.draw_field(np.clip(noise * (0.15 + 0.5 * f.energy), 0, 1), blend="set")
        canvas.text(self.rows // 2, 0, "NO VIDEO CLIPS CONFIGURED", (200, 140, 60), center=True)
        canvas.text(self.rows // 2 + 2, 0, "set videos = [...] in your config",
                    (140, 140, 140), center=True)
