"""Record the output to a video file, with the music on the audio track.

Frames go to ffmpeg through a bounded queue on a background thread. If the
encoder cannot keep up, frames are *dropped* rather than allowed to block the
render loop: a stuttering recording is a nuisance, but stuttering visuals in
front of a room are not acceptable.

The audio track is pulled by ffmpeg straight from the same monitor source the
visualiser listens to, so nothing has to be piped or synchronised by hand.
"""

from __future__ import annotations

import os
import queue
import signal
import shutil
import subprocess
import threading
import time
from datetime import datetime

import numpy as np

DEFAULT_DIR = os.path.expanduser("~/Videos/aux")
QUEUE_DEPTH = 8


class Recorder:
    def __init__(self, width: int, height: int, fps: int = 30,
                 audio_target: str | None = None, out_dir: str | None = None,
                 scale: str | None = None, crf: int = 20, preset: str = "veryfast"):
        self.width = width
        self.height = height
        self.fps = max(5, int(fps))
        self.audio_target = audio_target
        self.out_dir = os.path.expanduser(out_dir or DEFAULT_DIR)
        self.scale = scale
        self.crf = crf
        self.preset = preset

        self.active = False
        self.error: str | None = None
        self.path: str | None = None
        self.frames = 0
        self.dropped = 0
        self.started_at = 0.0

        self._proc: subprocess.Popen | None = None
        self._q: queue.Queue | None = None
        self._thread: threading.Thread | None = None
        self._next_due = 0.0

    @property
    def elapsed(self) -> float:
        return (time.monotonic() - self.started_at) if self.active else 0.0

    # -- lifecycle -------------------------------------------------------
    def start(self) -> bool:
        if self.active:
            return True
        if shutil.which("ffmpeg") is None:
            self.error = "ffmpeg not found"
            return False
        try:
            os.makedirs(self.out_dir, exist_ok=True)
        except Exception as exc:
            self.error = f"cannot create {self.out_dir}: {exc}"
            return False

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.path = os.path.join(self.out_dir, f"aux-{stamp}.mp4")

        cmd = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "rgb24",
            "-s", f"{self.width}x{self.height}", "-r", str(self.fps), "-i", "-",
        ]
        if self.audio_target:
            cmd += ["-f", "pulse", "-i", self.audio_target]
        if self.scale:
            cmd += ["-vf", f"scale={self.scale}:flags=bicubic"]
        cmd += ["-c:v", "libx264", "-preset", self.preset, "-crf", str(self.crf),
                "-pix_fmt", "yuv420p"]
        if self.audio_target:
            # No -shortest here: it truncates the output to whatever the live
            # audio device happened to deliver, which loses most of the video.
            # SIGINT at stop time is what ends the capture cleanly.
            cmd += ["-c:a", "aac", "-b:a", "192k"]
        cmd += ["-movflags", "+faststart", self.path]

        try:
            self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                          stdout=subprocess.DEVNULL,
                                          stderr=subprocess.PIPE)
        except Exception as exc:
            self.error = f"failed to start ffmpeg: {exc}"
            return False

        self._q = queue.Queue(maxsize=QUEUE_DEPTH)
        self.active = True
        self.error = None
        self.frames = 0
        self.dropped = 0
        self.started_at = time.monotonic()
        self._next_due = 0.0
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()
        return True

    def _pump(self) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        while True:
            item = self._q.get()
            if item is None:
                break
            try:
                self._proc.stdin.write(item)
            except (BrokenPipeError, ValueError):
                self.error = "ffmpeg stopped unexpectedly"
                self.active = False
                break
        try:
            if self._proc.stdin and not self._proc.stdin.closed:
                self._proc.stdin.close()
        except Exception:
            pass

    # -- feeding ---------------------------------------------------------
    def offer(self, frame: np.ndarray) -> None:
        """Called every rendered frame. Paces to the recording rate itself and
        drops rather than blocks when the encoder is behind."""
        if not self.active or self._q is None:
            return
        now = time.monotonic()
        interval = 1.0 / self.fps
        if self._next_due == 0.0:
            self._next_due = now
        # Tolerance matters: at a 60 fps render loop, two frames sum to 32.2 ms
        # and a strict 33.3 ms threshold misses every time, silently halving the
        # capture rate. Accept anything close enough, then advance the schedule
        # by exactly one interval so the rate stays honest over time.
        if now < self._next_due - interval * 0.3:
            return
        self._next_due += interval
        if self._next_due < now:          # fell behind (stall); resync
            self._next_due = now + interval
        if frame.shape[0] != self.height or frame.shape[1] != self.width:
            return                        # grid was resized; skip until restarted
        try:
            self._q.put_nowait(np.ascontiguousarray(frame).tobytes())
            self.frames += 1
        except queue.Full:
            self.dropped += 1

    # -- shutdown --------------------------------------------------------
    def stop(self) -> str | None:
        if not self.active:
            return None
        self.active = False
        path = self.path
        try:
            if self._q is not None:
                self._q.put(None, timeout=1.0)
        except Exception:
            pass
        if self._thread:
            self._thread.join(timeout=5.0)
        if self._proc:
            # Closing the video pipe is not enough to stop ffmpeg while a live
            # audio device is still open. SIGINT is what makes it finalise the
            # container; killing it instead leaves an MP4 with no moov atom,
            # which no player will open.
            try:
                self._proc.send_signal(signal.SIGINT)
            except Exception:
                pass
            try:
                self._proc.wait(timeout=20.0)
            except Exception:
                self._proc.kill()
                self._proc.wait(timeout=5.0)
            # 255 is ffmpeg's exit code after the SIGINT we send ourselves, so
            # it means a normal stop, not a failure.
            if self._proc.returncode not in (0, 255, None):
                err = b""
                try:
                    err = self._proc.stderr.read() if self._proc.stderr else b""
                except Exception:
                    pass
                self.error = (err.decode("utf-8", "replace").strip().splitlines() or
                              [f"ffmpeg exited {self._proc.returncode}"])[-1]
        self._proc = None
        self._q = None
        return path
