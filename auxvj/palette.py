"""Colour palettes as 256-entry lookup tables.

Scenes emit a 0..1 float field; a LUT turns it into RGB. Swapping the LUT
restyles every scene at once, which is the fastest way to change the mood of a
room mid-set.
"""

from __future__ import annotations

import numpy as np

# name -> control points: (position 0..1, (r, g, b))
_DEFS: dict[str, list[tuple[float, tuple[int, int, int]]]] = {
    "amber": [(0.0, (0, 0, 0)), (0.4, (120, 45, 0)), (0.75, (255, 150, 20)), (1.0, (255, 240, 190))],
    "phosphor": [(0.0, (0, 0, 0)), (0.35, (0, 70, 30)), (0.7, (30, 230, 90)), (1.0, (200, 255, 210))],
    "synthwave": [(0.0, (10, 0, 25)), (0.35, (90, 15, 130)), (0.65, (240, 40, 150)), (0.85, (60, 220, 255)), (1.0, (255, 255, 255))],
    "ice": [(0.0, (0, 4, 20)), (0.4, (10, 70, 150)), (0.75, (80, 200, 255)), (1.0, (240, 253, 255))],
    "fire": [(0.0, (0, 0, 0)), (0.3, (110, 10, 5)), (0.6, (240, 80, 10)), (0.85, (255, 200, 40)), (1.0, (255, 255, 230))],
    "mono": [(0.0, (0, 0, 0)), (1.0, (255, 255, 255))],
    "acid": [(0.0, (2, 10, 0)), (0.4, (40, 130, 10)), (0.7, (170, 255, 30)), (1.0, (250, 255, 200))],
    "ultraviolet": [(0.0, (4, 0, 14)), (0.4, (70, 20, 160)), (0.7, (170, 90, 255)), (1.0, (235, 220, 255))],
    "infrared": [(0.0, (0, 0, 8)), (0.3, (0, 40, 120)), (0.55, (190, 30, 120)), (0.8, (255, 90, 40)), (1.0, (255, 245, 200))],
    "cyber": [(0.0, (0, 8, 12)), (0.4, (0, 110, 130)), (0.7, (0, 240, 220)), (0.9, (255, 240, 60)), (1.0, (255, 255, 255))],
    # --- harder, colder palettes for techno ---
    "concrete": [(0.0, (0, 0, 0)), (0.35, (42, 44, 48)), (0.7, (140, 145, 152)), (0.9, (215, 218, 222)), (1.0, (255, 255, 255))],
    "blood": [(0.0, (0, 0, 0)), (0.35, (60, 0, 6)), (0.65, (170, 12, 20)), (0.88, (240, 60, 45)), (1.0, (255, 225, 215))],
    "void": [(0.0, (0, 0, 0)), (0.45, (10, 20, 55)), (0.75, (40, 90, 210)), (0.92, (170, 205, 255)), (1.0, (255, 255, 255))],
    "rust": [(0.0, (0, 0, 0)), (0.35, (48, 26, 8)), (0.65, (150, 76, 18)), (0.85, (225, 140, 40)), (1.0, (255, 235, 200))],
}

PALETTE_NAMES = list(_DEFS.keys())


def _build(points: list[tuple[float, tuple[int, int, int]]]) -> np.ndarray:
    xs = np.linspace(0.0, 1.0, 256)
    pos = np.array([p for p, _ in points], np.float32)
    cols = np.array([c for _, c in points], np.float32)
    lut = np.empty((256, 3), np.float32)
    for ch in range(3):
        lut[:, ch] = np.interp(xs, pos, cols[:, ch])
    return np.clip(lut, 0, 255).astype(np.uint8)


LUTS: dict[str, np.ndarray] = {name: _build(pts) for name, pts in _DEFS.items()}


def get(name: str) -> np.ndarray:
    return LUTS.get(name, LUTS["amber"])


def apply(lut: np.ndarray, field: np.ndarray) -> np.ndarray:
    """Map a float field in 0..1 through a LUT -> (..., 3) uint8."""
    i = np.clip(field * 255.0, 0, 255).astype(np.uint8)
    return lut[i]


def hue_shift(lut: np.ndarray, amount: float) -> np.ndarray:
    """Rotate a LUT's colours without touching its luminance ramp."""
    if abs(amount) < 1e-3:
        return lut
    a = amount * 2.0 * np.pi
    c, s = np.cos(a), np.sin(a)
    # YIQ rotation -- cheap and preserves perceived brightness well enough.
    m = np.array([
        [0.299 + 0.701 * c + 0.168 * s, 0.587 - 0.587 * c + 0.330 * s, 0.114 - 0.114 * c - 0.497 * s],
        [0.299 - 0.299 * c - 0.328 * s, 0.587 + 0.413 * c + 0.035 * s, 0.114 - 0.114 * c + 0.292 * s],
        [0.299 - 0.300 * c + 1.250 * s, 0.587 - 0.588 * c - 1.050 * s, 0.114 + 0.886 * c - 0.203 * s],
    ], np.float32)
    out = lut.astype(np.float32) @ m.T
    return np.clip(out, 0, 255).astype(np.uint8)
