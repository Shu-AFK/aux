"""Big text. Shout-outs, the track's tempo, or whatever the config says.

Messages support {bpm} and {section} placeholders, so it can label what the
music is doing as well as carry a message.
"""

from __future__ import annotations

import numpy as np

from ..analysis import Features
from ..canvas import Canvas
from .base import Scene

DEFAULT_MESSAGES = ("AUX", "{bpm} BPM", "{section}")

#: Rasterise at this point size, then scale. Large sizes fail in freetype.
BASE_SIZE = 96


class Banner(Scene):
    name = "banner"
    blurb = "big text / bpm / section"

    def setup(self) -> None:
        self._cache: dict[str, np.ndarray] = {}
        self._font = None
        self._error = ""
        self.msg_i = 0
        self._last_phrase = -1

    @property
    def messages(self) -> list[str]:
        return list(self.ctx.messages) or list(DEFAULT_MESSAGES)

    def cycle_mode(self, delta: int = 1) -> None:
        self.msg_i = (self.msg_i + delta) % max(1, len(self.messages))

    @property
    def mode(self) -> str:
        return self.messages[self.msg_i % len(self.messages)][:14]

    def _bitmap(self, text: str) -> np.ndarray:
        """Render text to a (rows, cols) coverage field.

        The glyphs are rasterised once at a safe fixed size and then scaled to
        fit, rather than asking freetype for whatever point size happens to fill
        the screen -- fitting by point size reaches ~280px on a wide grid, which
        fails outright ("Unable to load glyph") once fake-bold is on.

        Scaling in *pixel* space and only then reducing to cells is what keeps
        the letters correctly proportioned on the 9x16 cell grid.
        """
        key = f"{text}|{self.rows}x{self.cols}"
        hit = self._cache.get(key)
        if hit is not None:
            return hit

        field = np.zeros((self.rows, self.cols), np.float32)
        try:
            import cv2
            import pygame
            import pygame.freetype

            atlas = self.ctx.atlas
            if self._font is None:
                self._font = (pygame.freetype.Font(atlas.font_path, BASE_SIZE)
                              if atlas.font_path
                              else pygame.freetype.SysFont("monospace", BASE_SIZE))
                self._font.origin = False
                # Fake-bold looks better on a TV, but some fonts (CaskaydiaMono
                # Nerd Font among them) cannot embolden the space glyph and
                # raise "Unable to load glyph for id 4" for any text containing
                # one. Probe once and fall back to regular weight if so.
                self._font.strong = True
                try:
                    self._font.get_rect("A B", size=BASE_SIZE)
                except Exception:
                    self._font.strong = False

            rect = self._font.get_rect(text, size=BASE_SIZE)
            if rect.width > 0 and rect.height > 0:
                pad = 6
                surf = pygame.Surface((rect.width + pad * 2, rect.height + pad * 2), 0, 24)
                surf.fill((0, 0, 0))
                self._font.render_to(surf, (pad, pad), text,
                                     fgcolor=(255, 255, 255), size=BASE_SIZE)
                glyphs = pygame.surfarray.array3d(surf)[:, :, 0].T.astype(np.float32) / 255.0

                # Target size in pixels, then converted to cells.
                pw, ph = self.cols * atlas.cell_w, self.rows * atlas.cell_h
                aspect = glyphs.shape[1] / glyphs.shape[0]
                w_px = pw * 0.88
                h_px = w_px / aspect
                if h_px > ph * 0.6:
                    h_px = ph * 0.6
                    w_px = h_px * aspect
                w_cells = max(1, min(self.cols, int(round(w_px / atlas.cell_w))))
                h_cells = max(1, min(self.rows, int(round(h_px / atlas.cell_h))))

                small = cv2.resize(glyphs, (w_cells, h_cells), interpolation=cv2.INTER_AREA)
                y0 = (self.rows - h_cells) // 2
                x0 = (self.cols - w_cells) // 2
                field[y0:y0 + h_cells, x0:x0 + w_cells] = small
        except Exception as exc:
            # A font problem must never take the visuals down mid-set, but it
            # must not vanish silently either -- report it once.
            if not self._error:
                self._error = f"{type(exc).__name__}: {exc}"
                print(f"[banner] {self._error}", file=__import__("sys").stderr)

        if len(self._cache) > 24:
            self._cache.clear()
        self._cache[key] = field
        return field

    def update(self, dt: float, f: Features, canvas: Canvas) -> None:
        self.t += dt
        msgs = self.messages
        phrase = f.beat_count // 16
        if phrase != self._last_phrase and f.bpm > 0:
            self._last_phrase = phrase
            self.msg_i = (self.msg_i + 1) % len(msgs)

        text = msgs[self.msg_i % len(msgs)].format(
            bpm=f"{f.bpm:.0f}" if f.bpm > 0 else "--",
            section=f.section.upper(),
        ).upper()

        base = self._bitmap(text)
        field = base * (0.78 + 0.22 * f.beat_pulse) * (0.72 + 0.28 * max(f.energy, 0.3))

        # Bass shears the letters horizontally; the drop tears them apart.
        # Kept deliberately small: this is text, and it has to stay readable.
        amp = f.bass * (0.5 + 2.5 * f.tension)
        if amp > 1.0:
            rowsv = np.arange(self.rows, dtype=np.float32)
            shift = (np.sin(rowsv * 0.4 + self.t * 5.0) * amp).astype(np.int32)
            cidx = (np.arange(self.cols, dtype=np.int32)[None, :] - shift[:, None]) % self.cols
            field = np.take_along_axis(field, cidx, axis=1)

        # A dim spectrum floor keeps the screen from being mostly dead space.
        n = len(f.bands)
        b = np.interp(np.linspace(0, n - 1, self.cols), np.arange(n), f.bands).astype(np.float32)
        h = (b * self.rows * 0.22)
        d = (self.rows - 1) - np.arange(self.rows, dtype=np.float32)[:, None]
        field = np.maximum(field, np.clip(h[None, :] - d, 0.0, 1.0) * 0.30)

        tone = np.clip(field * 0.75 + 0.22 + 0.15 * f.tension, 0.0, 1.0).astype(np.float32)
        canvas.draw_field(np.clip(field, 0, 1), tone, blend="set")
        if self._error:
            canvas.text(1, 0, f"banner: {self._error}"[: self.cols], (220, 90, 90), center=True)
