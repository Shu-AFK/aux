"""Record the output to a video file, with the music on the audio track.

Frames go to ffmpeg through a bounded queue on a background thread. If the
encoder cannot keep up, frames are *dropped* rather than allowed to block the
render loop: a stuttering recording is a nuisance, but stuttering visuals in
front of a room are not acceptable.

The audio track is pulled by ffmpeg straight from the same monitor source the
visualiser listens to, so nothing has to be piped or synchronised by hand.

Windows is different: ffmpeg cannot open a WASAPI loopback, and there are no
POSIX signals to make it finalise a live capture. There the video is encoded
alone, the audio is taken from aux's own capture at the endpoint's native rate
and written to a WAV alongside, and the two are muxed in the background once
recording stops (see WindowsMux).
"""

from __future__ import annotations

import os
import queue
import signal
import shutil
import subprocess
import sys
import threading
import time
import wave
from datetime import datetime

import numpy as np

DEFAULT_DIR = os.path.expanduser("~/Videos/aux")
QUEUE_DEPTH = 8


class Recorder:
    def __init__(self, width: int, height: int, fps: int = 30,
                 audio_target: str | None = None, out_dir: str | None = None,
                 scale: str | None = None, crf: int = 20, preset: str = "veryfast",
                 audio_source=None):
        self.win = sys.platform == "win32"
        if self.win:
            audio_target = None                # no PulseAudio; see WindowsMux
        self.audio_source = audio_source if self.win else None
        self.mux: WindowsMux | None = None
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
            self.error = "ffmpeg not found" + (" (winget install ffmpeg)" if self.win else "")
            return False
        try:
            os.makedirs(self.out_dir, exist_ok=True)
        except Exception as exc:
            self.error = f"cannot create {self.out_dir}: {exc}"
            return False

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.path = os.path.join(self.out_dir, f"aux-{stamp}.mp4")
        video_path = self.path
        if self.win:
            self.mux = WindowsMux(self.path, self.audio_source)
            video_path = self.mux.video_path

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
        cmd += ["-movflags", "+faststart", video_path]

        try:
            self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                          stdout=subprocess.DEVNULL,
                                          stderr=subprocess.PIPE)
        except Exception as exc:
            self.error = f"failed to start ffmpeg: {exc}"
            return False
        if self.mux is not None:
            self.mux.start_audio()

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
        if self._proc and self.win:
            # The video-only encoder ends by itself once its input pipe is
            # closed (the pump did that); there is no SIGINT to send anyway.
            self.mux.stop_audio()
            try:
                self._proc.wait(timeout=30.0)
            except Exception:
                self._proc.kill()
                self._proc.wait(timeout=5.0)
            if self._proc.returncode != 0:
                self.error = self._stderr_tail() or f"ffmpeg exited {self._proc.returncode}"
                self.mux.cleanup_audio()
            else:
                self.mux.finish(self.frames, self.fps)
        elif self._proc:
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

    def _stderr_tail(self) -> str:
        try:
            err = self._proc.stderr.read() if self._proc and self._proc.stderr else b""
        except Exception:
            return ""
        lines = err.decode("utf-8", "replace").strip().splitlines()
        return lines[-1] if lines else ""

    @property
    def finishing(self) -> bool:
        """True while a Windows recording is still being muxed after stop()."""
        return self.mux is not None and self.mux.busy


class WindowsMux:
    """Windows: the audio half of a recording, and the final mux.

    The audio comes from the capture source's native-rate tap (no linear
    resampling), as 16-bit PCM with TPDF dither -- CD quality, and a 4 GB WAV
    still holds over six hours. Silence while nothing renders arrives as
    zeros, so the WAV runs in real time from start to stop.

    The video can run short of real time: frames are dropped when the encoder
    lags, and a render loop slower than --rec-fps hands over fewer frames than
    the nominal rate assumes. Muxing therefore rescales the video timestamps
    (-itsscale, no re-encode) so its length matches the audio's, which keeps
    the picture on the beat over a whole set. Muxing runs on a thread so the
    visuals never stall while the AAC is encoded.
    """

    def __init__(self, final_path: str, source):
        base = final_path[: -len(".mp4")]
        self.path = final_path
        self.video_path = base + ".video.mp4"
        self.wav_path = base + ".wav"
        self.source = source if hasattr(source, "add_tap") else None
        self.error: str | None = None
        self.warning: str | None = None
        self.busy = False
        self._wav: wave.Wave_write | None = None
        self._rate = 0
        self._frames = 0
        self._q: queue.SimpleQueue = queue.SimpleQueue()
        self._writer: threading.Thread | None = None
        self._thread: threading.Thread | None = None
        self._rng = np.random.default_rng()

    # -- audio capture ---------------------------------------------------
    def start_audio(self) -> None:
        if self.source is None or not getattr(self.source, "native_rate", 0):
            self.warning = "no WASAPI capture to record from: video only"
            return
        self._rate = int(self.source.native_rate)
        self._wav = wave.open(self.wav_path, "wb")
        self._wav.setnchannels(2)
        self._wav.setsampwidth(2)
        self._wav.setframerate(self._rate)
        self._writer = threading.Thread(target=self._write_loop, daemon=True)
        self._writer.start()
        self.source.add_tap(self._on_audio)

    def _on_audio(self, frames: np.ndarray, rate: int) -> None:
        if rate != self._rate:
            # The device came back at another rate. Keep the timeline with
            # silence rather than resample it badly; the HUD/console already
            # report the reconnect.
            frames = np.zeros((int(round(len(frames) * self._rate / rate)), 2), np.float32)
            if self.warning is None:
                self.warning = (f"device rate changed to {rate} Hz mid-recording; "
                                f"recorded silence from there")
        self._q.put(frames)

    def _write_loop(self) -> None:
        while True:
            frames = self._q.get()
            if frames is None:
                break
            # TPDF dither: the sum of two uniform noises, one LSB peak to peak,
            # so quiet fades decay smoothly instead of into quantisation grit.
            noise = (self._rng.random(frames.shape, np.float32)
                     - self._rng.random(frames.shape, np.float32))
            pcm = np.clip(frames * 32767.0 + noise, -32768, 32767)
            self._wav.writeframes(np.round(pcm).astype("<i2").tobytes())
            self._frames += len(frames)

    def stop_audio(self) -> None:
        if self.source is not None:
            self.source.remove_tap(self._on_audio)
        if self._writer is not None:
            self._q.put(None)
            self._writer.join(timeout=10.0)
        if self._wav is not None:
            self._wav.close()

    def cleanup_audio(self) -> None:
        if self._wav is not None and os.path.exists(self.wav_path):
            try:
                os.remove(self.wav_path)
            except OSError:
                pass

    # -- muxing ----------------------------------------------------------
    def finish(self, video_frames: int, fps: int) -> None:
        self.busy = True
        self._thread = threading.Thread(target=self._mux, args=(video_frames, fps),
                                        daemon=True)
        self._thread.start()

    def wait(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _mux(self, video_frames: int, fps: int) -> None:
        try:
            if self._wav is None or self._frames == 0:
                os.replace(self.video_path, self.path)
                return
            audio_s = self._frames / self._rate
            video_s = video_frames / fps if video_frames else 0.0
            scale = audio_s / video_s if video_s > 0 else 1.0
            cmd = ["ffmpeg", "-y", "-loglevel", "error",
                   "-itsscale", f"{scale:.6f}", "-i", self.video_path,
                   "-i", self.wav_path,
                   "-map", "0:v:0", "-map", "1:a:0",
                   "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                   "-movflags", "+faststart", self.path]
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, timeout=3600)
            if proc.returncode != 0:
                tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
                self.error = (f"mux failed ({tail[-1] if tail else proc.returncode}); "
                              f"kept {os.path.basename(self.video_path)} and "
                              f"{os.path.basename(self.wav_path)}")
                return
            for p in (self.video_path, self.wav_path):
                try:
                    os.remove(p)
                except OSError:
                    pass
        except Exception as exc:
            self.error = f"mux failed: {exc}"
        finally:
            self.busy = False
