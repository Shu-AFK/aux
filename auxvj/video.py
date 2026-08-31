"""Video files as a frame source, so any clip can become an ASCII scene.

Decoding runs on its own thread at the clip's own frame rate, so a slow file
can never stall the render loop -- the scene just keeps drawing the last frame.
"""

from __future__ import annotations

import os
import threading
import time

import numpy as np

from .camera import frame_to_edges, frame_to_grid

VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".gif")


def expand_paths(entries) -> list[str]:
    """Accept files, directories or globs and return a sorted list of clips."""
    import glob

    out: list[str] = []
    for entry in entries or ():
        path = os.path.expanduser(str(entry))
        if os.path.isdir(path):
            for root, _, files in os.walk(path):
                out += [os.path.join(root, f) for f in sorted(files)
                        if f.lower().endswith(VIDEO_EXTS)]
        elif any(ch in path for ch in "*?["):
            out += [p for p in sorted(glob.glob(path))
                    if p.lower().endswith(VIDEO_EXTS)]
        elif os.path.isfile(path):
            out.append(path)
    seen, uniq = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


class VideoPlayer:
    def __init__(self, paths, speed: float = 1.0):
        self.paths = list(paths)
        self.index = 0
        self.speed = speed
        self.available = False
        self.error: str | None = None
        self._frame: np.ndarray | None = None
        self._lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None
        self._switch = threading.Event()

    @property
    def current(self) -> str | None:
        return self.paths[self.index] if self.paths else None

    def start(self) -> bool:
        if not self.paths:
            self.error = "no video files configured"
            return False
        try:
            import cv2  # noqa: F401
        except Exception as exc:
            self.error = f"opencv unavailable: {exc}"
            return False
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        deadline = time.time() + 4.0
        while time.time() < deadline and not self.available and self.error is None:
            time.sleep(0.05)
        return self.available

    def stop(self) -> None:
        self._running = False
        if self._thread:
            self._thread.join(timeout=1.5)
        self.available = False

    def next_clip(self, delta: int = 1) -> None:
        if self.paths:
            self.index = (self.index + delta) % len(self.paths)
            self._switch.set()

    def _run(self) -> None:
        import cv2
        while self._running:
            path = self.current
            if path is None:
                return
            cap = cv2.VideoCapture(path)
            if not cap.isOpened():
                self.error = f"cannot open {os.path.basename(path)}"
                if len(self.paths) <= 1:
                    return
                self.paths.pop(self.index)
                self.index %= max(1, len(self.paths))
                continue
            fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
            fps = float(np.clip(fps, 5.0, 60.0))
            self._switch.clear()
            self.error = None
            while self._running and not self._switch.is_set():
                ok, frame = cap.read()
                if not ok:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)   # loop
                    ok, frame = cap.read()
                    if not ok:
                        break
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
                with self._lock:
                    self._frame = gray
                self.available = True
                time.sleep(1.0 / (fps * max(0.15, self.speed)))
            cap.release()
        self.available = False

    def raw(self) -> np.ndarray | None:
        with self._lock:
            return self._frame

    def grid(self, rows: int, cols: int, cell_aspect: float) -> np.ndarray | None:
        return frame_to_grid(self.raw(), rows, cols, cell_aspect, mirror=False)

    def edges_grid(self, rows: int, cols: int, cell_aspect: float) -> np.ndarray | None:
        frame = self.raw()
        return None if frame is None else frame_to_edges(frame, rows, cols, cell_aspect, False)
