"""Scene transitions that work on the character grid.

A plain pixel crossfade is the least ASCII-looking thing the app can do, so
most of these work per *cell* instead. Both scenes are resolved to
(glyph index, colour) grids, and a mask picks which one each cell shows. The
cells on the moving front "decode": they show random bright glyphs before
settling, like text being decrypted. Only one grid gets composed to pixels, so
this is cheaper than compositing twice and blending.

Timing comes from `Progress`. It runs off the beat clock when the tempo is
locked, so a one-bar wipe moves in four steps that land on the kicks.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from . import fastops
from .analysis import Features
from .glyphs import GlyphAtlas


@dataclass(frozen=True)
class Style:
    beats: float        # length when the tempo is locked; 0 = always use `seconds`
    seconds: float      # length otherwise
    stepped: bool       # advance in jumps on each beat instead of smoothly


STYLES: dict[str, Style] = {
    "dissolve": Style(4, 1.4, True),
    "wipe": Style(4, 1.2, True),
    "iris": Style(4, 1.2, False),
    "glitch": Style(2, 0.7, False),
    "flash": Style(0, 0.45, False),
    "fade": Style(0, 0.55, False),
    "cut": Style(0, 0.0, False),
}
STYLE_NAMES = list(STYLES.keys())

#: What each part of the track uses unless the preset says otherwise.
SECTION_DEFAULTS = {
    "intro": "dissolve",
    "break": "dissolve",
    "build": "glitch",
    "drop": "iris",
    "groove": "wipe",
}

# Glyphs shown on the decoding front. Filtered against the font at startup.
SCRAMBLE = "!#$%&*+/<=>?@[]{}|~0123456789ABCDEFHKMNXZ"

# Share of a beat spent moving on a stepped transition; it holds for the rest.
STEP_MOVE = 0.3


def _ease(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return x * x * (3.0 - 2.0 * x)


class Progress:
    """How far through a transition we are, 0..1.

    With a locked tempo it counts beats, and a stepped style jumps forward at
    the start of each beat and holds. Without one it runs on wall time. Either
    way it finishes by twice its expected length, so a stalled beat clock can
    never leave two scenes stuck on screen.
    """

    def __init__(self, style: str, f: Features):
        st = STYLES.get(style, STYLES["fade"])
        self.locked = st.beats > 0 and f.bpm_confidence > 0.25 and f.bpm > 0
        self.beats = st.beats
        self.stepped = st.stepped
        self.seconds = st.beats * 60.0 / f.bpm if self.locked else st.seconds
        # Start on the beat just gone, so the steps land on beats.
        self.start = float(f.beat_count)
        self.elapsed = 0.0
        self.value = 0.0 if self.seconds > 0 else 1.0

    @property
    def done(self) -> bool:
        return self.value >= 1.0

    def advance(self, dt: float, f: Features) -> float:
        if self.done:
            return 1.0
        self.elapsed += dt
        if self.elapsed >= 2.0 * self.seconds:
            v = 1.0
        elif not self.locked:
            v = _ease(self.elapsed / self.seconds)
        else:
            p = min(self.beats, max(0.0, f.beat_count + f.beat_phase - self.start))
            if self.stepped:
                step = math.floor(p)
                v = (step + _ease((p - step) / STEP_MOVE)) / self.beats
            else:
                v = _ease(p / self.beats)
        # The beat clock can nudge backwards when it re-syncs; never follow it.
        self.value = max(self.value, min(1.0, v))
        return self.value


class Transitioner:
    """Renders one frame of a transition between two resolved grids."""

    def __init__(self, atlas: GlyphAtlas, rows: int, cols: int, rng: np.random.Generator):
        self.atlas = atlas
        self.rng = rng
        self.style = "fade"
        self.scramble = np.array(atlas.supported(SCRAMBLE) or [atlas.space], np.int32)
        self.resize(rows, cols)

    def resize(self, rows: int, cols: int) -> None:
        self.rows, self.cols = rows, cols
        y = np.linspace(0.0, 1.0, rows, dtype=np.float32)[:, None]
        x = np.linspace(0.0, 1.0, cols, dtype=np.float32)[None, :]
        self._x = np.broadcast_to(x, (rows, cols))
        self._y = np.broadcast_to(y, (rows, cols))
        aspect = cols * self.atlas.cell_w / max(rows * self.atlas.cell_h, 1)
        r = np.sqrt(((x - 0.5) * aspect) ** 2 + (y - 0.5) ** 2)
        self._radius = (r / r.max()).astype(np.float32)
        self.begin(self.style)

    def begin(self, style: str) -> None:
        """Start a new transition, re-rolling its random layout."""
        self.style = style if style in STYLES else "fade"
        rows, cols, rng = self.rows, self.cols, self.rng
        jag = rng.random((rows, cols), dtype=np.float32) * 0.05
        if self.style == "dissolve":
            self._u, self._band = rng.random((rows, cols), dtype=np.float32), 0.06
        elif self.style == "wipe":
            d = rng.integers(4)
            u = (self._x, 1.0 - self._x, self._y, 0.5 * (self._x + self._y))[d]
            self._u, self._band = (u * 0.95 + jag).astype(np.float32), 0.12
        elif self.style == "iris":
            self._u, self._band = (self._radius * 0.95 + jag).astype(np.float32), 0.10
        elif self.style == "glitch":
            # Rows in bands of 1-4 that switch over at their own moment.
            heights = rng.integers(1, 5, rows)
            self._row_band = np.repeat(np.arange(rows), heights)[:rows]
            self._band_at = rng.uniform(0.1, 0.9, rows).astype(np.float32)

    # -- rendering --------------------------------------------------------
    def render(self, t: float, old, new, lut: np.ndarray, f: Features) -> np.ndarray:
        """`old` and `new` are (glyph idx, fg) grids. Returns composed pixels."""
        compose = self.atlas.compose
        s = self.style
        if t <= 0.0:
            return compose(*old)
        if t >= 1.0 or s == "cut":
            return compose(*new)
        if s == "fade":
            return fastops.blend(compose(*old), compose(*new), t)
        if s == "flash":
            return self._flash(t, old, new)
        if s == "glitch":
            return compose(*self._glitch(t, old, new))
        if s == "iris":
            # Breathe the radius outward on each kick; zero at both ends.
            t = t + 0.15 * f.beat_pulse * math.sin(math.pi * t)
        return compose(*self._front(t, old, new, lut))

    def _front(self, t: float, old, new, lut: np.ndarray):
        """New where u is behind the front, scrambled glyphs on it, old ahead."""
        band = self._band
        edge = t * (1.0 + band)
        take_new = self._u < edge - band
        on_front = (~take_new) & (self._u < edge)
        idx = np.where(take_new, new[0], old[0])
        fg = np.where(take_new[:, :, None], new[1], old[1])
        n = int(on_front.sum())
        if n:
            # Brightest at the leading edge, some cells blank for texture.
            k = (self._u[on_front] - (edge - band)) / band
            glyph = self.rng.choice(self.scramble, n)
            glyph[self.rng.random(n) < 0.25] = self.atlas.space
            idx[on_front] = glyph
            fg[on_front] = lut[(140 + 115 * k).astype(np.uint8)]
        return idx, fg

    def _glitch(self, t: float, old, new):
        """Bands of rows flip over one by one, jittering sideways as they go."""
        at = self._band_at[self._row_band]
        take_new = t > at
        live = np.abs(t - at) < 0.12
        # Rows mid-flip show a random scene each frame and slide sideways.
        flicker = live & (self.rng.random(self.rows) < 0.5)
        take_new = take_new ^ flicker
        idx = np.where(take_new[:, None], new[0], old[0])
        fg = np.where(take_new[:, None, None], new[1], old[1])
        if live.any():
            reach = max(2, self.cols // 6)
            shift = np.where(live, self.rng.integers(-reach, reach + 1, self.rows), 0)
            src = (np.arange(self.cols)[None, :] - shift[:, None]) % self.cols
            idx = np.take_along_axis(idx, src, axis=1)
            fg = np.take_along_axis(fg, src[:, :, None], axis=1)
            # Swap colour channels on some of the moving rows.
            swap = live & (self.rng.random(self.rows) < 0.4)
            fg[swap] = fg[swap][:, :, ::-1]
        return idx, fg

    def _flash(self, t: float, old, new) -> np.ndarray:
        """Cut to the new scene under a white flash that decays."""
        if t < 0.08:
            return self.atlas.compose(*old)
        k = 0.85 * ((1.0 - t) / 0.92) ** 3
        return fastops.lift(self.atlas.compose(*new), k)
