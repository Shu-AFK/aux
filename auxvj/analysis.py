"""Real-time musical feature extraction.

Runs on its own thread at a fixed hop so the onset envelope is evenly sampled
(the render loop's frame timing is far too jittery for tempo estimation).

Produces, every hop:
  * per-band spectrum, adaptively normalised so it looks right at any gain
  * macro bands (sub / bass / low-mid / mid / high-mid / high)
  * spectral-flux onset detection
  * a tempo estimate and a beat phase kept in lock by a small PLL
  * an energy ratio that reveals drops and breakdowns
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

import numpy as np

from .audio import SAMPLE_RATE, AudioSource
from .structure import Structure, StructureTracker

WINDOW = 2048
HOP = 512
N_BANDS = 40
HOP_RATE = SAMPLE_RATE / HOP           # ~93.75 analysis frames/sec
ENVELOPE_LEN = 512                     # ~5.5 s of onset history
STRUCTURE_RATE = 4.0                   # structure updates per second
STRUCTURE_SMOOTH = 0.009               # per-hop EMA, ~1.2 s time constant
MIN_BPM, MAX_BPM = 60.0, 200.0
FOLD_LO, FOLD_HI = 88.0, 176.0   # canonical tempo range (default; see parse_bpm_range)
#: (harmonic, weight) pairs for the comb score.
COMB_WEIGHTS = ((1, 1.0), (2, 0.6), (3, 0.4), (4, 0.25))

MACRO_EDGES = [
    ("sub", 20, 60),
    ("bass", 60, 160),
    ("lowmid", 160, 400),
    ("mid", 400, 1200),
    ("highmid", 1200, 4000),
    ("high", 4000, 16000),
]


@dataclass
class Features:
    """A snapshot of the music. Read by scenes; all values are 0..1 unless noted."""

    bands: np.ndarray = field(default_factory=lambda: np.zeros(N_BANDS, np.float32))
    raw_bands: np.ndarray = field(default_factory=lambda: np.zeros(N_BANDS, np.float32))
    sub: float = 0.0
    bass: float = 0.0
    lowmid: float = 0.0
    mid: float = 0.0
    highmid: float = 0.0
    high: float = 0.0
    rms: float = 0.0
    peak: float = 0.0
    flux: float = 0.0
    onset: bool = False
    onset_strength: float = 0.0
    bpm: float = 0.0
    bpm_confidence: float = 0.0
    beat_phase: float = 0.0      # 0..1 within the current beat
    bar_phase: float = 0.0       # 0..1 within a 4-beat bar
    phrase_phase: float = 0.0    # 0..1 within a 16-beat phrase
    beat_count: int = 0
    beat_pulse: float = 0.0      # 1.0 at a beat, decaying to 0
    energy: float = 0.0          # short-window energy
    energy_ratio: float = 1.0    # short/long -- >1 building, <1 breakdown
    centroid: float = 0.0       # spectral centre of mass, 0..1 (brightness)
    silent: bool = True
    # --- musical structure (see structure.py) ---
    section: str = "intro"      # intro | break | build | drop | groove
    tension: float = 0.0        # 0..1, how wound up the track is
    drop_event: bool = False    # True on the single frame a drop lands
    build_time: float = 0.0     # seconds into the current buildup
    since_drop: float = 999.0
    waveform: np.ndarray = field(default_factory=lambda: np.zeros(512, np.float32))
    stereo: np.ndarray = field(default_factory=lambda: np.zeros((512, 2), np.float32))

    def band(self, name: str) -> float:
        return float(getattr(self, name, 0.0))


def parse_bpm_range(spec) -> tuple[float, float]:
    """'95-190' or [95, 190] -> (95.0, 190.0), validated.

    Tempo is only known up to an octave: the onset envelope of a 187 BPM
    track also scores well at 93.5. The analyser settles this by folding every
    estimate into one octave, [LO, HI), so the range decides which reading of
    a track wins -- 88-176 shows 187 as 93.5, 95-190 shows it as 187.

    That only works if the range is one octave wide. With HI < 2*LO, tempos
    between HI and 2*LO have no octave inside the range and the fold leaves
    them stranded outside it, flickering between readings. With HI > 2*LO,
    tempos between LO and HI/2 fit twice and the half/double ambiguity the
    fold exists to settle comes back. Both are rejected; a few percent of
    slack is allowed so round numbers like 85-170 or 95-190 work.
    """
    if isinstance(spec, (list, tuple)):
        parts = list(spec)
    else:
        parts = str(spec).replace(" ", "").split("-")
    try:
        lo, hi = (float(p) for p in parts)
    except (TypeError, ValueError):
        raise ValueError(f"tempo range must look like 88-176, got {spec!r}")
    if not 30.0 <= lo < hi <= 300.0:
        raise ValueError(f"tempo range {lo:g}-{hi:g} must satisfy 30 <= LO < HI <= 300")
    ratio = hi / lo
    if not 1.95 <= ratio <= 2.05:
        raise ValueError(
            f"tempo range {lo:g}-{hi:g} must span one octave (HI = 2 x LO, e.g. "
            f"{lo:g}-{2 * lo:g}). "
            + ("Narrower ranges leave tempos with no octave inside them."
               if ratio < 1.95 else
               "Wider ranges bring back half/double-time confusion."))
    return lo, hi


def _log_edges(n: int, lo: float, hi: float, sr: int, nfft: int) -> list[tuple[int, int]]:
    freqs = np.logspace(np.log10(lo), np.log10(hi), n + 1)
    bins = np.round(freqs / (sr / nfft)).astype(int)
    bins = np.clip(bins, 1, nfft // 2)
    out = []
    for i in range(n):
        a, b = int(bins[i]), int(max(bins[i] + 1, bins[i + 1]))
        out.append((a, b))
    return out


class Analyzer:
    def __init__(self, source: AudioSource, sensitivity: float = 1.0,
                 bpm_range: tuple[float, float] = (FOLD_LO, FOLD_HI)):
        self.source = source
        self.sensitivity = sensitivity
        self.fold_lo, self.fold_hi = bpm_range
        self.features = Features()
        self._lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None

        self._window = np.hanning(WINDOW).astype(np.float32)
        self._band_bins = _log_edges(N_BANDS, 30.0, 16000.0, SAMPLE_RATE, WINDOW)
        self._macro_bins = [
            (name, *_log_edges(1, lo, hi, SAMPLE_RATE, WINDOW)[0])
            for name, lo, hi in MACRO_EDGES
        ]

        # Adaptive floor and ceiling per band. Normalising a log-magnitude by a
        # ratio compresses everything to ~1.0; tracking the observed range and
        # rescaling into it is what actually yields usable 0..1 dynamics.
        self._floor_rise = 0.00015
        self._min_span = 0.80
        self._ceil_decay = 0.9993
        self._ceil = np.zeros(N_BANDS, np.float32)
        self._floor = np.full(N_BANDS, 10.0, np.float32)
        self._macro_ceil = {n: 0.0 for n, _, _ in self._macro_bins}
        self._macro_floor = {n: 10.0 for n, _, _ in self._macro_bins}
        self._rms_ceil = 1e-4
        self._prev_mag = np.zeros(WINDOW // 2 + 1, np.float32)
        self._env = np.zeros(ENVELOPE_LEN, np.float32)      # onset envelope history
        self._env_pos = 0

        self._cursor = 0            # absolute frame index we've analysed up to
        self._bpm = 0.0
        self._bpm_conf = 0.0
        self._period = 0.0          # beat period, seconds
        self._next_beat = 0.0       # monotonic time of next expected beat
        self._beat_count = 0
        self._last_beat_time = 0.0
        self._last_onset_time = 0.0
        self._energy_short = 0.0
        self._energy_long = 0.0
        self._since_tempo = 0
        self._bpm_votes: list[float] = []
        self._comb_weights = COMB_WEIGHTS
        # Structure works on heavily smoothed features. Feeding it per-hop
        # values makes it alias against the kick: instantaneous energy swings
        # from peak to near-zero between beats, so a 4 Hz sampler reads a drop
        # as an intro every other frame.
        self._s_energy = 0.0
        self._s_bass = 0.0
        self._s_high = 0.0
        self._s_cent = 0.0
        self.structure = StructureTracker(rate=STRUCTURE_RATE)
        self._struct = Structure()
        self._since_struct = 0
        self._struct_every = max(1, int(round(HOP_RATE / STRUCTURE_RATE)))

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread:
            self._thread.join(timeout=1.0)

    def get(self) -> Features:
        with self._lock:
            return self.features

    # -- main loop -------------------------------------------------------
    def _run(self) -> None:
        ring = self.source.ring
        while self._running and ring.total < WINDOW:
            time.sleep(0.005)
        self._cursor = ring.total
        while self._running:
            target = self._cursor + HOP
            if ring.total < target:
                time.sleep(0.002)
                continue
            # If we've fallen far behind (stall, scheduling hiccup), skip ahead.
            if ring.total - target > ring.capacity // 2:
                target = ring.total
            block = ring.read_ending_at(target, WINDOW)
            self._cursor = target
            if block is None:
                continue
            try:
                self._process(block)
            except Exception:
                # A visualiser must never die mid-set because of one bad frame.
                continue

    # -- per-hop analysis ------------------------------------------------
    def _process(self, block: np.ndarray) -> None:
        now = time.monotonic()
        mono = block.mean(axis=1)
        rms = float(np.sqrt(np.mean(mono * mono)))
        peak = float(np.max(np.abs(mono))) if mono.size else 0.0

        spec = np.abs(np.fft.rfft(mono * self._window)).astype(np.float32)
        mag = np.log1p(spec * 32.0)

        flux = float(np.sum(np.maximum(0.0, mag - self._prev_mag)))
        self._prev_mag = mag

        raw = np.array([mag[a:b].mean() for a, b in self._band_bins], np.float32)
        # Ceiling snaps up and decays slowly; floor creeps up and drops instantly.
        self._ceil = np.maximum(raw, self._ceil * self._ceil_decay)
        self._floor = np.minimum(raw, self._floor + self._floor_rise)
        # Never let the floor climb into the signal, or a steady band fades to 0.
        np.minimum(self._floor, self._ceil - self._min_span, out=self._floor)
        # ...but never below zero either. The clamp above drives the floor
        # negative while the ceiling is still near zero, which makes true
        # silence normalise to full scale -- the visuals would blast between
        # tracks with nothing playing.
        np.maximum(self._floor, 0.0, out=self._floor)
        span = np.maximum(self._ceil - self._floor, self._min_span)
        bands = np.clip((raw - self._floor) / span * self.sensitivity, 0.0, 1.0)

        # Linear band energies for structure detection. Log magnitudes compress
        # ratios so hard that a kick dropping out only moves the value ~20%,
        # which is not enough to tell a breakdown from a groove; in linear
        # energy the same event is a factor of ten.
        macro_lin = {
            name: float(np.sqrt(float((spec[a:b] ** 2).mean())))
            for name, a, b in self._macro_bins
        }
        lin_bands = np.array(
            [np.sqrt(float((spec[a:b] ** 2).mean())) for a, b in self._band_bins],
            np.float32,
        )

        macro = {}
        for name, a, b in self._macro_bins:
            v = float(mag[a:b].mean())
            self._macro_ceil[name] = max(v, self._macro_ceil[name] * self._ceil_decay)
            self._macro_floor[name] = max(0.0, min(
                v, self._macro_floor[name] + self._floor_rise,
                self._macro_ceil[name] - self._min_span))
            sp = max(self._macro_ceil[name] - self._macro_floor[name], self._min_span)
            macro[name] = float(np.clip((v - self._macro_floor[name]) / sp * self.sensitivity, 0.0, 1.0))

        # Level is normalised the same way so it means something at any gain.
        self._rms_ceil = max(rms, self._rms_ceil * 0.9995, 1e-4)
        rms_n = float(np.clip(rms / self._rms_ceil, 0.0, 1.0))

        # True spectral centroid over the linear band energies.
        w = float(lin_bands.sum())
        centroid = (float((np.arange(N_BANDS, dtype=np.float32) * lin_bands).sum())
                    / w / (N_BANDS - 1)) if w > 1e-9 else 0.0

        self._s_energy += (rms - self._s_energy) * STRUCTURE_SMOOTH
        self._s_bass += (macro_lin["bass"] - self._s_bass) * STRUCTURE_SMOOTH
        self._s_high += (macro_lin["high"] - self._s_high) * STRUCTURE_SMOOTH
        self._s_cent += (centroid - self._s_cent) * STRUCTURE_SMOOTH

        self._since_struct += 1
        if self._since_struct >= self._struct_every:
            self._struct = self.structure.update(
                self._since_struct / HOP_RATE,
                self._s_energy, self._s_bass, self._s_high, self._s_cent,
            )
            self._since_struct = 0
        elif self._struct.drop_event:
            # The event is a single-update pulse; don't repeat it on every hop.
            self._struct.drop_event = False

        onset, strength = self._detect_onset(flux, now)
        self._track_tempo(now, onset, strength)

        energy = rms
        self._energy_short += (energy - self._energy_short) * 0.25
        self._energy_long += (energy - self._energy_long) * 0.006
        ratio = self._energy_short / max(self._energy_long, 1e-5)

        beat_phase, bar_phase, phrase_phase, pulse = self._phase(now)

        wf = mono[-512:] if mono.size >= 512 else np.zeros(512, np.float32)
        st = block[-512:] if len(block) >= 512 else np.zeros((512, 2), np.float32)

        f = Features(
            bands=bands, raw_bands=raw,
            sub=macro["sub"], bass=macro["bass"], lowmid=macro["lowmid"],
            mid=macro["mid"], highmid=macro["highmid"], high=macro["high"],
            rms=rms_n, peak=min(1.0, peak),
            flux=flux, onset=onset, onset_strength=strength,
            bpm=self._bpm, bpm_confidence=self._bpm_conf,
            beat_phase=beat_phase, bar_phase=bar_phase, phrase_phase=phrase_phase,
            beat_count=self._beat_count, beat_pulse=pulse,
            energy=float(np.clip(self._energy_short / max(self._rms_ceil, 1e-5), 0.0, 1.0)),
            energy_ratio=float(ratio), centroid=centroid, silent=rms < 1e-4,
            section=self._struct.section, tension=self._struct.tension,
            drop_event=self._struct.drop_event, build_time=self._struct.build_time,
            since_drop=self._struct.since_drop,
            waveform=wf.copy(), stereo=st.copy(),
        )
        with self._lock:
            self.features = f

    # -- onsets ----------------------------------------------------------
    def _detect_onset(self, flux: float, now: float) -> tuple[bool, float]:
        self._env[self._env_pos] = flux
        self._env_pos = (self._env_pos + 1) % ENVELOPE_LEN

        recent = np.concatenate(
            (self._env[self._env_pos:], self._env[: self._env_pos])
        )[-64:]
        med = float(np.median(recent))
        mad = float(np.median(np.abs(recent - med))) + 1e-6
        thresh = med + 2.2 * mad

        strength = float(np.clip((flux - med) / (thresh - med + 1e-6), 0.0, 3.0) / 3.0)
        is_onset = flux > thresh and (now - self._last_onset_time) > 0.09
        if is_onset:
            self._last_onset_time = now
        return is_onset, strength

    # -- tempo -----------------------------------------------------------
    def _track_tempo(self, now: float, onset: bool, strength: float) -> None:
        self._since_tempo += 1
        if self._since_tempo >= 32:  # re-estimate ~3x/second
            self._since_tempo = 0
            self._estimate_bpm()

        if self._period <= 0.0:
            return
        # Free-run the beat clock, then PLL-correct toward strong onsets.
        if self._next_beat == 0.0:
            self._next_beat = now + self._period
        while now >= self._next_beat:
            self._beat_count += 1
            self._last_beat_time = self._next_beat
            self._next_beat += self._period

        if onset and strength > 0.35:
            err = self._next_beat - now
            if err > self._period / 2:
                err -= self._period
            # err<0: onset arrived after the beat -> beat clock is early.
            self._next_beat -= err * 0.12

    def _fold(self, bpm: np.ndarray) -> np.ndarray:
        """Collapse octave errors into one canonical range.

        128 house, 140 techno and 174 dnb all survive this unchanged; only
        genuine half/double-time readings get folded onto their partner.
        """
        out = np.asarray(bpm, np.float64).copy()
        for _ in range(4):
            out = np.where(out < self.fold_lo, out * 2.0, out)
            out = np.where(out >= self.fold_hi, out / 2.0, out)
        return out

    def _estimate_bpm(self) -> None:
        env = np.concatenate((self._env[self._env_pos:], self._env[: self._env_pos]))
        if float(np.max(env)) <= 0.0:
            return
        x = env - env.mean()
        n = len(x)
        ac = np.correlate(x, x, mode="full")[n - 1:]
        if ac[0] <= 0:
            return
        ac = ac / ac[0]

        # Evaluate a fine grid of *fractional* beat periods. Sampling the
        # autocorrelation only at integer lags silently misses the harmonics of
        # any tempo whose period isn't a whole number of hops -- a 174 BPM beat
        # sits at lag 32.3, so its harmonics land at 64.6/96.9/129.2 and integer
        # lookups read the troughs beside them.
        bpm_grid = np.linspace(MIN_BPM, MAX_BPM, 320)
        periods = 60.0 * HOP_RATE / bpm_grid
        lag_axis = np.arange(len(ac), dtype=np.float64)

        # Comb score: a real beat period lines up with its own multiples.
        score = np.zeros(len(periods), np.float64)
        for k, w in self._comb_weights:
            pos = periods * k
            ok = pos < len(ac) - 1
            score[ok] += w * np.interp(pos[ok], lag_axis, ac)

        # No tempo prior. Weighting toward "typical club BPM" was measurably
        # worse across the tempo battery -- it dragged 174 down to 139 and made
        # 100 unstable. Octave folding already resolves the half/double
        # ambiguity a prior is usually brought in to settle.
        folded = self._fold(bpm_grid)
        total = score

        best = int(np.argmax(total))
        if total[best] <= 0.0:
            self._bpm_conf *= 0.9
            return
        bpm = float(folded[best])

        self._bpm_votes.append(bpm)
        if len(self._bpm_votes) > 12:
            self._bpm_votes.pop(0)
        if len(self._bpm_votes) < 5:
            return

        votes = np.array(self._bpm_votes, np.float64)
        med = float(np.median(votes))
        spread = float(np.median(np.abs(votes - med)))
        # Only trust a tempo the estimator has agreed with itself about.
        if spread > 4.0:
            self._bpm_conf *= 0.92
            return

        self._bpm_conf = float(np.clip(1.0 - spread / 4.0, 0.0, 1.0))
        if self._bpm <= 0.0 or abs(med - self._bpm) > 12.0:
            self._bpm = med                      # new track -- jump straight there
        else:
            self._bpm = self._bpm * 0.8 + med * 0.2
        self._period = 60.0 / self._bpm

    def _phase(self, now: float) -> tuple[float, float, float, float]:
        if self._period <= 0.0:
            return 0.0, 0.0, 0.0, 0.0
        since = now - self._last_beat_time
        bp = float(np.clip(since / self._period, 0.0, 1.0))
        bar = ((self._beat_count % 4) + bp) / 4.0
        phrase = ((self._beat_count % 16) + bp) / 16.0
        pulse = float(max(0.0, 1.0 - since / (self._period * 0.5)) ** 2)
        return bp, bar, phrase, pulse
