"""Audio capture backends.

The visualiser listens to whatever the *speakers* are playing, not to a
particular application.  On Linux that means recording the monitor node of the
default PipeWire sink, which is exactly the master signal the DJ software sends
out -- no routing or configuration required on that side.

Every backend exposes the same contract: it fills a RingBuffer with float32
interleaved stereo at a known sample rate.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading

import numpy as np

SAMPLE_RATE = 48000
CHANNELS = 2


class RingBuffer:
    """Lock-protected circular buffer of float32 stereo frames.

    Tracks an absolute write counter so a consumer can pull fixed-size,
    non-overlapping windows and stay drift-free.
    """

    def __init__(self, capacity: int, channels: int = CHANNELS):
        self.capacity = capacity
        self.channels = channels
        self._buf = np.zeros((capacity, channels), np.float32)
        self._pos = 0
        self.total = 0  # absolute frames ever written
        self._lock = threading.Lock()

    def write(self, data: np.ndarray) -> None:
        n = len(data)
        if n == 0:
            return
        cap = self.capacity
        with self._lock:
            if n >= cap:
                self._buf[:] = data[-cap:]
                self._pos = 0
            else:
                end = self._pos + n
                if end <= cap:
                    self._buf[self._pos:end] = data
                else:
                    k = cap - self._pos
                    self._buf[self._pos:] = data[:k]
                    self._buf[:end - cap] = data[k:]
                self._pos = end % cap
            self.total += n

    def read_ending_at(self, abs_end: int, n: int) -> np.ndarray | None:
        """Return the n frames ending at absolute index `abs_end`, or None if
        that span has already been overwritten (or hasn't arrived yet)."""
        cap = self.capacity
        with self._lock:
            if abs_end > self.total or abs_end < n:
                return None
            if self.total - (abs_end - n) > cap:
                return None
            start_pos = (self._pos - (self.total - (abs_end - n))) % cap
            end_pos = (start_pos + n) % cap
            if start_pos < end_pos:
                return self._buf[start_pos:end_pos].copy()
            return np.concatenate((self._buf[start_pos:], self._buf[:end_pos]))

    def latest(self, n: int) -> np.ndarray:
        out = self.read_ending_at(self.total, n)
        return out if out is not None else np.zeros((n, self.channels), np.float32)


class AudioSource:
    """Base class. Subclasses fill `self.ring` from a background thread."""

    name = "none"

    def __init__(self, seconds: float = 8.0, samplerate: int = SAMPLE_RATE):
        self.samplerate = samplerate
        self.ring = RingBuffer(int(seconds * samplerate))
        self._running = False
        self._thread: threading.Thread | None = None
        self.error: str | None = None

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def _run(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError


class SilentSource(AudioSource):
    """No audio. Scenes still run, driven only by time."""

    name = "silent"

    def _run(self) -> None:
        import time
        block = np.zeros((1024, CHANNELS), np.float32)
        while self._running:
            self.ring.write(block)
            time.sleep(1024 / self.samplerate)


def default_monitor_target() -> str | None:
    """Name of the monitor node for the current default PipeWire/Pulse sink."""
    try:
        sink = subprocess.run(
            ["pactl", "get-default-sink"], capture_output=True, text=True, timeout=3
        ).stdout.strip()
    except Exception:
        return None
    if not sink or sink == "@DEFAULT_SINK@":
        return None
    return sink if sink.endswith(".monitor") else sink + ".monitor"


def list_monitor_sources() -> list[str]:
    try:
        out = subprocess.run(
            ["pactl", "list", "short", "sources"], capture_output=True, text=True, timeout=3
        ).stdout
    except Exception:
        return []
    names = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            names.append(parts[1])
    return names


def source_exists(name: str) -> bool:
    return name in list_monitor_sources()


class ParecSource(AudioSource):
    """Capture a PulseAudio/pipewire-pulse source, normally a sink monitor.

    `parec` is used rather than `pw-record` deliberately. pw-record's --target
    would not bind to a monitor node on the development machine and silently
    fell back to the default source -- i.e. the laptop microphone. Capturing
    crowd noise instead of the mix is the worst possible failure here, so this
    backend both uses the interface that works and verifies the device up front.
    """

    name = "pulse"

    def __init__(self, target: str | None = None, latency_ms: int = 20, **kw):
        super().__init__(**kw)
        self.target = target or default_monitor_target()
        self.latency_ms = latency_ms
        self.proc: subprocess.Popen | None = None

    @property
    def is_monitor(self) -> bool:
        return bool(self.target and self.target.endswith(".monitor"))

    def verify(self) -> str | None:
        """Return a human-readable problem with the chosen device, or None."""
        if shutil.which("parec") is None:
            return "parec not found (install libpulse / pulseaudio-utils)"
        if not self.target:
            return "could not determine the default sink's monitor"
        known = list_monitor_sources()
        if known and self.target not in known:
            return (f"source {self.target!r} does not exist. Available:\n  "
                    + "\n  ".join(known))
        return None

    def _run(self) -> None:
        problem = self.verify()
        if problem:
            self.error = problem
            return
        cmd = [
            "parec",
            "--format=float32le",
            f"--rate={self.samplerate}",
            f"--channels={CHANNELS}",
            f"--latency-msec={self.latency_ms}",
            "-d", str(self.target),
        ]
        try:
            self.proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0
            )
        except Exception as exc:
            self.error = f"failed to start parec: {exc}"
            return

        frame_bytes = CHANNELS * 4
        chunk = 1024 * frame_bytes
        assert self.proc.stdout is not None
        # A raw pipe read returns whatever is available, which is very often not
        # a whole number of frames. Carrying the remainder is essential: dropping
        # those leftover bytes shifts the stereo interleave permanently and
        # quietly corrupts every feature downstream.
        remainder = b""
        while self._running:
            data = self.proc.stdout.read(chunk)
            if not data:
                break
            if remainder:
                data = remainder + data
            n = len(data) // frame_bytes
            usable = n * frame_bytes
            remainder = data[usable:]
            if n == 0:
                continue
            arr = np.frombuffer(data[:usable], dtype=np.float32)
            self.ring.write(arr.reshape(n, CHANNELS))
        self._terminate()

    def _terminate(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=1.0)
            except Exception:
                self.proc.kill()

    def stop(self) -> None:
        self._running = False
        self._terminate()
        super().stop()


class SoundDeviceSource(AudioSource):
    """PortAudio capture. Path for Windows WASAPI loopback (Rekordbox) and for
    explicitly chosen input devices such as an external audio interface."""

    name = "sounddevice"

    def __init__(self, device=None, loopback: bool = False, **kw):
        super().__init__(**kw)
        self.device = device
        self.loopback = loopback

    def _run(self) -> None:
        try:
            import sounddevice as sd
        except Exception as exc:
            self.error = f"sounddevice unavailable: {exc}"
            return

        extra = None
        if self.loopback and sys.platform == "win32":
            try:
                extra = sd.WasapiSettings(loopback=True)
            except Exception:
                extra = None

        def callback(indata, frames, time_info, status):
            self.ring.write(np.asarray(indata, dtype=np.float32))

        try:
            with sd.InputStream(
                samplerate=self.samplerate,
                channels=CHANNELS,
                dtype="float32",
                blocksize=1024,
                device=self.device,
                callback=callback,
                extra_settings=extra,
            ):
                import time
                while self._running:
                    time.sleep(0.05)
        except Exception as exc:
            self.error = f"input stream failed: {exc}"


def make_source(kind: str = "auto", target: str | None = None, device=None) -> AudioSource:
    """Pick a capture backend.

    On Linux the default is the monitor of the default sink, so the visualiser
    hears exactly what the audience hears regardless of which application is
    playing -- the DJ software needs no routing changes at all.
    """
    if kind == "silent":
        return SilentSource()
    if kind == "sounddevice":
        return SoundDeviceSource(device=device, loopback=(sys.platform == "win32"))
    if kind in ("auto", "pulse"):
        if sys.platform.startswith("linux") and shutil.which("parec"):
            return ParecSource(target=target)
        # Windows: WASAPI loopback on the default output device covers Rekordbox.
        return SoundDeviceSource(device=device, loopback=(sys.platform == "win32"))
    raise ValueError(f"unknown audio source kind: {kind}")
