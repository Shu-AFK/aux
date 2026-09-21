"""The character grid scenes draw into.

Scenes work in "intensity + palette coordinate" space rather than in raw RGB.
Intensity picks the glyph from the active density ramp; the palette coordinate
picks the colour from the active LUT. That indirection is what lets one
keypress restyle every scene at once.

A separate overlay layer carries literal text (HUD, banners) so it stays crisp
regardless of what the field underneath is doing.
"""

from __future__ import annotations

import numpy as np

from .glyphs import GlyphAtlas


class Canvas:
    def __init__(self, atlas: GlyphAtlas, rows: int, cols: int):
        self.atlas = atlas
        self.rows = rows
        self.cols = cols
        self.inten = np.zeros((rows, cols), np.float32)
        self.color = np.zeros((rows, cols), np.float32)
        self._color_used = False
        self.ov_idx = np.full((rows, cols), -1, np.int32)
        self.ov_fg = np.zeros((rows, cols, 3), np.uint8)
        #: The LUT about to be used for this frame. Set by the app before each
        #: scene update, for the few scenes that colour their own overlay.
        self.active_lut: np.ndarray | None = None

    # -- lifecycle -------------------------------------------------------
    def clear(self) -> None:
        self.inten[:] = 0.0
        self.color[:] = 0.0
        self._color_used = False
        self.ov_idx[:] = -1

    def clear_overlay(self) -> None:
        self.ov_idx[:] = -1

    # -- field drawing ---------------------------------------------------
    def draw_field(
        self,
        inten: np.ndarray,
        color: np.ndarray | None = None,
        blend: str = "max",
    ) -> None:
        """Composite a (rows, cols) intensity field, optionally with its own
        palette coordinates. `blend` is 'max', 'add' or 'set'."""
        inten = np.asarray(inten, np.float32)
        if blend == "set":
            self.inten[:] = inten
            if color is not None:
                self.color[:] = color
                self._color_used = True
            return
        if blend == "add":
            if color is not None:
                w = inten
                tot = self.inten + w
                np.divide(self.color * self.inten + color * w, np.maximum(tot, 1e-6),
                          out=self.color)
                self._color_used = True
            self.inten += inten
            return
        # 'max' -- brighter contributor wins, and carries its colour with it.
        if color is not None:
            take = inten > self.inten
            self.color = np.where(take, color, self.color)
            self._color_used = True
        np.maximum(self.inten, inten, out=self.inten)

    def fade(self, factor: float) -> None:
        self.inten *= factor

    # -- text overlay ----------------------------------------------------
    def text(self, row: int, col: int, s: str, color=(255, 255, 255), center: bool = False) -> None:
        if not s or not (0 <= row < self.rows):
            return
        if center:
            col = (self.cols - len(s)) // 2
        idxs = self.atlas.string_indices(s)
        start = max(0, col)
        end = min(self.cols, col + len(s))
        if end <= start:
            return
        seg = idxs[start - col: end - col]
        space = self.atlas.space
        mask = seg != space
        cols = np.arange(start, end)[mask]
        if cols.size == 0:
            return
        self.ov_idx[row, cols] = seg[mask]
        self.ov_fg[row, cols] = np.asarray(color, np.uint8)

    def text_block(self, row: int, col: int, lines, color=(255, 255, 255), center: bool = False) -> None:
        for i, line in enumerate(lines):
            self.text(row + i, col, line, color, center=center)

    # -- resolve ---------------------------------------------------------
    def resolve(self, ramp: np.ndarray, lut: np.ndarray, gamma: float = 1.0,
                ramp_from: np.ndarray | None = None, keep: np.ndarray | None = None):
        """Produce (glyph indices, fg colours) for the compositor.

        While the ramp is changing, cells where `keep` is set still use
        `ramp_from`, so one ramp dissolves into the other cell by cell."""
        i = np.clip(self.inten, 0.0, 1.0)
        if gamma != 1.0:
            i = i ** gamma
        gidx = _lookup(ramp, i)
        if ramp_from is not None and keep is not None:
            gidx = np.where(keep, _lookup(ramp_from, i), gidx)

        coord = self.color if self._color_used else i
        fg = lut[np.clip(coord * 255.0, 0, 255).astype(np.uint8)]
        # Dim with intensity, but only gently. The density ramp already encodes
        # intensity in the glyph itself, so a linear colour multiply on top of it
        # double-counts and crushes the whole image into near-black.
        if self._color_used:
            dim = (0.55 + 0.45 * i)[:, :, None]
            fg = (fg.astype(np.float32) * dim).astype(np.uint8)

        m = self.ov_idx >= 0
        if m.any():
            gidx = np.where(m, self.ov_idx, gidx)
            fg = np.where(m[:, :, None], self.ov_fg, fg)
        return gidx, fg


def _lookup(ramp: np.ndarray, i: np.ndarray) -> np.ndarray:
    steps = len(ramp) - 1
    return ramp[np.clip((i * steps + 0.5).astype(np.int32), 0, steps)]
