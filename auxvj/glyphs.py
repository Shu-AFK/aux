"""Glyph atlas and the ASCII -> pixels compositor.

Blitting one surface per character would cap us at a few thousand cells.
Instead every glyph is pre-rendered once into a coverage atlas, and a whole
frame is composited with a handful of numpy operations, which holds 60 fps at
a 200x60 grid comfortably.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

import numpy as np
import pygame
import pygame.freetype

from . import fastops

# Density ramps, dark -> bright. Picked live with the ramp hotkey.
RAMPS: dict[str, str] = {
    "classic": " .:-=+*#%@",
    "blocks": " ░▒▓█",
    "long": " .'`^\",:;Il!i><~+_-?][}{1)(|\\/tfjrxnuvczXYUJCLQ0OZmwqpdbkhao*#MW&8%B@$",
    "tech": " .-+=*ox#8@",
    "shade": " .·:*oO0@█",
    "binary": " .01█",
    "dots": " ⠁⠃⠇⡇⡧⣧⣯⣿",
    "minimal": "  ..::||",
}

FONT_CANDIDATES = [
    "CaskaydiaMono Nerd Font", "JetBrainsMono Nerd Font", "JetBrains Mono",
    "FiraCode Nerd Font", "Fira Code", "Hack Nerd Font", "Hack",
    "DejaVu Sans Mono", "Noto Sans Mono", "Liberation Mono",
]

# Everything any ramp or on-screen text can need.
BASE_CHARSET = "".join(chr(c) for c in range(32, 127))

# Half-width katakana for the rain scene. Many programming fonts lack these,
# so the atlas detects and reports which ones actually rendered.
MATRIX_CHARS = "\uff66\uff67\uff68\uff69\uff6a\uff6b\uff6c\uff6d\uff6e\uff6f\uff70\uff71\uff72\uff73\uff74\uff75\uff76\uff77\uff78\uff79\uff7a\uff7b\uff7c\uff7d\uff7e\uff7f\uff80\uff81\uff82\uff83\uff84\uff85\uff86\uff87\uff88\uff89\uff8a\uff8b\uff8c\uff8d\uff8e\uff8f\uff90\uff91\uff92\uff93\uff94\uff95\uff96\uff97\uff98\uff99\uff9a\uff9b\uff9c\uff9d"

# Rendered to identify the font's .notdef box, so unsupported glyphs can be
# filtered out instead of littering the screen with tofu.
_SENTINEL = "\uf8ff"


def find_font() -> str | None:
    """Resolve a monospace font file, preferring good programming faces."""
    if shutil.which("fc-match"):
        for name in FONT_CANDIDATES:
            try:
                path = subprocess.run(
                    ["fc-match", "-f", "%{file}", f"{name}:style=Regular"],
                    capture_output=True, text=True, timeout=3,
                ).stdout.strip()
            except Exception:
                continue
            if path and os.path.exists(path):
                fam = subprocess.run(
                    ["fc-match", "-f", "%{family}", f"{name}:style=Regular"],
                    capture_output=True, text=True, timeout=3,
                ).stdout.strip()
                # fc-match always answers; only accept a real match, except for
                # the last few generic entries which are acceptable fallbacks.
                if name.split()[0].lower() in fam.lower() or name in FONT_CANDIDATES[-3:]:
                    return path
        try:
            path = subprocess.run(
                ["fc-match", "-f", "%{file}", "monospace"],
                capture_output=True, text=True, timeout=3,
            ).stdout.strip()
            if path and os.path.exists(path):
                return path
        except Exception:
            pass
    for p in (
        "/usr/share/fonts/noto/NotoSansMono-Regular.ttf",
        "/usr/share/fonts/liberation/LiberationMono-Regular.ttf",
        "/usr/share/fonts/TTF/DejaVuSansMono.ttf",
    ):
        if os.path.exists(p):
            return p
    if sys.platform == "win32":
        return _find_windows_font()
    return None


#: Windows has no fontconfig. File names of good monospace faces, best first:
#: Cascadia (ships with Windows Terminal, often installed per user), then
#: Consolas and Lucida Console, which every Windows install has.
WINDOWS_FONT_FILES = [
    "CaskaydiaMonoNerdFont-Regular.ttf", "CascadiaMono.ttf", "CascadiaCode.ttf",
    "JetBrainsMono-Regular.ttf", "consola.ttf", "lucon.ttf",
]


def _find_windows_font() -> str | None:
    """Look in the per-user and the system font folders.

    Without this pygame falls back to its bundled sans-serif, which is not
    monospaced, and every column of the grid comes out ragged.
    """
    dirs = [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "Windows", "Fonts"),
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"),
    ]
    for name in WINDOWS_FONT_FILES:
        for d in dirs:
            path = os.path.join(d, name)
            if os.path.isfile(path):
                return path
    return None


class GlyphAtlas:
    """Pre-rendered coverage masks for a charset, plus the frame compositor."""

    def __init__(self, font_path: str | None, cell_h: int = 16, bold: bool = False):
        pygame.freetype.init()
        self.font_path = font_path
        self.cell_h = cell_h
        extra = "".join(c for r in RAMPS.values() for c in r) + MATRIX_CHARS
        chars = BASE_CHARSET + extra + _SENTINEL
        # Deduplicate, keeping order.
        seen: dict[str, int] = {}
        for c in chars:
            if c not in seen:
                seen[c] = len(seen)
        self.char_index = seen
        self.chars = list(seen.keys())

        self.font = (
            pygame.freetype.Font(font_path, cell_h)
            if font_path else pygame.freetype.SysFont("monospace", cell_h)
        )
        self.font.origin = True
        if bold:
            self.font.strong = True

        adv = self.font.get_rect("M" * 10).width / 10.0
        self.cell_w = max(4, int(round(adv)))
        self.baseline = int(round(self.font.get_sized_ascender()))
        if self.baseline <= 0 or self.baseline >= cell_h:
            self.baseline = int(cell_h * 0.78)

        n = len(self.chars)
        self.atlas = np.zeros((n, cell_h, self.cell_w), np.uint8)
        surf = pygame.Surface((self.cell_w, cell_h), 0, 24)
        for i, ch in enumerate(self.chars):
            surf.fill((0, 0, 0))
            if ch != " ":
                try:
                    self.font.render_to(surf, (0, self.baseline), ch, fgcolor=(255, 255, 255))
                except Exception:
                    pass
            arr = pygame.surfarray.array3d(surf)[:, :, 0]  # (w, h)
            self.atlas[i] = arr.T
        self.space = self.char_index[" "]

        # Anything that renders identically to .notdef is missing from the font.
        notdef = self.atlas[self.char_index[_SENTINEL]]
        self._missing = {
            ch for ch, i in self.char_index.items()
            if ch != " " and np.array_equal(self.atlas[i], notdef)
        }

        self._ramp_cache: dict[str, np.ndarray] = {}
        self._buf: np.ndarray | None = None

    def ramp(self, name: str) -> np.ndarray:
        """Glyph indices for a named density ramp, dark -> bright."""
        if name not in self._ramp_cache:
            chars = RAMPS.get(name, RAMPS["classic"])
            self._ramp_cache[name] = np.array(
                [self.char_index.get(c, self.space) for c in chars], np.int32
            )
        return self._ramp_cache[name]

    def index_of(self, ch: str) -> int:
        return self.char_index.get(ch, self.space)

    def supported(self, chars: str) -> list[int]:
        """Glyph indices for the subset of `chars` this font can actually draw."""
        return [
            self.char_index[c] for c in chars
            if c in self.char_index and c not in self._missing
        ]

    def string_indices(self, s: str) -> np.ndarray:
        return np.array([self.char_index.get(c, self.space) for c in s], np.int32)

    @property
    def pixel_size(self) -> tuple[int, int]:
        return self.cell_w, self.cell_h

    def compose(self, idx: np.ndarray, fg: np.ndarray, bg: np.ndarray | None = None) -> np.ndarray:
        """(R,C) glyph indices + (R,C,3) colours -> (R*ch, C*cw, 3) uint8 pixels."""
        rows, cols = idx.shape
        ch, cw = self.cell_h, self.cell_w

        # Gather each cell's coverage mask, then interleave into a pixel raster.
        cov = self.atlas[idx]                                   # (R, C, ch, cw)
        cov = np.ascontiguousarray(cov.transpose(0, 2, 1, 3)).reshape(rows * ch, cols * cw)
        cov3 = fastops.gray_to_bgr(cov)

        fgb = fastops.upscale_nearest(np.ascontiguousarray(fg), ch, cw)
        if bg is None:
            return fastops.mul_255(fgb, cov3)
        bgb = fastops.upscale_nearest(np.ascontiguousarray(bg), ch, cw)
        return fastops.mul_255(fgb, cov3) + fastops.mul_255(bgb, 255 - cov3)
