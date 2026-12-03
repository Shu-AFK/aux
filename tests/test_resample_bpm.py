"""Tempo must survive the sample-rate conversion in front of the analyser.

A Windows endpoint in WASAPI shared mode delivers its own mix rate, typically
44.1 kHz on a DJ controller, while the analyser counts time in hops of a
48 kHz stream. If the conversion were missing or drifted, a 128 BPM track
would read ~139 BPM with no error anywhere. This test plays a synthetic
128 BPM kick through LinearResampler in small, irregular blocks (as WASAPI
delivers them) and checks the tempo the real Analyzer reports.

The analyser's clock is replaced by one that advances with the audio, so the
test runs faster than real time and is deterministic.

Run with pytest, or directly:  python tests/test_resample_bpm.py
"""

from __future__ import annotations

import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from auxvj import analysis
from auxvj.audio import SAMPLE_RATE, AudioSource, LinearResampler

BPM = 128.0
SECONDS = 30.0


def click_track(rate: int, bpm: float = BPM, seconds: float = SECONDS) -> np.ndarray:
    """Stereo four-on-the-floor kick: a decaying 55 Hz thump plus a click."""
    n = int(rate * seconds)
    out = np.zeros(n, np.float32)
    rng = np.random.default_rng(1)
    hit_len = int(0.12 * rate)
    t = np.arange(hit_len) / rate
    hit = (np.sin(2 * np.pi * 55 * t) * np.exp(-t * 30)
           + 0.3 * rng.standard_normal(hit_len) * np.exp(-t * 300)).astype(np.float32)
    period = 60.0 / bpm
    k = 0
    while True:
        start = int(round(k * period * rate))
        if start >= n:
            break
        end = min(n, start + hit_len)
        out[start:end] += hit[: end - start]
        k += 1
    out *= 0.5
    return np.stack((out, out), axis=1)


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


def detected_bpm(native: np.ndarray, native_rate: int, resample: bool = True,
                 bpm_range: tuple[float, float] = (analysis.FOLD_LO, analysis.FOLD_HI)) -> float:
    """Feed audio through the resampler and the Analyzer, hop by hop."""
    source = AudioSource(seconds=SECONDS + 2)
    rs = LinearResampler(native_rate, SAMPLE_RATE, 2)
    rng = np.random.default_rng(2)
    pos = 0
    while pos < len(native):
        n = int(rng.integers(300, 1200))          # WASAPI buffers vary in size
        block = native[pos:pos + n]
        source.ring.write(rs.process(block) if resample else block)
        pos += n

    clock = _Clock()
    real_time = analysis.time
    analysis.time = clock                         # module-level `time` used by _process
    try:
        an = analysis.Analyzer(source, bpm_range=bpm_range)
        ring = source.ring
        end = analysis.WINDOW
        while end <= ring.total:
            block = ring.read_ending_at(end, analysis.WINDOW)
            clock.now += analysis.HOP / SAMPLE_RATE
            an._process(block)
            end += analysis.HOP
    finally:
        analysis.time = real_time
    return an.get().bpm


def test_bpm_44100():
    bpm = detected_bpm(click_track(44100), 44100)
    assert abs(bpm - BPM) <= 0.5, bpm


def test_bpm_48000():
    bpm = detected_bpm(click_track(48000), 48000)
    assert abs(bpm - BPM) <= 0.5, bpm


def test_without_resampling_tempo_is_wrong():
    """Guard that the test can fail: 44.1 kHz read as 48 kHz is ~8.8% fast."""
    bpm = detected_bpm(click_track(44100), 44100, resample=False)
    assert abs(bpm - BPM * SAMPLE_RATE / 44100) < 2.0, bpm


def test_bpm_range_selects_the_octave():
    """187 BPM folds to 93.5 in the default range and stays 187 in 95-190."""
    track = click_track(44100, bpm=187.0)
    assert abs(detected_bpm(track, 44100) - 93.5) <= 0.5
    bpm = detected_bpm(track, 44100, bpm_range=analysis.parse_bpm_range("95-190"))
    assert abs(bpm - 187.0) <= 0.5, bpm


def test_parse_bpm_range():
    assert analysis.parse_bpm_range("95-190") == (95.0, 190.0)
    assert analysis.parse_bpm_range([85, 170]) == (85.0, 170.0)
    for bad in ("100-150", "60-200", "190-95", "fast", "10-20"):
        try:
            analysis.parse_bpm_range(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def test_resampler_is_block_size_independent():
    x = np.random.default_rng(3).standard_normal((44100, 2)).astype(np.float32)
    whole = LinearResampler(44100, 48000, 2).process(x)
    rs = LinearResampler(44100, 48000, 2)
    parts = np.concatenate([rs.process(x[i:i + 441]) for i in range(0, len(x), 441)])
    assert np.array_equal(whole, parts)
    assert abs(len(whole) - 48000) <= 1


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
