"""WasapiLoopbackSource must reattach by itself, on any platform's test run.

A fake PyAudioWPatch stands in for the hardware, so this runs without
Windows or a controller. It acts out the two things that happen mid-set:
the DJ software closes and reopens (the endpoint stays, audio stops), and
the controller is unplugged and plugged back in (the stream dies and the
device comes back under a new index).

Run with pytest, or directly:  python tests/test_wasapi_reconnect.py
"""

from __future__ import annotations

import os
import sys
import threading
import time
import types

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auxvj import audio

S3 = "Line (Traktor Kontrol S3)"
SPEAKERS = "Speakers (Realtek(R) Audio)"


class World:
    """What the fake Windows audio stack currently looks like."""

    def __init__(self):
        self.s3_index: int | None = 5      # None = unplugged
        self.rendering = True              # is Traktor playing into the S3?
        self.default = SPEAKERS            # Windows' default output
        self.streams: list = []

    def loopbacks(self) -> list[dict]:
        out = [{"index": 3, "name": SPEAKERS + " [Loopback]", "maxInputChannels": 2,
                "defaultSampleRate": 48000.0, "isLoopbackDevice": True}]
        if self.s3_index is not None:
            out.append({"index": self.s3_index, "name": S3 + " [Loopback]",
                        "maxInputChannels": 4, "defaultSampleRate": 44100.0,
                        "isLoopbackDevice": True})
        return out


def fake_module(world: World) -> types.ModuleType:
    mod = types.ModuleType("pyaudiowpatch")
    mod.paWASAPI, mod.paFloat32, mod.paContinue = 13, 1, 0

    class Stream:
        def __init__(self, index, channels, callback):
            self.index, self.channels, self.cb = index, channels, callback
            self.open = True
            self.dead = False

        def start_stream(self):
            def pump():
                block = np.full((441, self.channels), 0.25, np.float32).tobytes()
                while self.open:
                    if self.index not in [d["index"] for d in world.loopbacks()]:
                        self.dead = True           # device vanished under us
                        return
                    if world.rendering and self.index == world.s3_index:
                        self.cb(block, 441, None, 0)
                    time.sleep(0.01)
            threading.Thread(target=pump, daemon=True).start()

        def is_active(self):
            return self.open and not self.dead

        def close(self):
            self.open = False

    class PyAudio:
        def get_host_api_info_by_type(self, kind):
            return {"index": 0, "defaultOutputDevice": 1}

        def get_device_info_by_index(self, i):
            return {"index": 1, "name": world.default}

        def get_loopback_device_info_generator(self):
            yield from world.loopbacks()

        def open(self, *, channels, input_device_index, stream_callback, **kw):
            if input_device_index not in [d["index"] for d in world.loopbacks()]:
                raise OSError("Invalid device")
            s = Stream(input_device_index, channels, stream_callback)
            world.streams.append(s)
            return s

        def terminate(self):
            pass

    mod.PyAudio = PyAudio
    return mod


def wait_for(pred, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


class fake_audio:
    """Install the fake PyAudioWPatch (and a short retry) for one test."""

    def __init__(self, world: World):
        self.world = world

    def __enter__(self):
        self.saved = sys.modules.get("pyaudiowpatch"), audio.RETRY_SECONDS
        sys.modules["pyaudiowpatch"] = fake_module(self.world)
        audio.RETRY_SECONDS = 0.3

    def __exit__(self, *exc):
        mod, audio.RETRY_SECONDS = self.saved
        if mod is None:
            sys.modules.pop("pyaudiowpatch", None)
        else:
            sys.modules["pyaudiowpatch"] = mod


def test_reconnects():
    world = World()
    with fake_audio(world):
        src = audio.WasapiLoopbackSource(device="Kontrol S3")
        try:
            assert src.verify() is None
            assert src.endpoint == S3
            src.start()
            assert wait_for(lambda: src.state == "live"), src.state

            # Traktor closes: the endpoint stays, audio stops, time keeps moving.
            world.rendering = False
            assert wait_for(lambda: src.state == "waiting"), src.state
            before = src.ring.total
            time.sleep(0.5)
            assert src.ring.total > before, "silence must keep the analyser running"
            assert src.error is None
            world.rendering = True
            assert wait_for(lambda: src.state == "live"), src.state

            # S3 unplugged: error and reconnecting; replugged at a new index.
            world.s3_index = None
            assert wait_for(lambda: src.state == "reconnecting" and src.error), src.state
            time.sleep(0.8)                      # a few failed lookups
            assert src.state == "reconnecting"
            world.s3_index = 9
            assert wait_for(lambda: src.state == "live" and src.error is None),                 (src.state, src.error)
            assert src._index == 9 and src.endpoint == S3
            assert np.allclose(src.ring.latest(100), 0.25), "channels 1/2 of the new stream"
        finally:
            src.stop()


def test_default_output_without_device():
    """No name given: Windows' default output, like the Linux default sink."""
    world = World()
    with fake_audio(world):
        src = audio.WasapiLoopbackSource()
        assert src.verify() is None
        assert src.endpoint == SPEAKERS and src.error is None
        world.default = S3
        src2 = audio.WasapiLoopbackSource()
        assert src2.verify() is None
        assert src2.endpoint == S3 and src2.channels == (1, 2)


def test_default_output_is_followed_on_reconnect():
    world = World()
    with fake_audio(world):
        src = audio.WasapiLoopbackSource()
        try:
            assert src.verify() is None and src.endpoint == SPEAKERS
            src.start()                          # the fake speakers deliver nothing
            world.default = S3                   # the DJ switches the default output
            assert wait_for(lambda: src.endpoint == S3 and src.state == "live"), src.endpoint
        finally:
            src.stop()


def test_only_outputs_are_ever_chosen():
    """A name that only matches an input (the mic) is an error, never a stream."""
    world = World()
    with fake_audio(world):
        src = audio.WasapiLoopbackSource(device="Microphone")
        problem = src.verify()
        assert problem and "no output device matches" in problem, problem


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok    {name}")
            except AssertionError as exc:
                failed += 1
                print(f"FAIL  {name}: {exc}")
    sys.exit(1 if failed else 0)
