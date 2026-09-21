"""Post-processing on the composited pixel buffer.

Raw ASCII on a large TV can look flat and thin. These effects are what make it
read as a *screen* from across a room -- and they are all cheap numpy, applied
after the glyph grid so they never disturb legibility of the characters
themselves.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from . import fastops


@dataclass
class FXConfig:
    enabled: bool = True
    trails: float = 0.60      # 0 disables; higher = longer phosphor decay
    bloom: float = 0.55       # glow strength
    scanlines: float = 0.14   # darkening of alternate rows
    chroma: float = 0.6       # max RGB split in pixels, scaled by the beat
    vignette: float = 0.35
    zoom: float = 0.01        # trails zoom outward by this much per frame
    spin: float = 0.0         # ...and turn by this many degrees per frame
    punch: float = 0.03       # zoom-in on each kick, as a fraction of the frame


class PostFX:
    def __init__(self, cfg: FXConfig | None = None):
        self.cfg = cfg or FXConfig()
        self._prev: np.ndarray | None = None
        self._vig: np.ndarray | None = None
        self._shape: tuple[int, int] | None = None

    def reset(self) -> None:
        self._prev = None
        self._vig = None
        self._shape = None

    def _vignette_mask(self, h: int, w: int) -> np.ndarray:
        if self._vig is None or self._shape != (h, w):
            y = np.linspace(-1.0, 1.0, h, dtype=np.float32)[:, None]
            x = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
            r = np.sqrt(x * x + y * y) / np.sqrt(2.0)
            m = np.clip(1.0 - r ** 2.2, 0.0, 1.0)
            m = 1.0 - self.cfg.vignette + self.cfg.vignette * m
            self._vig = np.repeat(
                (m * 255.0).astype(np.uint8)[:, :, None], 3, axis=2
            )
            self._shape = (h, w)
        return self._vig

    def apply(self, frame: np.ndarray, beat_pulse: float = 0.0, energy: float = 0.0) -> np.ndarray:
        cfg = self.cfg
        if not cfg.enabled:
            self._prev = None
            return frame

        h, w, _ = frame.shape
        out = frame

        # Kick punch: the whole picture jumps toward the viewer on the beat.
        if cfg.punch > 0.0 and beat_pulse > 0.01:
            out = fastops.zoom(out, 1.0 + cfg.punch * beat_pulse * beat_pulse)

        # Phosphor trails: the previous *processed* frame, dimmed. Zooming it a
        # little each frame turns the trails into video feedback, the classic
        # tunnel that streams out of the middle; it surges on the kick.
        if cfg.trails > 0.0 and self._prev is not None and self._prev.shape == out.shape:
            prev = self._prev
            if cfg.zoom > 0.0 or cfg.spin != 0.0:
                surge = 0.5 + beat_pulse
                prev = fastops.zoom(prev, 1.0 + cfg.zoom * surge, cfg.spin * surge)
            out = fastops.maximum(out, fastops.scale_u8(prev, cfg.trails))

        # Tap the feedback here, *before* bloom. Feeding a bloomed frame back
        # into the trails makes the loop gain exceed 1 and the screen saturates
        # to white within a second.
        if cfg.trails > 0.0:
            self._prev = out.copy()

        # Bloom: wide, cheap glow from a blurred quarter-res copy.
        if cfg.bloom > 0.0:
            glow = fastops.blur_down_up(out, 4, 2.0)
            out = fastops.add_weighted(out, glow, cfg.bloom * (0.6 + 0.8 * energy))

        # Chromatic aberration, kicked by the beat.
        if cfg.chroma > 0.0:
            shift = int(round(cfg.chroma * (1.0 + 5.0 * beat_pulse)))
            if shift > 0:
                out = out.copy() if out is frame else out
                out[:, :, 0] = np.roll(out[:, :, 0], shift, axis=1)
                out[:, :, 2] = np.roll(out[:, :, 2], -shift, axis=1)

        if cfg.scanlines > 0.0:
            out = out.copy() if out is frame else out
            out[1::2] = fastops.scale_u8(out[1::2], 1.0 - cfg.scanlines)

        if cfg.vignette > 0.0:
            out = fastops.mul_255(out, self._vignette_mask(h, w))

        return out
