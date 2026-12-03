"""Bedside fall evidence from a low reflection and nearby floor power."""
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from point_height_fall import FRAME_HZ, NEAR_FLOOR_RADIUS, NEAR_HEIGHT_SPREAD_M
from reflection_live import FRAME_BLOCK


LOW_MIN_M, LOW_MAX_M = -1.5, -.55
HOLD_FRAMES = 5 * FRAME_HZ
MAX_MISSING_IN_HOLD = 5
MAX_CANDIDATE_FRAMES = 12 * FRAME_HZ
HIGH_HISTORY = 12
MIN_HEIGHT_CHANGE_M = .018
MIN_POWER_SPREAD_DB = np.array([.08, .25])
MIN_POWER_SHIFT_DB = np.array([.20, .75])
NEW_REFLECTION_POWER_SHIFT_DB = np.array([2., 3.])
POWER_SAMPLES = HOLD_FRAMES // FRAME_BLOCK + 1
MIN_EMPTY_POWER_DB = .25
MIN_EMPTY_POWER_STEP_DB = .04


@dataclass
class Candidate:
    frame: int
    xy: np.ndarray
    high_m: float
    region: str
    baseline_power: np.ndarray
    baseline_spread: np.ndarray
    baseline_height: float | None
    uncommon_low: bool
    samples: deque = field(default_factory=lambda: deque(maxlen=HOLD_FRAMES + 10))
    missing: int = 0
    raised: int = 0


def frame_age(frame, old):
    return (frame - old) & 0xffffffff


def span(values):
    low, high = np.quantile(values, [.1, .9], axis=0)
    return high - low


class BelowFloorFall:
    def __init__(self, height_detector):
        self.geometry = height_detector
        self.zone = height_detector.zone
        self.reset()

    def reset(self):
        self.last = None
        self.above = deque(maxlen=HIGH_HISTORY)
        self.history = deque(maxlen=60)
        self.candidate = None

    def close(self, points, xy):
        return points[self.geometry.nearby(points, xy, NEAR_FLOOR_RADIUS)]

    def upper(self, room):
        points = self.geometry.points_in_zone(room)
        return points[(points[:, 2] >= self.geometry.upper_min) & (np.abs(points[:, 3]) >= .15)]

    def begin(self, frame, upper):
        if len(self.above) < 3:
            return None
        _, anchor, _ = self.above[-1]
        if len(self.close(upper, anchor)) >= 2:
            return None
        heights = [height for _, xy, height in self.above if
                   np.linalg.norm(xy-anchor) <= NEAR_FLOOR_RADIUS]
        if len(heights) < 3 or np.median(heights[-3:]) - np.median(heights[:3]) > .15:
            return None
        center = (self.zone.left + self.zone.right) / 2
        region = "왼쪽" if anchor[0] < center else "오른쪽"
        history = [row for row in self.history if 12 <= frame_age(frame, row[0]) <= 55
                   and region in row[2]]
        if len(history) < 25:
            return None
        power = np.array([powers[region] for _, _, powers in history])
        low_heights = [height for _, height, _ in history if height is not None]
        reference = float(np.median(low_heights)) if len(low_heights) >= 20 else None
        return Candidate(frame, anchor, float(np.median(heights)), region,
                         np.median(power, axis=0), span(power), reference,
                         len(low_heights) <= .2*len(history))

    def update(self, frame, room, height, powers, *, enabled, existing_event):
        if not enabled:
            self.reset()
            return None, False
        if self.last is not None:
            advance = frame_age(frame, self.last)
            if not 1 <= advance <= 3:
                self.reset()
            elif self.candidate is not None:
                self.candidate.missing += advance - 1
        self.last = frame
        upper = self.upper(room)
        if height is not None and not LOW_MIN_M <= height <= LOW_MAX_M:
            height = None
        while self.above and frame_age(frame, self.above[0][0]) >= HIGH_HISTORY:
            self.above.popleft()

        event = None
        if existing_event:
            self.candidate = None
            self.above.clear()
        else:
            if self.candidate is None:
                self.candidate = self.begin(frame, upper)
            if self.candidate is not None:
                event = self.observe(frame, upper, height, powers)
        if len(upper) >= 2:
            xy = np.median(upper[:, :2], axis=0)
            local = self.close(upper, xy)
            if len(local) >= 2:
                self.above.append((frame, xy, float(np.quantile(local[:, 2], .75))))
        self.history.append((frame, height, powers))
        return event, bool(self.candidate and self.candidate.samples)

    def observe(self, frame, upper, height, powers):
        probe = self.candidate
        age = frame_age(frame, probe.frame)
        elevated = len(self.close(upper, probe.xy)) >= 2
        probe.raised = probe.raised + 1 if elevated else 0
        if age >= MAX_CANDIDATE_FRAMES or probe.raised >= 3:
            self.candidate = None
            return None
        power = powers.get(probe.region)
        observed = height is not None and power is not None and not elevated
        if not observed:
            probe.missing += 1
        if probe.missing > 2:
            probe.samples.clear()
        if not observed:
            if age >= 40 and not probe.samples:
                self.candidate = None
            return None
        probe.missing = 0
        probe.samples.append((frame, height, power))
        # Missing points never count towards the five-second observation.
        if len(probe.samples) <= HOLD_FRAMES:
            return None
        rows = list(probe.samples)[-(HOLD_FRAMES + 1):]
        held = frame_age(frame, rows[0][0])
        if not HOLD_FRAMES <= held <= HOLD_FRAMES + MAX_MISSING_IN_HOLD:
            return None
        halves = (rows[:HOLD_FRAMES//2], rows[HOLD_FRAMES//2:])
        height_spread = [float(span([row[1] for row in part])) for part in halves]
        centers = [float(np.median([row[1] for row in part])) for part in halves]
        shifted_height = (probe.baseline_height is not None
                          and probe.baseline_height - max(centers) >= MIN_HEIGHT_CHANGE_M)
        changed_height = min(height_spread) >= NEAR_HEIGHT_SPREAD_M or shifted_height
        power_blocks = [np.array([row[2] for row in part]) for part in halves]
        power_spread = [span(part) for part in power_blocks]
        enough_variation = all(np.all(value >= np.maximum(MIN_POWER_SPREAD_DB, 2*probe.baseline_spread))
                               for value in power_spread)
        power_shift = [np.median(part, axis=0) - probe.baseline_power for part in power_blocks]
        enough_shift = all(np.all(value >= np.maximum(MIN_POWER_SHIFT_DB, 2*probe.baseline_spread))
                           for value in power_shift)
        # The geometrical reflection can be mirrored into another room position.
        # A newly dominant return therefore needs a strong power rise near the old target.
        new_reflection = probe.uncommon_low and all(
            np.all(value >= NEW_REFLECTION_POWER_SHIFT_DB) for value in power_shift)
        if not (changed_height and (enough_variation or enough_shift) or new_reflection):
            return None
        self.candidate = None
        self.above.clear()
        x, y = map(float, probe.xy)
        side = "침대 투영 범위" if self.zone.left <= x <= self.zone.right else probe.region
        return dict(method="point_height_floor", severity="suspected_fall", confirmation="below_floor_power",
                    side=side, x_m=x, y_m=y, motion_frame=probe.frame, low_hold_s=held/FRAME_HZ,
                    duration_s=age/FRAME_HZ, high_height_m=probe.high_m, below_floor_height_m=height,
                    low_height_spread_m=height_spread,
                    floor_power_spread_db=[value.tolist() for value in power_spread],
                    floor_power_shifts_db=[value.tolist() for value in power_shift])


class EmptyFloorPowerFall:
    """React to persistent residual-power oscillation while the GUI says empty."""

    MIN_SPREAD_DB = MIN_EMPTY_POWER_DB
    CONFIRMATION = "empty_floor_power"

    def __init__(self):
        self.reset()

    def reset(self):
        self.history = deque(maxlen=2*POWER_SAMPLES)
        self.alerted = False

    def update(self, frame, residual_db, *, enabled, existing_event):
        if not enabled:
            self.reset()
            return None
        if existing_event:
            self.alerted = True
        if residual_db is None or not np.isfinite(residual_db):
            return None
        if self.history and not 1 <= frame_age(frame, self.history[-1][0]) <= FRAME_BLOCK:
            self.history.clear()
        self.history.append((frame, residual_db))
        if len(self.history) < POWER_SAMPLES:
            return None
        history = list(self.history)
        observations = history[-POWER_SAMPLES:]
        held = frame_age(frame, observations[0][0])
        if held < HOLD_FRAMES:
            return None
        values = np.array([value for _, value in observations])
        spread = float(span(values))
        if self.alerted:
            if spread < self.MIN_SPREAD_DB:
                self.alerted = False
            return None
        baseline = [value for _, value in history[:-POWER_SAMPLES]]
        limit = self.MIN_SPREAD_DB
        if len(baseline) >= POWER_SAMPLES:
            limit = max(limit, 1.5 * float(span(baseline)))
        if spread < limit:
            return None
        slopes = np.abs(np.diff(values))
        slopes_by_second = slopes.reshape(HOLD_FRAMES//FRAME_HZ, FRAME_HZ//FRAME_BLOCK)
        if (min(slopes[0], slopes[-1]) < MIN_EMPTY_POWER_STEP_DB
                or np.any(slopes_by_second.max(axis=1) < MIN_EMPTY_POWER_STEP_DB)):
            return None
        midpoint = len(values)//2
        if not all(self.turns(part) for part in (values[:midpoint+1], values[midpoint:])):
            return None
        self.alerted = True
        return dict(method="point_height_floor", severity="suspected_fall",
                    confirmation=self.CONFIRMATION, side="위치 미확인",
                    motion_frame=observations[0][0], low_hold_s=held/FRAME_HZ,
                    duration_s=held/FRAME_HZ, residual_spread_db=spread, residual_limit_db=limit)

    @staticmethod
    def turns(values):
        slopes = np.diff(values)
        return (span(values) >= MIN_EMPTY_POWER_DB/2
                and slopes.max() >= MIN_EMPTY_POWER_STEP_DB
                and slopes.min() <= -MIN_EMPTY_POWER_STEP_DB)


class DescentFloorPowerFall(EmptyFloorPowerFall):
    """Corroborate a recent descent while the bed is empty and floor power varies."""

    MIN_SPREAD_DB = .6
    CONFIRMATION = "descent_floor_power"
    DESCENT_WINDOW = 12 * FRAME_HZ
    REARM_FRAMES = 10 * FRAME_HZ

    def __init__(self):
        super().__init__()
        self.last_descent = None
        self.last_alert = None

    def update(self, frame, residual_db, *, enabled, descent, existing_event):
        if existing_event:
            self.last_alert = frame
            self.last_descent = None
        elif not enabled:
            self.last_descent = None
        elif descent:
            self.last_descent = frame
        watching = (enabled and self.last_descent is not None
                    and frame_age(frame, self.last_descent) <= self.DESCENT_WINDOW
                    and (self.last_alert is None or frame_age(frame, self.last_alert) >= self.REARM_FRAMES))
        event = super().update(frame, residual_db, enabled=watching, existing_event=False)
        if event is not None:
            self.last_alert = frame
            self.last_descent = None
        return event


class FloorPowerRedistributionFall:
    """Find persistent floor-power displacement after a quiet floor interval."""

    QUIET_SAMPLES = 9
    QUIET_SPREAD_DB = .35
    MIN_SHIFT_DB = 2.
    MIN_POWER_SPREAD_DB = 1.25
    MIN_POWER_STEP_DB = .25
    REFERENCE_FRAMES = 18 * FRAME_HZ
    REARM_FRAMES = 12 * FRAME_HZ
    CONFIRMATION = "floor_power_redistribution"
    SHIFT_FIELD = "floor_balance_shift_db"

    def __init__(self):
        self.previous = None
        self.reference = None
        self.last_alert = None
        self.history = deque(maxlen=self.QUIET_SAMPLES)
        self.changed = deque(maxlen=POWER_SAMPLES)

    def clear_observations(self):
        self.previous = self.reference = None
        self.history.clear()
        self.changed.clear()

    def has_reference(self, frame):
        return self.reference is not None and frame_age(frame, self.reference[0]) <= self.REFERENCE_FRAMES

    def reference_value(self, frame, background):
        if np.all(np.ptp(background, axis=0) <= self.QUIET_SPREAD_DB):
            return float(np.median(background[:, 0]))
        return None

    def is_shift(self, shift):
        return abs(shift) >= self.MIN_SHIFT_DB

    def update(self, frame, balance_db, residual_db, *, enabled, existing_event):
        if existing_event:
            self.last_alert = frame
        if not enabled or existing_event:
            self.clear_observations()
            return None
        if balance_db is None or residual_db is None:
            return None
        if self.previous is not None and frame_age(frame, self.previous) != FRAME_BLOCK:
            self.clear_observations()
        self.previous = frame
        self.history.append((balance_db, residual_db))
        if self.last_alert is not None and frame_age(frame, self.last_alert) < self.REARM_FRAMES:
            return None
        if len(self.history) == self.QUIET_SAMPLES:
            reference = self.reference_value(frame, np.asarray(self.history))
            if reference is not None:
                self.reference = frame, reference
                self.changed.clear()
                return None
        if not self.has_reference(frame):
            self.changed.clear()
            return None
        shift = balance_db - self.reference[1]
        if not self.is_shift(shift):
            self.changed.clear()
            return None
        if self.changed and shift * self.changed[-1][1] < 0:
            self.changed.clear()
        self.changed.append((frame, shift, residual_db))
        if len(self.changed) < POWER_SAMPLES:
            return None
        values = np.array([power for _, _, power in self.changed])
        spread = float(span(values))
        slopes = np.diff(values)
        if (spread < self.MIN_POWER_SPREAD_DB
                or min(slopes.max(), -slopes.min()) < self.MIN_POWER_STEP_DB):
            return None
        shift_db = float(np.median([change for _, change, _ in self.changed]))
        first = self.changed[0][0]
        held = frame_age(frame, first) / FRAME_HZ
        self.last_alert = frame
        self.clear_observations()
        return dict(method="point_height_floor", severity="suspected_fall",
                    confirmation=self.CONFIRMATION, side="위치 미확인",
                    motion_frame=first, low_hold_s=held, duration_s=held,
                    residual_spread_db=spread, **{self.SHIFT_FIELD: shift_db})


class FloorPowerLevelFall(FloorPowerRedistributionFall):
    """Confirm a new rise in total floor power while residual power still varies."""

    QUIET_SAMPLES = 7
    QUIET_SPREAD_DB = .45
    MIN_SHIFT_DB = 1.
    REARM_FRAMES = 0
    CONFIRMATION = "vacant_floor_level_shift"
    SHIFT_FIELD = "floor_raw_shift_db"

    def reference_value(self, frame, background):
        raw = background[:, 0]
        if np.ptp(raw) > self.QUIET_SPREAD_DB:
            return None
        level = float(np.median(raw))
        # Hold the previous reference while a new, higher floor reflection is being tested.
        if self.has_reference(frame) and level - self.reference[1] >= self.MIN_SHIFT_DB / 2:
            return None
        return level

    def is_shift(self, shift):
        return shift >= self.MIN_SHIFT_DB


class VacantFloorMotionFall(EmptyFloorPowerFall):
    """Detect floor variation and distinguish a new floor event after an alert."""

    MIN_SPREAD_DB = 1.25
    CONFIRMATION = "vacant_floor_motion"
    REARM_SPREAD_DB = .35

    def __init__(self):
        super().__init__()
        self.blocked = False
        self.quiet = deque(maxlen=POWER_SAMPLES)
        self.level_shift = FloorPowerLevelFall()

    def update(self, frame, residual_db, *, enabled, occupied, existing_event, raw_db=None):
        if occupied or existing_event or not enabled:
            self.quiet.clear()
        if occupied:
            self.blocked = False
        if existing_event:
            self.blocked = True
        if self.blocked and enabled and not existing_event and residual_db is not None:
            if self.quiet and frame_age(frame, self.quiet[-1][0]) != FRAME_BLOCK:
                self.quiet.clear()
            self.quiet.append((frame, residual_db))
            if len(self.quiet) == POWER_SAMPLES and np.ptp([db for _, db in self.quiet]) <= self.REARM_SPREAD_DB:
                self.blocked = False
                self.quiet.clear()
        event = self.level_shift.update(frame, raw_db, residual_db,
                                        enabled=enabled and self.blocked, existing_event=existing_event)
        if event is None:
            event = super().update(frame, residual_db, enabled=enabled and not self.blocked, existing_event=False)
        if event is not None:
            self.blocked = True
            self.quiet.clear()
        return event


class LowFloorPowerFall:
    """Confirm a sustained, varying power rise when returns stay at floor height."""

    MIN_RISE_DB = 10.
    QUIET_DB = 3.
    MIN_SPREAD_DB = 2.
    MAX_MAP_GAP = 12
    ARM_FRAMES = 4 * FRAME_HZ
    REARM_FRAMES = 10 * FRAME_HZ

    def __init__(self):
        self.reset()

    def reset(self):
        self.recent = deque(maxlen=12)
        self.samples = deque(maxlen=POWER_SAMPLES + 1)
        self.last_empty = None
        self.last_alert = None

    def update(self, frame, residual_db, *, enabled, empty, low, raised, existing_event):
        if not enabled:
            self.reset()
            return None
        if empty:
            self.last_empty = frame
        if existing_event:
            self.last_alert = frame
            self.samples.clear()
        if raised:
            self.samples.clear()
        if self.samples and frame_age(frame, self.samples[-1][0]) > self.MAX_MAP_GAP:
            self.samples.clear()
        if residual_db is None or not np.isfinite(residual_db):
            return None

        while self.recent and frame_age(frame, self.recent[0][0]) > 6 * FRAME_HZ:
            self.recent.popleft()
        baseline = [db for _, db in self.recent]
        self.recent.append((frame, residual_db))
        if raised or not low:
            self.samples.clear()
            return None
        if self.last_alert is not None and frame_age(frame, self.last_alert) < self.REARM_FRAMES:
            return None
        if residual_db < self.MIN_RISE_DB:
            if self.samples and self.samples[-1][1] >= self.MIN_RISE_DB:
                self.samples.append((frame, residual_db))
            else:
                self.samples.clear()
            return None
        if not self.samples:
            recently_empty = self.last_empty is not None and frame_age(frame, self.last_empty) <= self.ARM_FRAMES
            if not recently_empty or len(baseline) < 7 or np.mean(np.array(baseline) <= self.QUIET_DB) < .6:
                return None

        self.samples.append((frame, residual_db))
        if len(self.samples) < POWER_SAMPLES:
            return None
        rows = list(self.samples)
        if rows[0][1] < self.MIN_RISE_DB:
            rows = rows[1:]
        gaps = [frame_age(later[0], earlier[0]) for earlier, later in zip(rows, rows[1:])]
        values = np.array([db for _, db in rows if db >= self.MIN_RISE_DB])
        quiet_updates = len(rows) - len(values)
        missing_updates = sum(gap > FRAME_BLOCK for gap in gaps)
        # Count only observed power. Allow one isolated dip and one delayed map in the window.
        observed = sum(min(gap, FRAME_BLOCK) for gap in gaps) - quiet_updates * FRAME_BLOCK
        if observed < HOLD_FRAMES or missing_updates > 1 or quiet_updates > 1:
            return None
        steps = np.diff(values)
        # Require variation in both halves as well as a rise and a decline.
        middle = len(values) // 2
        if (span(values) < self.MIN_SPREAD_DB or min(steps.max(), -steps.min()) < .5
                or min(span(values[:middle]), span(values[middle:])) < 1.):
            return None
        self.last_alert = frame
        self.samples.clear()
        return dict(method="point_height_floor", severity="suspected_fall", confirmation="low_floor_power",
                    side="위치 미확인", motion_frame=rows[0][0], low_hold_s=observed/FRAME_HZ,
                    duration_s=frame_age(frame, rows[0][0])/FRAME_HZ,
                    residual_spread_db=float(span(values)), floor_power_missing_updates=missing_updates,
                    floor_power_dips=quiet_updates)


class PendingFloorPowerFall:
    """Confirm an unresolved descent with sustained low, one-sided floor reflections."""

    MIN_SIDE_MARGIN_DB = 6.
    MIN_GAIN_DB = 1.5
    MIN_RANGE_DB = 1.25
    MIN_STEP_DB = .4
    REARM_FRAMES = 10 * FRAME_HZ

    def __init__(self):
        self.last_descent = None
        self.last_alert = None
        self.samples = deque(maxlen=POWER_SAMPLES)

    def update(self, frame, *, enabled, descent, map_updated, side, residual_db, existing_event):
        if existing_event:
            self.last_alert = frame
        if not enabled or existing_event:
            self.last_descent = None
            self.samples.clear()
            return None
        if descent:
            self.last_descent = frame
        if not map_updated:
            return None
        if not side:
            self.samples.clear()
            return None
        if self.last_alert is not None and frame_age(frame, self.last_alert) < self.REARM_FRAMES:
            return None
        if self.samples and (self.samples[-1][1] != side
                             or frame_age(frame, self.samples[-1][0]) != FRAME_BLOCK):
            self.samples.clear()
        if not self.samples and (self.last_descent is None or frame_age(frame, self.last_descent) > FRAME_HZ):
            return None
        self.samples.append((frame, side, residual_db))
        if len(self.samples) < POWER_SAMPLES:
            return None
        values = np.array([power for _, _, power in self.samples])
        steps = np.diff(values)
        middle = len(values) // 2
        power_range = float(np.ptp(values))
        if (power_range < self.MIN_RANGE_DB or min(steps.max(), -steps.min()) < self.MIN_STEP_DB
                or min(np.ptp(values[:middle+1]), np.ptp(values[middle:])) < self.MIN_STEP_DB):
            return None
        first = self.samples[0][0]
        self.last_alert = frame
        self.last_descent = None
        self.samples.clear()
        held = frame_age(frame, first) / FRAME_HZ
        return dict(method="point_height_floor", severity="suspected_fall",
                    confirmation="pending_floor_power", side=side, motion_frame=first,
                    low_hold_s=held, duration_s=held, residual_range_db=power_range)
