"""Current-signal presence and gated rates for the fall capture and replay."""
from collections import deque
from dataclasses import dataclass

import numpy as np
from scipy import signal

from minute_average import MinuteAverage
from tracking import RANGE_STEP
from waveform_vitals import BREATH_FILTER as PREVIEW_BREATH_FILTER
from waveform_vitals import FS, HEART_FILTER, MAX_FILLED, MAX_GAP, WINDOW, WaveformVitals, frame_delta


PRESENT = "사람 있음"
EMPTY = "빈 방"
UNCERTAIN = "판정 보류"
PRESENCE_WINDOW = 8 * FS
PRESENCE_STEP = FS // 2
MOTION_HOLD = 2 * FS
PRESENT_CONFIRM = 3 * FS
RATE_DISPLAY_HOLD = 10 * FS
PRESENT_RMS = .015
QUIET_CONFIRM = 4
QUIET_RMS = .015
QUIET_WITH_POINTS_RMS = .010
BREATH_FILTER = signal.butter(2, (.11, .65), fs=FS, btype="bandpass", output="sos")


class Presence:
    """Require coherent current phase motion, with point motion vetoing quiet evidence."""

    def __init__(self, zone):
        self.zone = zone
        radii = np.arange(128) * RANGE_STEP
        self.bins = np.flatnonzero((radii >= .4) & (radii <= 3.5))
        self.reset()

    def reset(self):
        self.samples = deque(maxlen=PRESENCE_WINDOW)
        self.last_frame = self.last_motion = self.evaluated = None
        self.phase_state = UNCERTAIN
        self.present_since = None
        self.quiet = 0

    def moving_in_zone(self, room):
        x, y, z, speed = room.T
        moving = (z >= .12) & (z <= 2.3) & (np.abs(speed) >= .2)
        if self.zone is not None:
            moving &= ((x >= self.zone.left-self.zone.margin) & (x <= self.zone.right+self.zone.margin)
                       & (y >= self.zone.front) & (y <= self.zone.back))
        return np.count_nonzero(moving) >= 2

    def phase_evidence(self, moving):
        samples = np.stack(self.samples)
        steps = np.angle(samples[1:] * samples[:-1].conj())
        snr_quality = abs(samples[-1]) > 2.5 * self.noise
        good = snr_quality & (np.max(abs(steps), axis=0) < 2.8)
        phases = np.unwrap(np.angle(samples), axis=0)
        filtered = signal.sosfiltfilt(BREATH_FILTER, signal.detrend(phases, axis=0), axis=0)
        short = filtered[-5*FS:-FS]
        short -= np.mean(short, axis=0)
        power = np.mean(short**2, axis=0)
        active = good & (power >= PRESENT_RMS**2)
        for row in np.flatnonzero(np.count_nonzero(active, axis=1) >= 2):
            channels = short[:, row, active[row]]
            rms = np.sqrt(power[row, active[row]])
            corr = channels.T @ channels / (len(short) * np.outer(rms, rms))
            if np.any(np.abs(corr[np.triu_indices(len(rms), 1)]) >= .7):
                return PRESENT
        quiet_limit = QUIET_WITH_POINTS_RMS if moving else QUIET_RMS
        if np.any(np.count_nonzero(good, axis=1) >= 2) and np.max(np.where(good, power, 0)) < quiet_limit**2:
            return EMPTY
        return UNCERTAIN

    def add(self, number, heat, room):
        if heat is None or (self.last_frame is not None and frame_delta(number, self.last_frame) != 1):
            self.reset()
        self.last_frame = number
        if heat is None:
            return UNCERTAIN
        self.samples.append(heat[self.bins])
        if self.moving_in_zone(room):
            self.last_motion = number
        moving = self.last_motion is not None and frame_delta(number, self.last_motion) < MOTION_HOLD
        if len(self.samples) == PRESENCE_WINDOW and (
            self.evaluated is None or frame_delta(number, self.evaluated) >= PRESENCE_STEP
        ):
            self.evaluated = number
            self.noise = np.median(abs(heat[2:]), axis=0)
            self.phase_state = self.phase_evidence(moving)
            if self.phase_state != PRESENT:
                self.present_since = None
            elif self.present_since is None:
                self.present_since = number
            self.quiet = self.quiet + 1 if self.phase_state == EMPTY else 0
        if self.present_since is not None and frame_delta(number, self.present_since) < PRESENT_CONFIRM:
            return UNCERTAIN
        if self.phase_state == EMPTY and self.quiet < QUIET_CONFIRM:
            return UNCERTAIN
        return self.phase_state


class ScenePresence:
    """Bed-height returns and changes in measured floor reflection power."""

    def __init__(self, zone, *, use_floor_motion=True):
        self.upper = max(.24, (zone.height if zone and zone.height is not None else .30)+.04)
        self.use_floor_motion = use_floor_motion
        self.reset()

    def reset(self):
        self.samples = deque()
        self.last_frame = self.pending_since = None
        self.state = self.pending = UNCERTAIN
        self.empty_power = None

    def add(self, frame, height, floor_power):
        if self.last_frame is not None and frame_delta(frame, self.last_frame) >= 2*FS:
            self.reset()
        self.last_frame = frame
        raw_db, residual_db = (10*np.log10(1+power) if power is not None else None for power in floor_power)
        self.samples.append((frame, height, raw_db, residual_db))
        while frame_delta(frame, self.samples[0][0]) >= 2*FS:
            self.samples.popleft()
        if len(self.samples) < 15:
            return self.state
        heights = [h for _, h, _, _ in self.samples if h is not None]
        raw = [p for _, _, p, _ in self.samples if p is not None]
        residual = [p for _, _, _, p in self.samples if p is not None]
        high = sum(h >= self.upper for h in heights)
        spread = [float(np.ptp(np.quantile(p, [.1,.9]))) if len(p) >= 10 else 0. for p in (raw, residual)]
        power = float(np.median(raw)) if len(raw) >= 10 else None
        changing = spread[0] >= .5 or spread[1] >= 3.
        floor_motion = len(heights) >= 10 and float(np.ptp(np.quantile(heights, [.1,.9]))) >= .018
        # A sustained power drop can retain an occupied scene after the subject gets low.
        remains = (self.state == PRESENT and len(heights) >= 10 and power is not None
                   and self.empty_power is not None and self.empty_power-power >= 1.8)
        if high >= 10 or (self.use_floor_motion and ((changing and floor_motion) or remains)):
            evidence = PRESENT
        elif power is not None and high <= 2 and not (self.use_floor_motion and changing and len(heights) >= 4):
            evidence = EMPTY
        else:
            evidence = UNCERTAIN
        if evidence != self.pending:
            self.pending = evidence
            self.pending_since = frame
        if evidence != UNCERTAIN and frame_delta(frame, self.pending_since) >= PRESENT_CONFIRM:
            self.state = evidence
        if (self.use_floor_motion and self.state == EMPTY and evidence == EMPTY
                and power is not None and not changing and frame_delta(frame, self.pending_since) >= 6*FS):
            self.empty_power = power if self.empty_power is None else .995*self.empty_power+.005*power
        return self.state


@dataclass(frozen=True)
class BedReading:
    presence: str = UNCERTAIN
    heart_bpm: float | None = None
    breath_per_min: float | None = None
    heart_held: bool = False
    breath_held: bool = False

    def fields(self):
        return dict(presence=self.presence, heart_bpm=self.heart_bpm, breath_per_min=self.breath_per_min,
                    heart_held=self.heart_held, breath_held=self.breath_held)


@dataclass(frozen=True)
class BandWave:
    distance: float
    samples: np.ndarray
    rate: float | None = None


def band_preview(phase, distance):
    recent = list(phase.samples)[-30*FS:]
    if len(recent) < 2:
        return None, None
    heat = np.asarray([value for value, _ in recent])
    score = np.median([snr for _, snr in recent[-2*FS:]], axis=0)
    ranges = phase.bins*RANGE_STEP
    if distance is not None:
        close = abs(ranges-distance) <= 1.5*RANGE_STEP
        if np.any(close):
            score = np.where(close[:, None], score, -np.inf)
    row, channel = np.unravel_index(np.argmax(score), score.shape)
    angles = signal.detrend(np.unwrap(np.angle(heat[:, row, channel])))
    pad = min(15, len(angles)-1)
    return tuple(BandWave(float(ranges[row]), signal.sosfiltfilt(filt, angles, padlen=pad))
                 for filt in (HEART_FILTER, PREVIEW_BREATH_FILTER))


class BedVitals:
    def __init__(self, zone, *, path_limit=6, allow_heart_candidate=False,
                 max_filled=MAX_FILLED, occupied_delay=0, max_gap=MAX_GAP, keep_window_on_loss=False):
        self.presence = Presence(zone)
        self.waves = WaveformVitals(path_limit=path_limit, allow_heart_candidate=allow_heart_candidate,
                                    max_filled=max_filled, max_gap=max_gap,
                                    keep_window_on_loss=keep_window_on_loss)
        self.occupied_delay = occupied_delay
        self.occupied_since = self.last_presence_frame = None
        self.wait_frames = 0
        self.minute_average = MinuteAverage()
        self.minute_view = self.minute_average.view(0)
        self.minute_means = (None, None)
        self.minute_second = None
        self.display_cache = [None, None]
        self.previous = UNCERTAIN
        self.preview = (None, None)
        self.preview_frame = None

    @classmethod
    def for_monitor(cls, zone):
        return cls(zone, path_limit=12, allow_heart_candidate=True, max_gap=4,
                   max_filled=WINDOW * 15 // 100, keep_window_on_loss=True, occupied_delay=60 * FS)

    def update(self, number, heat, room, *, presence=None):
        if presence is None:
            presence = self.presence.add(number, heat, room)
        if self.occupied_delay:
            interrupted = (self.last_presence_frame is not None
                           and frame_delta(number, self.last_presence_frame) > FS)
            self.last_presence_frame = number
            if presence != PRESENT or interrupted:
                self.occupied_since = None
                self.wait_frames = self.occupied_delay
                if self.previous == PRESENT:
                    self.waves.reset()
                    self.display_cache = [None, None]
                    self.preview, self.preview_frame = (None, None), None
                    self.minute_average.clear()
                    self.minute_view = self.minute_average.view(0)
                    self.minute_means = (None, None)
                    self.minute_second = None
            if presence != PRESENT:
                self.previous = presence
                return BedReading(presence)
            if self.occupied_since is None:
                self.occupied_since = number
            self.wait_frames = max(0, self.occupied_delay - frame_delta(number, self.occupied_since))
        if presence == EMPTY and self.previous != EMPTY:
            self.waves.reset()
        self.previous = presence
        reading = self.waves.add(number, heat)
        if self.occupied_delay and self.occupied_since is not None:
            self.update_minute_means(number, reading)
        if presence != PRESENT or self.wait_frames:
            return BedReading(presence)
        return BedReading(presence, reading.heart.rate if reading.heart else None,
                          reading.breath.rate if reading.breath else None,
                          reading.heart_held, reading.breath_held)

    def update_minute_means(self, number, reading):
        occupied_s = frame_delta(number, self.occupied_since) / FS
        second = int(occupied_s)
        if second == self.minute_second:
            return
        self.minute_second = second
        heart = reading.heart.rate if reading.heart is not None and not reading.heart_held else None
        breath = reading.breath.rate if reading.breath is not None and not reading.breath_held else None
        self.minute_average.add(occupied_s, heart, breath)
        self.minute_view = self.minute_average.view(occupied_s)
        if not self.wait_frames:
            self.minute_means = self.minute_view["hr_display"], self.minute_view["rr_display"]

    def display_rates(self, number, heat, reading):
        """Carry the last validated rate for display using its original estimate frame."""
        if reading.presence != PRESENT or heat is None:
            self.display_cache = [None, None]
            return (None, None), (None, None)
        estimates = ((reading.heart_bpm, reading.heart_held, self.waves.heart.measured_at),
                     (reading.breath_per_min, reading.breath_held, self.waves.breath.measured_at))
        display = []
        for i, (value, held, measured_at) in enumerate(estimates):
            if value is not None and not held:
                if measured_at is not None:
                    self.display_cache[i] = value, measured_at
                display.append((value, None))
                continue
            saved = self.display_cache[i]
            if saved is not None:
                age = frame_delta(number, saved[1])
                if age <= RATE_DISPLAY_HOLD:
                    display.append((saved[0], age/FS))
                    continue
                self.display_cache[i] = None
            display.append((None, None))
        return tuple(display)

    def display_waves(self, number, heat, reading, distance):
        if reading.presence != PRESENT or heat is None:
            self.preview, self.preview_frame = (None, None), None
            return (None, None), (False, False)
        waves = self.waves.reading
        heart = waves.heart if reading.heart_bpm is not None else None
        candidate = waves.heart_candidate if not self.wait_frames and (heart is None or reading.heart_held) else None
        plotted = (candidate if candidate is not None else heart,
                   waves.breath if reading.breath_per_min is not None else None)
        if all(wave is not None for wave in plotted):
            return plotted, (candidate is not None, False)
        if len(self.waves.phase.samples) < 2:
            self.preview, self.preview_frame = (None, None), None
        elif self.preview_frame is None or frame_delta(number, self.preview_frame) >= FS:
            reference = next((wave.distance for wave in (*plotted, *self.preview) if wave is not None), None)
            self.preview = band_preview(self.waves.phase, distance if distance is not None else reference)
            self.preview_frame = number
        flags = (candidate is not None or (plotted[0] is None and self.preview[0] is not None),
                 plotted[1] is None and self.preview[1] is not None)
        return tuple(wave if wave is not None else fallback for wave, fallback in zip(plotted, self.preview)), flags
