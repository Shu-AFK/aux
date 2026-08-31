"""Render the project logo using aux's own engine.

The logo is not drawn by hand: it goes through the same glyph atlas, palette
LUT, density ramp and post-processing chain that the visuals use, so it is a
genuine sample of the output. Regenerate with:

    ./.venv/bin/python tools/make_logo.py
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2
import numpy as np
import pygame
import pygame.freetype

from auxvj import palette
from auxvj.canvas import Canvas
from auxvj.glyphs import GlyphAtlas, find_font
from auxvj.postfx import FXConfig, PostFX

COLS, ROWS = 132, 26
TEXT = "AUX"


def text_field(atlas: GlyphAtlas, text: str, rows: int, cols: int,
               width_frac: float, height_frac: float, base_size: int = 96) -> np.ndarray:
    """Rasterise text once at a safe size, then scale it onto the cell grid."""
    font = pygame.freetype.Font(atlas.font_path, base_size)
    font.origin = False
    font.strong = True
    try:
        font.get_rect("A B", size=base_size)      # fake-bold can't do spaces in some fonts
    except Exception:
        font.strong = False

    rect = font.get_rect(text, size=base_size)
    pad = 8
    surf = pygame.Surface((rect.width + pad * 2, rect.height + pad * 2), 0, 24)
    surf.fill((0, 0, 0))
    font.render_to(surf, (pad, pad), text, fgcolor=(255, 255, 255), size=base_size)
    glyphs = pygame.surfarray.array3d(surf)[:, :, 0].T.astype(np.float32) / 255.0

    pw, ph = cols * atlas.cell_w, rows * atlas.cell_h
    aspect = glyphs.shape[1] / glyphs.shape[0]
    w_px = pw * width_frac
    h_px = w_px / aspect
    if h_px > ph * height_frac:
        h_px = ph * height_frac
        w_px = h_px * aspect
    w_cells = max(1, min(cols, int(round(w_px / atlas.cell_w))))
    h_cells = max(1, min(rows, int(round(h_px / atlas.cell_h))))
    return cv2.resize(glyphs, (w_cells, h_cells), interpolation=cv2.INTER_AREA)


def build(pal: str, ramp: str) -> np.ndarray:
    pygame.init()
    pygame.display.set_mode((64, 64))
    atlas = GlyphAtlas(find_font(), cell_h=16)
    canvas = Canvas(atlas, ROWS, COLS)

    field = np.zeros((ROWS, COLS), np.float32)
    tone = np.zeros((ROWS, COLS), np.float32)

    # A spectrum along the base: this is a music tool. Drawn as discrete bars
    # with gaps, because a continuous silhouette resolves into long horizontal
    # runs of low-density glyphs that read as streaks rather than as bars.
    rng = np.random.default_rng(7)
    x = np.linspace(0, 1, COLS)
    spec = (0.85 * np.exp(-((x - 0.10) ** 2) / 0.010)
            + 0.70 * np.exp(-((x - 0.27) ** 2) / 0.020)
            + 0.55 * np.exp(-((x - 0.48) ** 2) / 0.030)
            + 0.45 * np.exp(-((x - 0.68) ** 2) / 0.035)
            + 0.32 * np.exp(-((x - 0.88) ** 2) / 0.030)
            + 0.12 * rng.random(COLS))
    spec = np.clip(spec * (1.0 - 0.30 * x), 0, 1)
    bar_w, gap = 3, 1
    mask = ((np.arange(COLS) % (bar_w + gap)) < bar_w).astype(np.float32)
    band = int(ROWS * 0.36)                       # bars live in the bottom band only
    h = spec * band
    d = (ROWS - 1) - np.arange(ROWS, dtype=np.float32)[:, None]
    bars = np.clip(h[None, :] - d, 0.0, 1.0) * mask[None, :]
    field = np.maximum(field, bars * 0.72)
    tone = np.maximum(tone, bars * (x[None, :] * 0.55 + 0.30))

    # The wordmark.
    word = text_field(atlas, TEXT, ROWS, COLS, 0.60, 0.74)
    wh, ww = word.shape
    y0 = max(0, int(ROWS * 0.40) - wh // 2)
    x0 = (COLS - ww) // 2
    sl = (slice(y0, y0 + wh), slice(x0, x0 + ww))
    field[sl] = np.maximum(field[sl], word)
    tone[sl] = np.where(word > 0.05, 0.72 + 0.28 * word, tone[sl])

    canvas.draw_field(np.clip(field, 0, 1), np.clip(tone, 0, 1), blend="set")
    idx, fg = canvas.resolve(atlas.ramp(ramp), palette.get(pal))
    frame = atlas.compose(idx, fg)

    fx = PostFX(FXConfig(enabled=True, trails=0.0, bloom=0.42,
                         scanlines=0.12, chroma=0.6, vignette=0.38))
    return fx.apply(frame, beat_pulse=0.35, energy=0.75)


PALETTE, RAMP = "synthwave", "tech"

if __name__ == "__main__":
    out_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs")
    os.makedirs(out_dir, exist_ok=True)

    if "--variants" in sys.argv:
        tiles = []
        for pal, ramp in [("infrared", "classic"), ("cyber", "classic"),
                          ("synthwave", "tech"), ("acid", "classic")]:
            img = build(pal, ramp)
            lab = img.copy()
            cv2.putText(lab, f"{pal}/{ramp}", (12, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 0), 4)
            cv2.putText(lab, f"{pal}/{ramp}", (12, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 1)
            tiles.append(lab)
        cv2.imwrite(os.path.join(out_dir, "_variants.png"),
                    cv2.cvtColor(np.vstack(tiles), cv2.COLOR_RGB2BGR))
        print("wrote docs/_variants.png")
    else:
        img = build(PALETTE, RAMP)
        path = os.path.join(out_dir, "logo.png")
        cv2.imwrite(path, cv2.cvtColor(img, cv2.COLOR_RGB2BGR))
        print(f"wrote docs/logo.png  {img.shape[1]}x{img.shape[0]}  ({PALETTE}/{RAMP})")
