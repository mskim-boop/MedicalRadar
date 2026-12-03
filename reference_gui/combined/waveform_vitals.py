"""Window-only respiration and independent local cardiac phase estimation."""

from collections import deque
from dataclasses import dataclass, replace
from statistics import median

import numpy as np
from scipy import signal

from live_vmd import phase_candidates
from tracking import RANGE_STEP, VitalPhase


FS = 10
WINDOW = 400
STEP = 2 * FS
ACQUIRE = 4 * FS
HOLD = 2 * FS
MAX_GAP = 2
MAX_FILLED = 8
RMS_MIN = .01
BREATH_TOL = .04
HEART_TOL = .08
HEART_RMS_MIN = .003
HARMONIC_TOL = .05
BREATH_BAND = (.10, .60)
HEART_BAND = (.90, 2.00)
BREATH_FILTER = signal.butter(2, BREATH_BAND, fs=FS, btype="bandpass", output="sos")
HEART_FILTER = signal.butter(2, HEART_BAND, fs=FS, btype="bandpass", output="sos")


@dataclass(frozen=True)
class PathPeak:
    distance: float
    channel: int
    hz: float
    strength: float
    phase: np.ndarray


@dataclass(frozen=True)
class Wave:
    rate: float
    distance: float
    channels: int
    samples: np.ndarray


@dataclass(frozen=True)
class Reading:
    frames: int = 0
    state: str = "warming"
    breath: Wave | None = None
    heart: Wave | None = None
    breath_held: bool = False
    heart_held: bool = False
    heart_candidate: Wave | None = None


def groups(peaks, tolerance):
    """Agree within one range bin and one frequency interval, once per channel."""
    for spatial_seed in peaks:
        local = [p for p in peaks if spatial_seed.distance <= p.distance <= spatial_seed.distance + RANGE_STEP + 1e-8]
        for frequency_seed in local:
            best = {}
            for peak in local:
                if frequency_seed.hz <= peak.hz <= frequency_seed.hz + tolerance:
                    if peak.channel not in best or peak.strength > best[peak.channel].strength:
                        best[peak.channel] = peak
            if len(best) >= 2:
                yield tuple(best.values())


def strongest_group(peaks, tolerance, previous=None):
    def score(group):
        return (similar(previous, signature(group), tolerance),
                len(group), median(p.strength for p in group))
    return max(groups(peaks, tolerance), key=score, default=())


def breathing_paths(paths):
    peaks = []
    for distance, channel, phase in paths:
        filtered = signal.sosfiltfilt(BREATH_FILTER, signal.detrend(phase))
        rms = float(np.std(filtered[2*FS:-FS]))
        if rms < RMS_MIN:
            continue
        _, rr, _ = phase_candidates(phase, fs=FS)
        if rr is not None:
            peaks.append(PathPeak(distance, channel, rr, rms, phase))
    return peaks


def is_harmonic(hz, breath):
    return any(abs(hz - n * breath) < HARMONIC_TOL for n in range(2, 9))


def cardiac_paths(paths, breath):
    peaks = []
    for distance, channel, phase in paths:
        filtered = signal.sosfiltfilt(HEART_FILTER, signal.detrend(phase))
        core = filtered[2*FS:-FS]
        if np.std(core) < HEART_RMS_MIN:
            continue
        f, power = signal.periodogram(core, fs=FS, window="hann", nfft=4096, scaling="spectrum")
        in_band = (f >= HEART_BAND[0]) & (f <= HEART_BAND[1])
        eligible = in_band.copy()
        for n in range(2, 9):
            eligible &= abs(f - n * breath) >= HARMONIC_TOL
        if not np.any(eligible):
            continue
        maxima, _ = signal.find_peaks(power)
        maxima = maxima[eligible[maxima]]
        if not len(maxima):
            continue
        index = maxima[np.argmax(power[maxima])]
        # Weak sidelobes of a rejected breathing harmonic can still look like peaks.
        if power[index] < max(HEART_RMS_MIN**2, .01*power[in_band].max()):
            continue
        prominence = float(10 * np.log10(power[index] / max(np.median(power[eligible]), 1e-20)))
        if prominence >= 8.0:
            peaks.append(PathPeak(distance, channel, float(f[index]), prominence, phase))
    return peaks


def signature(group):
    return median(p.distance for p in group), median(p.hz for p in group)


def similar(old, new, tolerance):
    return (old is not None and abs(old[0]-new[0]) <= RANGE_STEP+1e-8
            and abs(old[1]-new[1]) <= tolerance)


def make_wave(group, band, half_width):
    distance, hz = signature(group)
    representative = min(group, key=lambda p: (abs(p.hz-hz), -p.strength))
    limits = max(band[0], hz-half_width), min(band[1], hz+half_width)
    sos = signal.butter(2, limits, fs=FS, btype="bandpass", output="sos")
    waveform = signal.sosfiltfilt(sos, signal.detrend(representative.phase))
    return Wave(hz*60, distance, len(group), waveform)


def frame_delta(frame, previous):
    return (frame - previous) & 0xffffffff


class WaveTrack:
    def __init__(self, band, width, tolerance):
        self.band, self.width, self.tolerance = band, width, tolerance
        self.position = self.pending = None
        self.pending_since = self.measured_at = None
        self.wave = None

    def can_hold(self, frame):
        return self.measured_at is not None and frame_delta(frame, self.measured_at) <= HOLD

    def observe(self, frame, group, *, accept=True):
        if not self.can_hold(frame):
            self.position = self.wave = None
        if not group:
            self.pending = None
        else:
            current = signature(group)
            if not similar(self.pending, current, self.tolerance):
                self.pending_since = frame
            self.pending = current
            stable = similar(self.position, current, self.tolerance)
            if accept and (stable or frame_delta(frame, self.pending_since) >= ACQUIRE):
                self.position = current
                self.measured_at = frame
                self.wave = make_wave(group, self.band, self.width)
                return self.wave, False
        return self.wave, self.wave is not None

    def preferred(self, frame):
        return self.position if self.can_hold(frame) else self.pending


class WaveformVitals:
    def __init__(self, *, path_limit=6, allow_heart_candidate=False, max_filled=MAX_FILLED,
                 max_gap=MAX_GAP, keep_window_on_loss=False):
        self.max_filled = max_filled
        self.max_gap = max_gap
        self.keep_window_on_loss = keep_window_on_loss
        self.path_limit = path_limit
        self.allow_heart_candidate = allow_heart_candidate
        self.reset()

    def reset(self):
        self.phase = VitalPhase()
        self.last_frame = self.last_heat = None
        self.evaluation_frame = None
        self.filled = deque()
        self.breath = WaveTrack(BREATH_BAND, .09, BREATH_TOL)
        self.heart = WaveTrack(HEART_BAND, .16, HEART_TOL)
        self.reading = Reading()

    def add(self, frame, heat):
        if heat is None:
            self.reset()
            return self.reading
        if self.last_frame is not None:
            jump = frame_delta(frame, self.last_frame)
            if jump == 0:
                return self.reading
            gaps = jump - 1
            while self.filled and frame_delta(frame, self.filled[0]) >= WINDOW:
                self.filled.popleft()
            over_budget = len(self.filled) + gaps > self.max_filled
            if gaps > self.max_gap or (over_budget and not self.keep_window_on_loss):
                self.reset()
            elif gaps:
                # Bridge only brief losses between actual samples on both sides.
                diff = heat - self.last_heat
                for index in range(1, jump):
                    missing = (self.last_frame + index) & 0xffffffff
                    self.phase.add(missing, self.last_heat + diff * (index / jump))
                    self.filled.append(missing)
        self.last_frame, self.last_heat = frame, heat
        self.phase.add(frame, heat)
        size = len(self.phase.samples)
        if len(self.filled) > self.max_filled:
            self.evaluation_frame = None
            self.reading = Reading(size, "packet_loss")
        elif size < WINDOW:
            self.reading = Reading(size)
        elif self.evaluation_frame is None or frame_delta(frame, self.evaluation_frame) >= STEP:
            self.evaluation_frame = frame
            self.reading = self.evaluate(frame)
        elif self.reading.breath_held and not self.breath.can_hold(frame):
            self.reading = Reading(WINDOW, "checking", heart_candidate=self.reading.heart_candidate)
        elif self.reading.heart_held and not self.heart.can_hold(frame):
            self.reading = replace(self.reading, heart=None, heart_held=False)
        return self.reading

    def evaluate(self, frame):
        group = strongest_group(breathing_paths(self.phase.paths(self.path_limit)), BREATH_TOL,
                                self.breath.preferred(frame))
        heart_group = ()
        if group:
            distance, hz = signature(group)
            heart_group = strongest_group(cardiac_paths(self.phase.nearby_paths(distance), hz),
                                          HEART_TOL, self.heart.preferred(frame))
            if heart_group and is_harmonic(signature(heart_group)[1], hz):
                heart_group = ()
        breath, breath_held = self.breath.observe(frame, group)
        heart, heart_held = self.heart.observe(frame, heart_group, accept=breath is not None and not breath_held)
        state = ("weak" if not group else "checking") if breath is None else "measuring"
        candidate = None
        if self.allow_heart_candidate and heart_group and (heart is None or heart_held or breath is None):
            candidate = make_wave(heart_group, HEART_BAND, .16)
        return Reading(WINDOW, state, breath, heart if breath is not None else None,
                       breath_held, heart_held and breath is not None, candidate)
