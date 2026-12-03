"""Thin wrappers over the fastest available implementation of a few hot
pixel operations.

OpenCV's SIMD paths are several times quicker than the equivalent numpy for
full-frame resize/blur/multiply, and it is already a dependency for the camera.
Everything here falls back to numpy so the visualiser still runs if OpenCV is
missing -- just at a lower frame rate.
"""

from __future__ import annotations

import sys

import numpy as np

try:
    import cv2

    HAVE_CV2 = True
except Exception:  # pragma: no cover
    cv2 = None
    HAVE_CV2 = False

if HAVE_CV2 and sys.platform == "win32":
    # Measured on Windows (i7-11800H): with its default pool OpenCV kept ~6
    # cores busy for the same frame rate one core delivers -- the per-frame
    # calls are too small to split, and the idle workers spin. Next to DJ
    # software that is CPU stolen for nothing.
    cv2.setNumThreads(1)


def upscale_nearest(a: np.ndarray, fy: int, fx: int) -> np.ndarray:
    """Block-replicate an array by integer factors."""
    if HAVE_CV2:
        h, w = a.shape[:2]
        return cv2.resize(a, (w * fx, h * fy), interpolation=cv2.INTER_NEAREST)
    return np.repeat(np.repeat(a, fy, axis=0), fx, axis=1)


def mul_255(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """(a * b) / 255 on uint8 arrays, saturating."""
    if HAVE_CV2:
        return cv2.multiply(a, b, scale=1.0 / 255.0)
    return ((a.astype(np.uint16) * b.astype(np.uint16)) // 255).astype(np.uint8)


def scale_u8(a: np.ndarray, alpha: float) -> np.ndarray:
    if HAVE_CV2:
        return cv2.convertScaleAbs(a, alpha=alpha)
    return np.clip(a.astype(np.float32) * alpha, 0, 255).astype(np.uint8)


def maximum(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return cv2.max(a, b) if HAVE_CV2 else np.maximum(a, b)


def add_weighted(a: np.ndarray, b: np.ndarray, beta: float) -> np.ndarray:
    """a + b*beta, saturating."""
    if HAVE_CV2:
        return cv2.addWeighted(a, 1.0, b, beta, 0.0)
    return np.clip(a.astype(np.float32) + b.astype(np.float32) * beta, 0, 255).astype(np.uint8)


def blend(a: np.ndarray, b: np.ndarray, t: float) -> np.ndarray:
    """Linear crossfade from a to b, t in 0..1."""
    if t <= 0.001:
        return a
    if t >= 0.999:
        return b
    if HAVE_CV2:
        return cv2.addWeighted(a, 1.0 - t, b, t, 0.0)
    return (a.astype(np.float32) * (1.0 - t)
            + b.astype(np.float32) * t).astype(np.uint8)


def gray_to_bgr(a: np.ndarray) -> np.ndarray:
    if HAVE_CV2:
        return cv2.cvtColor(a, cv2.COLOR_GRAY2BGR)
    return np.repeat(a[:, :, None], 3, axis=2)


def blur_down_up(a: np.ndarray, factor: int, sigma: float) -> np.ndarray:
    """Downsample, blur, and scale back up -- a cheap wide-radius glow."""
    h, w = a.shape[:2]
    if HAVE_CV2:
        small = cv2.resize(a, (max(1, w // factor), max(1, h // factor)),
                           interpolation=cv2.INTER_AREA)
        small = cv2.GaussianBlur(small, (0, 0), sigma)
        return cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)
    small = a[::factor, ::factor].astype(np.float32)
    for _ in range(2):
        small = (small
                 + np.roll(small, 1, 0) + np.roll(small, -1, 0)
                 + np.roll(small, 1, 1) + np.roll(small, -1, 1)) * 0.2
    up = np.repeat(np.repeat(small, factor, 0), factor, 1)[:h, :w]
    return np.clip(up, 0, 255).astype(np.uint8)


def lift(a: np.ndarray, k: float) -> np.ndarray:
    """Push toward white: a*(1-k) + 255*k."""
    if k <= 0.001:
        return a
    if HAVE_CV2:
        return cv2.convertScaleAbs(a, alpha=1.0 - k, beta=255.0 * k)
    return (a.astype(np.float32) * (1.0 - k) + 255.0 * k).astype(np.uint8)


def zoom(a: np.ndarray, scale: float, angle: float = 0.0) -> np.ndarray:
    """Scale (and rotate, in degrees) about the centre, keeping the size.
    Without OpenCV the rotation is dropped and the zoom is nearest-neighbour."""
    if abs(scale - 1.0) < 1e-4 and abs(angle) < 1e-3:
        return a
    h, w = a.shape[:2]
    if HAVE_CV2:
        m = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle, scale)
        return cv2.warpAffine(a, m, (w, h), flags=cv2.INTER_LINEAR,
                              borderMode=cv2.BORDER_CONSTANT)
    ys = ((np.arange(h) - h / 2.0) / scale + h / 2.0).astype(np.int32)
    xs = ((np.arange(w) - w / 2.0) / scale + w / 2.0).astype(np.int32)
    return a[np.clip(ys, 0, h - 1)][:, np.clip(xs, 0, w - 1)]
