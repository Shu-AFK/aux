"""Musical structure detection -- the "vibe" of the moment.

Classifies what the track is doing right now into one of five sections, and
emits a 0..1 `tension` that says how wound-up things are. Visuals key off this
so a breakdown looks like a breakdown and a drop actually lands.

The heuristics are the ones that hold for four-to-the-floor club music:

  break   the kick drops out and the energy sags -- pads and vocals carry it
  build   energy and brightness climb together over several bars (risers,
          snare rolls), usually with the kick thinned out or gone
  drop    energy and the kick slam back after a build or a break
  groove  the steady state: kick present, energy near its running normal
  intro   almost nothing playing

Nothing here trusts a single frame. Everything is measured against a running
median of the last ~45 s, so it adapts to the record rather than to absolute
levels, and section changes need to persist before they are believed.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import numpy as np

SECTIONS = ("intro", "break", "build", "drop", "groove")

#: How long a drop is treated as a drop before settling back into the groove.
DROP_HOLD = 5.0
#: Minimum gap between drops, so one drop isn't detected several times.
DROP_COOLDOWN = 8.0
#: Consecutive agreeing updates before a section change is believed.
HYSTERESIS = 3


@dataclass
class Structure:
    section: str = "intro"
    tension: float = 0.0        # 0..1, how wound up the track is
    energy_rel: float = 1.0     # current energy vs. its running median
    slope: float = 0.0          # energy change per second
    kick: bool = False          # is there a kick right now
    drop_event: bool = False    # True for a single update, on the drop itself
    build_time: float = 0.0     # seconds spent in the current build
    since_drop: float = 999.0
    # --- decision variables, exposed for the HUD and for tuning ---
    bass_rel: float = 1.0       # bass vs. its running median
    step: float = 1.0           # energy now vs. 2-3.5 s ago
    brightening: bool = False


class StructureTracker:
    """Consumes macro features at a fixed rate and reports the current section."""

    def __init__(self, rate: float = 4.0):
        self.rate = rate
        self.state = Structure()
        n_long = int(45 * rate)
        self._e = deque(maxlen=n_long)      # energy history
        self._b = deque(maxlen=n_long)      # bass history
        self._h = deque(maxlen=int(10 * rate))
        self._c = deque(maxlen=int(10 * rate))
        self._t = 0.0
        self._last_drop = -999.0
        self._build_start: float | None = None
        self._cand = "intro"
        self._cand_n = 0
        self._tension = 0.0

    def _mean_tail(self, dq_or_secs, seconds: float | None = None) -> float:
        dq, secs = (dq_or_secs, seconds) if seconds is not None else (self._e, dq_or_secs)
        n = max(1, int(secs * self.rate))
        if not dq:
            return 0.0
        return float(np.mean(list(dq)[-n:]))

    def _window_mean(self, t0: float, t1: float, dq: deque | None = None) -> float:
        """Mean of the window from t0..t1 seconds ago."""
        dq = self._e if dq is None else dq
        vals = list(dq)
        a = max(0, len(vals) - int(t1 * self.rate))
        b = max(a + 1, len(vals) - int(t0 * self.rate))
        return float(np.mean(vals[a:b])) if vals[a:b] else 0.0

    def update(self, dt: float, energy: float, bass: float, high: float,
               centroid: float) -> Structure:
        """Feed *raw*, un-normalised features.

        The adaptive band normaliser used for the visuals deliberately erases
        long-term level differences -- that is what makes the bars look good at
        any gain. Structure detection needs exactly the information it removes,
        so everything here is measured against this tracker's own 45 s running
        medians instead, which keeps it scale-free without going level-blind.
        """
        self._t += dt
        self._e.append(energy)
        self._b.append(bass)
        self._h.append(high)
        self._c.append(centroid)

        st = self.state
        st.drop_event = False
        if len(self._e) < int(5 * self.rate):
            return st                     # still warming up

        e_med = max(float(np.median(self._e)), 1e-4)
        b_med = max(float(np.median(self._b)), 1e-4)
        e_now = self._mean_tail(self._e, 0.75) / e_med
        b_rel = self._mean_tail(self._b, 0.75) / b_med

        # Step detector: compare now against 2-3.5 s ago. A section change is a
        # step; a buildup is a ramp. Over the same window a ramp moves far less.
        e_prev = self._window_mean(2.0, 3.5) / e_med
        step = e_now / max(e_prev, 1e-3)

        # Slope over the last 5 s, in units of the running median per second.
        n5 = max(2, int(5 * self.rate))
        tail = np.array(list(self._e)[-n5:], np.float64) / e_med
        half = len(tail) // 2
        slope = 0.0
        if half >= 1:
            slope = (float(tail[half:].mean()) - float(tail[:half].mean())) \
                / max(len(tail) / (2 * self.rate), 1e-3)

        # Brightness climbing gives away a riser or a snare roll.
        c_now = self._mean_tail(self._c, 1.5)
        c_before = self._window_mean(3.0, 7.0, self._c)
        h_now = self._mean_tail(self._h, 1.5)
        h_before = self._window_mean(3.0, 7.0, self._h)
        brightening = (c_now - c_before) > 0.01 or (h_now - h_before) > 0.04 * max(h_before, 1e-3)

        kick = b_rel > 0.62
        prev = st.section
        since_drop = self._t - self._last_drop

        # --- drop: a step up in energy with the kick back, after a build or
        #     break. The step test is what separates it from the ramp of the
        #     buildup itself, which otherwise reads as a drop several bars early.
        drop = (prev in ("build", "break")
                and kick
                and step > 1.18
                and e_now > 0.95
                and since_drop > DROP_COOLDOWN)
        if drop:
            self._last_drop = self._t
            since_drop = 0.0

        if drop:
            cand = "drop"
        elif prev == "drop" and since_drop < DROP_HOLD:
            cand = "drop"
        elif e_now < 0.35:
            cand = "intro"
        elif not kick and e_now < 0.95:
            cand = "break"
        elif slope > 0.03 and (brightening or not kick) and e_now > 0.5:
            cand = "build"
        else:
            cand = "groove"

        # --- hysteresis, except for a drop which must land immediately ------
        if cand == self._cand:
            self._cand_n += 1
        else:
            self._cand, self._cand_n = cand, 1
        if cand == "drop" or self._cand_n >= HYSTERESIS:
            if cand != st.section:
                if cand == "build":
                    self._build_start = self._t
                elif st.section == "build":
                    self._build_start = None
            st.section = cand

        build_time = (self._t - self._build_start) if self._build_start else 0.0

        # --- tension --------------------------------------------------------
        if st.section == "build":
            target = 0.35 + 0.65 * min(1.0, build_time / 16.0)
        elif st.section == "drop":
            target = 1.0 - 0.35 * min(1.0, since_drop / DROP_HOLD)
        elif st.section == "break":
            target = 0.15
        elif st.section == "intro":
            target = 0.05
        else:
            target = 0.45 + 0.30 * float(np.clip(e_now - 1.0, 0.0, 1.0))
        # A drop should snap; everything else eases.
        k = 0.6 if st.section == "drop" else min(1.0, 2.5 * dt)
        self._tension += (target - self._tension) * k

        st.tension = float(np.clip(self._tension, 0.0, 1.0))
        st.energy_rel = float(e_now)
        st.slope = float(slope)
        st.kick = bool(kick)
        st.bass_rel = float(b_rel)
        st.step = float(step)
        st.brightening = bool(brightening)
        st.drop_event = bool(drop)
        st.build_time = float(build_time)
        st.since_drop = float(since_drop)
        return st
