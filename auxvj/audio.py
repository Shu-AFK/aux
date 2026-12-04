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
    """PortAudio capture from an explicitly chosen *input* device, such as an
    external audio interface fed from the mixer's booth or record out.

    This backend never records loopback. It used to ask for
    ``sd.WasapiSettings(loopback=True)`` on Windows, but sounddevice 0.5 has no
    such parameter: the TypeError was swallowed and the stream quietly opened
    the default input -- the laptop microphone. Windows loopback now lives in
    WasapiLoopbackSource, and this class is only reached when the user asks
    for it by name.
    """

    name = "sounddevice"

    def __init__(self, device=None, **kw):
        super().__init__(**kw)
        self.device = device
        self.target = device
        if sys.platform == "win32":
            # On Windows this can only ever be a capture endpoint, so the HUD
            # and the console should flag it like any other non-monitor source.
            self.is_monitor = False

    def _run(self) -> None:
        try:
            import sounddevice as sd
        except Exception as exc:
            self.error = f"sounddevice unavailable: {exc}"
            return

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
            ):
                import time
                while self._running:
                    time.sleep(0.05)
        except Exception as exc:
            self.error = f"input stream failed: {exc}"


class LinearResampler:
    """Streaming sample-rate converter for float32 multichannel blocks.

    WASAPI shared mode hands us the endpoint's mix format, and a DJ controller
    is often running at 44.1 kHz. The analyser measures tempo in hops of a
    48 kHz stream, so feeding it 44.1 kHz unconverted reads every track ~8.8%
    fast (128 BPM shows as ~139) without any error. Converting at the source
    keeps a single internal rate for the analyser, the structure tracker and
    the recorder, and leaves the Linux path untouched.

    Linear interpolation is enough here: tempo depends only on the timing being
    exact, which the integer position bookkeeping below guarantees (no drift
    over hours), and the analyser renormalises every band adaptively, so the
    few dB of roll-off near the 16 kHz top band is invisible. Upsampling 44.1
    -> 48 kHz also creates no aliasing inside the analysed range.
    """

    def __init__(self, in_rate: int, out_rate: int, channels: int):
        from math import gcd
        g = gcd(int(in_rate), int(out_rate))
        self.up = int(out_rate) // g       # output frames per `down` input frames
        self.down = int(in_rate) // g
        self.channels = channels
        self._prev = np.zeros((1, channels), np.float32)  # last input frame seen
        self._seen = 0      # absolute input frames received
        self._made = 0      # absolute output frames produced

    def process(self, block: np.ndarray) -> np.ndarray:
        n = len(block)
        if n == 0:
            return np.zeros((0, self.channels), np.float32)
        if self.up == self.down:
            self._seen += n
            return block.astype(np.float32, copy=False)
        # `buf[0]` is absolute input frame `base`; on the very first block the
        # stored frame is a zero prefix at index -1, which no output reads.
        buf = np.concatenate((self._prev, block.astype(np.float32, copy=False)))
        base = self._seen - 1
        self._seen += n
        last = self._seen - 1
        # Output frame k sits at input position k * down / up. Emit every k whose
        # right-hand neighbour has already arrived.
        k_end = (last * self.up) // self.down
        if (last * self.up) % self.down == 0:
            k_end -= 1
        k_end += 1
        ks = np.arange(self._made, max(self._made, k_end), dtype=np.int64)
        self._prev = buf[-1:].copy()
        if ks.size == 0:
            return np.zeros((0, self.channels), np.float32)
        num = ks * self.down
        i0 = num // self.up - base
        frac = ((num % self.up) / self.up).astype(np.float32)[:, None]
        out = buf[i0] * (1.0 - frac) + buf[i0 + 1] * frac
        self._made = int(ks[-1]) + 1
        return out


LOOPBACK_SUFFIX = " [Loopback]"


def _endpoint_name(info: dict) -> str:
    name = info["name"]
    return name[: -len(LOOPBACK_SUFFIX)] if name.endswith(LOOPBACK_SUFFIX) else name


def short_endpoint_name(name: str) -> str:
    """'Línea (Traktor Kontrol S3)' -> 'Traktor Kontrol S3', ASCII only.

    Windows wraps the hardware name in a localised role ("Speakers", "Línea",
    "Altavoces"). The part in brackets is what identifies the device, and the
    HUD's glyph atlas only has ASCII.
    """
    import unicodedata
    a, b = name.find("("), name.rfind(")")
    core = name[a + 1:b] if 0 <= a < b else name
    return unicodedata.normalize("NFKD", core).encode("ascii", "ignore").decode() or name


def parse_channels(spec: str | None) -> tuple[int, int] | None:
    """'1,2' -> (1, 2); '3' -> (3, 3). 1-based, as printed on the hardware."""
    if spec is None or str(spec).strip() == "":
        return None
    parts = [p.strip() for p in str(spec).split(",") if p.strip()]
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        raise ValueError(f"--channels expects numbers like 1,2, got {spec!r}")
    if len(nums) == 1:
        nums = nums * 2
    if len(nums) != 2 or min(nums) < 1:
        raise ValueError(f"--channels expects one or two 1-based channels, got {spec!r}")
    return nums[0], nums[1]


def list_wasapi_loopbacks() -> tuple[list[dict], str | None]:
    """All WASAPI loopback devices and the name of Windows' default output.

    Only loopback devices are returned: they are the render endpoints seen from
    the capture side, i.e. what the speakers play. Real inputs (microphones,
    line-in) are deliberately not part of this list.
    """
    import pyaudiowpatch as pyaudio
    pa = pyaudio.PyAudio()
    try:
        try:
            wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            default = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])["name"]
        except OSError:
            default = None
        return [dict(d) for d in pa.get_loopback_device_info_generator()], default
    finally:
        pa.terminate()


#: How long a loopback may deliver nothing before the stream is reopened, and
#: how often a lost device is looked for again.
RETRY_SECONDS = 2.0


class WasapiLoopbackSource(AudioSource):
    """Windows: record the loopback of a WASAPI render endpoint.

    This is the Windows counterpart of recording a sink monitor on Linux: it
    hears exactly what an output device is playing, and like the Linux default
    it records Windows' default output unless told otherwise. DJ software
    usually plays through its own interface rather than the default output,
    though: `device` (--device, audio.device) picks an output by part of its
    name, e.g. "Kontrol S3". Only outputs are ever considered; an input
    device is never opened.

    The stream runs at the endpoint's own channel count and rate (shared mode
    leaves no choice). Two channels are kept -- 1/2 by default, which on a
    4-out DJ controller is the master, so the visuals never react to what the
    DJ is pre-listening on the cue -- and converted to 48 kHz before they
    reach the ring buffer.

    It also survives the device being unplugged or the DJ software being
    restarted mid-set. PortAudio only re-enumerates devices when it is fully
    re-initialised, so a stream that has died or gone quiet is closed and the
    output is looked up again every RETRY_SECONDS until it is back: the named
    one, or whatever is the default output by then. Silence is written
    meanwhile, so the visuals rest instead of freezing. `state` tells the HUD
    which of this is happening.
    """

    name = "wasapi"
    is_monitor = True

    def __init__(self, device: str | None = None, channels: tuple[int, int] | None = None,
                 **kw):
        super().__init__(**kw)
        self.target = device            # what the user asked for, if anything
        self._want_channels = channels  # None = pick per endpoint
        self.channels: tuple[int, int] | None = channels
        self.endpoint: str | None = None
        self.native_rate = 0
        self.native_channels = 0
        #: "live" (audio arriving), "waiting" (endpoint present but silent, e.g.
        #: Traktor closed) or "reconnecting" (endpoint gone or failed to open).
        self.state = "live"
        self._index: int | None = None
        self._checked = False
        self._problem: str | None = None
        self._taps: list = []
        self._tap_rest = 0.0

    @property
    def label(self) -> str:
        return short_endpoint_name(self.endpoint) if self.endpoint else "?"

    # -- native-rate taps ---------------------------------------------------
    def add_tap(self, fn) -> None:
        """Also deliver the selected channels at the endpoint's own rate.

        `fn(frames, rate)` gets float32 (n, 2) blocks on the capture thread,
        *before* the 48 kHz conversion: linear interpolation is fine for
        analysis but not for audio anyone will listen to, so the recorder
        takes the untouched stream. Gaps (nothing rendering, reconnecting)
        arrive as zeros, so a listener's timeline never shrinks. `fn` must
        return quickly.
        """
        self._taps = self._taps + [fn]

    def remove_tap(self, fn) -> None:
        self._taps = [t for t in self._taps if t is not fn]

    def _tap(self, frames: np.ndarray) -> None:
        for fn in self._taps:
            try:
                fn(frames, self.native_rate)
            except Exception:
                pass

    def _tap_silence(self, seconds: float) -> None:
        if not self._taps or self.native_rate <= 0:
            return
        exact = seconds * self.native_rate + self._tap_rest
        n = int(exact)
        self._tap_rest = exact - n
        if n:
            self._tap(np.zeros((n, CHANNELS), np.float32))

    def verify(self) -> str | None:
        """Resolve the endpoint and channels. Returns a problem, or None."""
        if not self._checked:
            self._checked = True
            self._problem = self._resolve()
        return self._problem

    def _resolve(self) -> str | None:
        """Pick the endpoint: the named one, or the current default output.

        Also runs on every reconnect, so without a name aux follows the
        default output if it changed meanwhile -- as the Linux default sink
        monitor would on the next start.
        """
        try:
            loopbacks, default = list_wasapi_loopbacks()
        except ImportError:
            return "PyAudioWPatch is not installed (pip install -r requirements.txt)"
        except Exception as exc:
            return f"could not enumerate WASAPI devices: {exc}"
        if not loopbacks:
            return "no WASAPI loopback devices found"
        names = "\n  ".join(_endpoint_name(d) for d in loopbacks)

        if self.target:
            q = str(self.target).lower()
            hits = [d for d in loopbacks if q in _endpoint_name(d).lower()]
            exact = [d for d in hits if _endpoint_name(d).lower() == q]
            if exact:
                hits = exact
            if not hits:
                return f"no output device matches {self.target!r}. Outputs:\n  {names}"
            if len(hits) > 1:
                return (f"{self.target!r} matches several outputs; be more specific:\n  "
                        + "\n  ".join(_endpoint_name(d) for d in hits))
            chosen = hits[0]
        else:
            chosen = next((d for d in loopbacks if _endpoint_name(d) == default), None)
            if chosen is None:
                return (f"no loopback for the default output {default!r}. "
                        f"Outputs:\n  {names}")
            if self.endpoint and _endpoint_name(chosen) != self.endpoint:
                print(f"[audio] default output is now {_endpoint_name(chosen)!r}; "
                      f"following it", file=sys.stderr)
        return self._adopt(chosen)

    def _adopt(self, chosen: dict) -> str | None:
        """Take over an endpoint's index, rate and channel layout.

        All of these are read afresh on every reconnect: the device may come
        back with a new index, or at a different rate if it was reconfigured.
        """
        self.endpoint = _endpoint_name(chosen)
        self._index = int(chosen["index"])
        self.native_channels = int(chosen["maxInputChannels"])
        self.native_rate = int(round(float(chosen["defaultSampleRate"])))
        if self.native_channels < 1:
            return f"{self.endpoint!r} reports no channels"
        self.channels = self._want_channels or ((1, 2) if self.native_channels >= 2 else (1, 1))
        if max(self.channels) > self.native_channels:
            return (f"--channels {self.channels[0]},{self.channels[1]} but "
                    f"{self.endpoint!r} only has {self.native_channels} channels")
        return None

    def _run(self) -> None:
        problem = self.verify()
        if problem:
            self.error = problem
            return
        while self._running:
            outcome = self._capture()
            if not self._running:
                break
            if outcome != "idle":
                # Lost or failed to open: give the device time to come back.
                self.state = "reconnecting"
                self._write_silence(RETRY_SECONDS)
            while self._running:
                problem = self._resolve()
                if problem is None:
                    break
                if self.error is None:
                    print(f"[audio] ERROR: {problem} -- retrying every "
                          f"{RETRY_SECONDS:g}s", file=sys.stderr)
                self.state = "reconnecting"
                self.error = problem
                self._write_silence(RETRY_SECONDS)

    def _capture(self) -> str:
        """Stream until stopped, lost or idle. Returns 'stopped', 'lost',
        'failed' or 'idle'. The stream is always closed on return."""
        import queue
        import time

        import pyaudiowpatch as pyaudio

        pick = [c - 1 for c in self.channels]
        nch = self.native_channels
        resampler = LinearResampler(self.native_rate, self.samplerate, CHANNELS)
        chunks: queue.SimpleQueue = queue.SimpleQueue()

        def callback(in_data, frame_count, time_info, status):
            # Keep the audio thread trivial; all conversion happens below.
            chunks.put(in_data)
            return (None, pyaudio.paContinue)

        pa = pyaudio.PyAudio()
        stream = None
        try:
            stream = pa.open(format=pyaudio.paFloat32, channels=nch, rate=self.native_rate,
                             input=True, input_device_index=self._index,
                             frames_per_buffer=512, stream_callback=callback)
            stream.start_stream()
        except Exception as exc:
            self.state = "reconnecting"
            self.error = f"could not open loopback of {self.endpoint!r}: {exc}"
            print(f"[audio] {self.error}", file=sys.stderr)
            self._close(pa, stream)
            return "failed"

        if self.error:
            print(f"[audio] reconnected to {self.endpoint!r}", file=sys.stderr)
        self.error = None
        if self.state != "live":
            self.state = "waiting"      # open, but nothing heard yet
        last_data = last_fill = time.monotonic()
        outcome = "stopped"
        while self._running:
            try:
                data = chunks.get(timeout=0.05)
            except queue.Empty:
                if not stream.is_active():
                    self.state = "reconnecting"
                    self.error = (f"lost {self.endpoint!r} (unplugged, or the "
                                  f"driver reset the device)")
                    print(f"[audio] ERROR: {self.error} -- retrying every "
                          f"{RETRY_SECONDS:g}s", file=sys.stderr)
                    outcome = "lost"
                    break
                # A loopback stream delivers nothing at all while the endpoint
                # renders nothing. Feed the clock real silence so the analyser
                # keeps running and the visuals settle instead of freezing on
                # the last frame of the track.
                now = time.monotonic()
                if now - last_fill >= 0.1:
                    self.ring.write(np.zeros((int((now - last_fill) * self.samplerate),
                                              CHANNELS), np.float32))
                    self._tap_silence(now - last_fill)
                    last_fill = now
                if now - last_data >= RETRY_SECONDS:
                    # Nothing rendered for a while: the DJ software was probably
                    # closed. Reopen in case it comes back on a fresh session.
                    self.state = "waiting"
                    outcome = "idle"
                    break
                continue
            arr = np.frombuffer(data, dtype=np.float32)
            n = len(arr) // nch
            if n == 0:
                continue
            frames = arr[: n * nch].reshape(n, nch)[:, pick]
            if self._taps:
                self._tap(np.ascontiguousarray(frames))
            self.ring.write(resampler.process(frames))
            last_data = last_fill = time.monotonic()
            self.state = "live"

        self._close(pa, stream)
        return outcome

    @staticmethod
    def _close(pa, stream) -> None:
        try:
            if stream is not None:
                stream.close()
        except Exception:
            pass
        try:
            pa.terminate()
        except Exception:
            pass

    def _write_silence(self, seconds: float) -> None:
        """Keep time moving for `seconds` (or until stopped) so the visuals
        decay to rest while there is no device to read."""
        import time
        # Paced by the clock, not by counting sleeps: sleep() overshoots, and
        # a recording's audio would fall behind real time on every outage.
        start = last = time.monotonic()
        while self._running and last - start < seconds:
            time.sleep(0.02)
            now = time.monotonic()
            self.ring.write(np.zeros((int((now - last) * self.samplerate), CHANNELS),
                                     np.float32))
            self._tap_silence(now - last)
            last = now


def make_source(kind: str = "auto", target: str | None = None, device=None,
                channels: tuple[int, int] | None = None) -> AudioSource:
    """Pick a capture backend.

    On Linux the default is the monitor of the default sink, so the visualiser
    hears exactly what the audience hears regardless of which application is
    playing -- the DJ software needs no routing changes at all. On Windows it
    is the loopback of the DJ controller's output (see WasapiLoopbackSource).
    """
    if kind == "silent":
        return SilentSource()
    if kind == "sounddevice":
        return SoundDeviceSource(device=device)
    if kind == "wasapi" or (kind == "auto" and sys.platform == "win32"):
        return WasapiLoopbackSource(device=device or target, channels=channels)
    if kind in ("auto", "pulse"):
        if sys.platform.startswith("linux") and shutil.which("parec"):
            return ParecSource(target=target)
        return SoundDeviceSource(device=device)
    raise ValueError(f"unknown audio source kind: {kind}")
