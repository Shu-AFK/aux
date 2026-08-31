"""Optional camera input.

Runs on its own thread so a slow or stalled camera can never stall the render
loop, and is entirely optional -- if it fails to open, camera scenes fall back
to a generated field and the show goes on.
"""

from __future__ import annotations

import threading
import time

import numpy as np


def frame_to_grid(frame: np.ndarray, rows: int, cols: int, cell_aspect: float,
                  mirror: bool = False) -> np.ndarray | None:
    """A greyscale frame as a (rows, cols) luminance field, centre-cropped so
    the image keeps its proportions on a grid of non-square cells."""
    if frame is None:
        return None
    try:
        import cv2
    except Exception:
        return None
    h, w = frame.shape
    target = (cols * cell_aspect) / max(rows, 1)   # desired width/height
    cur = w / h
    if cur > target:
        new_w = max(1, int(h * target))
        x0 = (w - new_w) // 2
        frame = frame[:, x0:x0 + new_w]
    elif cur < target:
        new_h = max(1, int(w / target))
        y0 = (h - new_h) // 2
        frame = frame[y0:y0 + new_h, :]
    small = cv2.resize(frame, (cols, rows), interpolation=cv2.INTER_AREA)
    if mirror:
        small = small[:, ::-1]
    return np.ascontiguousarray(small, np.float32)


def frame_to_edges(frame: np.ndarray, rows: int, cols: int, cell_aspect: float,
                   mirror: bool = False) -> np.ndarray | None:
    """Edge magnitude on the same grid -- an outline look that stays legible on
    a TV across a room where flat luminance turns to mush."""
    try:
        import cv2
    except Exception:
        return None
    small = frame_to_grid(frame, rows * 2, cols * 2, cell_aspect, mirror)
    if small is None:
        return None
    gx = cv2.Sobel(small, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(small, cv2.CV_32F, 0, 1, ksize=3)
    mag = np.sqrt(gx * gx + gy * gy)
    mag = cv2.resize(mag, (cols, rows), interpolation=cv2.INTER_AREA)
    peak = float(mag.max())
    if peak > 1e-5:
        mag /= peak
    return np.ascontiguousarray(mag, np.float32)


class Camera:
    def __init__(self, index: int = 0, width: int = 640, height: int = 480, fps: int = 30):
        self.index = index
        self.width = width
        self.height = height
        self.fps = fps
        self.available = False
        self.error: str | None = None
        self._frame: np.ndarray | None = None   # grayscale float32 0..1
        self._lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None
        self._cap = None

    def start(self) -> bool:
        try:
            import cv2  # noqa: F401
        except Exception as exc:
            self.error = f"opencv unavailable: {exc}"
            return False
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        # Give the device a moment so callers can report status honestly.
        deadline = time.time() + 3.0
        while time.time() < deadline and not self.available and self.error is None:
            time.sleep(0.05)
        return self.available

    def stop(self) -> None:
        self._running = False
        if self._thread:
            self._thread.join(timeout=1.5)
        if self._cap is not None:
            try:
                self._cap.release()
            except Exception:
                pass
            self._cap = None
        self.available = False

    def _run(self) -> None:
        import cv2
        cap = cv2.VideoCapture(self.index, cv2.CAP_V4L2)
        if not cap.isOpened():
            cap = cv2.VideoCapture(self.index)
        if not cap.isOpened():
            self.error = f"could not open camera {self.index}"
            return
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        cap.set(cv2.CAP_PROP_FPS, self.fps)
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass
        self._cap = cap
        self.available = True
        while self._running:
            ok, frame = cap.read()
            if not ok:
                time.sleep(0.02)
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
            with self._lock:
                self._frame = gray
        cap.release()
        self._cap = None
        self.available = False

    # -- consumption -----------------------------------------------------
    def raw(self) -> np.ndarray | None:
        with self._lock:
            return None if self._frame is None else self._frame

    def grid(self, rows: int, cols: int, cell_aspect: float, mirror: bool = True) -> np.ndarray | None:
        return frame_to_grid(self.raw(), rows, cols, cell_aspect, mirror)

    def edges_grid(self, rows: int, cols: int, cell_aspect: float, mirror: bool = True) -> np.ndarray | None:
        frame = self.raw()
        return None if frame is None else frame_to_edges(frame, rows, cols, cell_aspect, mirror)


def list_cameras(max_index: int = 8) -> list[int]:
    """Indices that actually deliver a frame (skips IR / metadata nodes)."""
    try:
        import cv2
    except Exception:
        return []
    found = []
    for i in range(max_index):
        cap = cv2.VideoCapture(i, cv2.CAP_V4L2)
        if cap.isOpened():
            ok, _ = cap.read()
            if ok:
                found.append(i)
        cap.release()
    return found
