"""Local point-height descent followed by persistent, excess low returns."""

from collections import deque
from dataclasses import asdict, dataclass, field
import json
from uuid import uuid4

import numpy as np


RADIUS = .55
FLOOR_MIN = -.15
HIGH_WINDOW = 8
FRAME_HZ = 10
HOLD_WINDOW = 20
HOLD_HITS = 16
EXTRA_POINTS = 2
VARIATION_WINDOW = 40
VARIATION_WAIT = 60
VARIATION_LIMIT = 100
VARIATION_SPREAD_M = .01
FLOOR_HISTORY_FRAMES = 80
FLOOR_HISTORY_EXCLUDE = 20
FLOOR_SHIFT_WAIT = 80
FLOOR_SHIFT_LIMIT = 140
FLOOR_SHIFT_M = .018
FLOOR_RETURN_LIMIT = 220
FLOOR_RETURN_M = .10
FLOOR_SPARSE_WINDOW = 60
FLOOR_SPARSE_HITS = 20
NEAR_FLOOR_RADIUS = .75
FLOOR_POSITION_TOL = .20
NEAR_HEIGHT_SPREAD_M = .015
NEAR_POWER_SPREAD_DB = .08
QUIET_POWER_SPREAD_DB = .025


@dataclass
class Descent:
    frame: int
    anchor: np.ndarray
    height: float
    baseline: int
    learned: bool
    hold: deque
    recovery: int = 0
    low_since: int | None = None
    missed_frames: int = 0
    unobserved_intervals: int = 0


@dataclass
class FloorVariation:
    descent: Descent
    reference_height: float | None
    samples: deque = field(default_factory=lambda: deque(maxlen=VARIATION_WINDOW))
    raised_frames: int = 0
    initial_extra: int = 0
    early_floor_height: float | None = None
    sparse_frames: int = 0
    nearby_reference: np.ndarray | None = None
    nearby_samples: deque = field(default_factory=lambda: deque(maxlen=VARIATION_WINDOW))
    local_low_since: int | None = None
    nearby_low_since: int | None = None


class PointHeightFall:
    """One physically local candidate without relying on a cluster ID."""

    def __init__(self, zone, path, context, *, low_variation=False, low_hold_seconds=0, empty_seconds=30):
        self.zone = zone
        self.path = path
        self.low_variation = low_variation
        self.low_hold_frames = low_hold_seconds * FRAME_HZ
        self.max_hold_missing = 0
        self.descent_timeout = max(40, self.low_hold_frames + HOLD_WINDOW)
        self.profile = None
        self.empty_samples = []
        self.sample_frames = empty_seconds * FRAME_HZ
        self.baseline_context = json.dumps([context, asdict(zone)] if zone else [context], sort_keys=True)
        if zone:
            bed_top = zone.height if zone.height is not None else .30
            self.floor_max = min(.35, bed_top - .12)
            self.upper_min = max(.38, bed_top + .06)
            xs = self.grid_axis(zone.left - zone.margin, zone.right + zone.margin)
            ys = self.grid_axis(zone.front, zone.back)
            self.anchors = np.column_stack([grid.ravel() for grid in np.meshgrid(xs, ys)])
            self.load()
        self.break_stream()

    @staticmethod
    def grid_axis(low, high):
        return np.linspace(low, high, max(2, min(81, int(np.ceil((high - low) / .25)) + 1)))

    def load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            counts = np.asarray(data["upper"], dtype=int)
            if data["context"] == self.baseline_context and counts.shape == (len(self.anchors),) and np.all(counts >= 0):
                self.profile = counts
        except (OSError, TypeError, ValueError, KeyError, OverflowError):
            pass

    def break_stream(self):
        self.high = deque(maxlen=HIGH_WINDOW)
        self.floor = deque(maxlen=40)
        self.low_history = deque(maxlen=FLOOR_HISTORY_FRAMES)
        self.pending = None
        self.variation = None
        self.confirmed = None
        self.clear_frames = 0
        self.last_frame = None

    def points_in_zone(self, room):
        x, y = room[:, :2].T
        z = self.zone
        return room[(x >= z.left - z.margin) & (x <= z.right + z.margin)
                    & (y >= z.front) & (y <= z.back)]

    def floor_xy(self, room):
        return room[(room[:, 2] >= FLOOR_MIN) & (room[:, 2] <= self.floor_max), :2]

    @staticmethod
    def nearby(points, anchor, radius=RADIUS):
        return np.sum((points[:, :2] - anchor) ** 2, axis=1) <= radius ** 2

    def learn(self, room, remaining, finished):
        if not self.zone:
            return False
        if remaining > self.sample_frames:
            self.empty_samples.clear()
        elif remaining:
            low = self.floor_xy(self.points_in_zone(room))
            delta = self.anchors[:, None, :] - low[None, :, :]
            self.empty_samples.append(np.sum(np.sum(delta ** 2, axis=2) <= RADIUS ** 2, axis=1))
        if finished and len(self.empty_samples) == self.sample_frames:
            profile = np.quantile(self.empty_samples, .90, axis=0, method="higher").astype(int)
            if self.profile is not None:
                profile = np.maximum(profile, self.profile)
            self.save_profile(self.path, profile)
            self.profile = profile
            self.empty_samples.clear()
            return True
        return False

    def save_profile(self, destination, profile):
        temporary = destination.with_name(f"{destination.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(dict(context=self.baseline_context, upper=profile.tolist())), encoding="utf-8")
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)

    def reference(self, anchor):
        if self.profile is not None:
            index = np.sum((self.anchors - anchor) ** 2, axis=1).argmin()
            return int(self.profile[index])
        counts = [int(self.nearby(xy, anchor).sum()) for xy in list(self.floor)[:-5]]
        return int(np.quantile(counts, .75, method="higher")) if len(counts) >= 10 else None

    def update(self, frame, room, raw_room, enabled, *, floor_power_db=None):
        if not enabled or self.zone is None:
            self.break_stream()
            return None, {}
        advance = 1 if self.last_frame is None else (frame - self.last_frame) & 0xffffffff
        room = self.points_in_zone(room)
        low_room = self.points_in_zone(raw_room) if self.profile is not None else room
        low = low_room[(low_room[:, 2] >= FLOOR_MIN) & (low_room[:, 2] <= self.floor_max)]
        upper = room[(room[:, 2] >= self.upper_min) & (abs(room[:, 3]) >= .15)]
        if advance != 1:
            pending = self.pending
            self.break_stream()
            if (pending is not None and pending.learned and pending.low_since is not None
                    and pending.hold and pending.hold[-1] and 1 < advance
                    and pending.missed_frames + advance - 1 <= self.max_hold_missing
                    and self.nearby(low, pending.anchor).sum() >= max(3, pending.baseline + EXTRA_POINTS)
                    and self.nearby(upper, pending.anchor).sum() < 2):
                # Both sides of the gap show excess floor returns at the same location.
                # Count no time across the gap; keep missing hits out of the evidence.
                pending.missed_frames += advance - 1
                pending.unobserved_intervals += advance
                pending.hold.extend([False] * (advance - 1))
                self.pending = pending
        self.last_frame = frame
        event = None
        trace = {}

        if self.confirmed is not None:
            anchor, threshold = self.confirmed
            self.clear_frames = self.clear_frames + 1 if self.nearby(low, anchor).sum() < threshold else 0
            if self.clear_frames >= 10:
                self.confirmed = None
                self.clear_frames = 0

        if self.pending is None and self.confirmed is None and len(self.high) >= 3:
            anchor = self.high[-1][1]
            previous = [h for _, xy, h in self.high if np.linalg.norm(xy - anchor) <= RADIUS]
            close_low = low[self.nearby(low, anchor)]
            if len(previous) >= 3 and len(close_low) >= 2 and self.nearby(upper, anchor).sum() < 2:
                height = float(np.median(previous))
                baseline = self.reference(anchor)
                if baseline is not None and height - float(np.quantile(close_low[:, 2], .75)) >= .25:
                    self.pending = Descent(frame, anchor, height, baseline, self.profile is not None,
                                           deque(maxlen=HOLD_WINDOW))
                    if self.low_variation and self.pending.learned:
                        reference = self.quiet_floor_height(frame, anchor)
                        early = reference if reference is not None else self.quiet_floor_height(
                            frame, anchor, recent_exclusion=40, minimum=36)
                        nearby = self.quiet_nearby_floor(frame, anchor) if floor_power_db is not None else None
                        self.variation = FloorVariation(self.pending, reference, early_floor_height=early,
                                                        nearby_reference=nearby)

        if self.pending is not None:
            event, trace = self.confirm(frame, low, upper)
        if event is not None:
            self.variation = None
        elif self.variation is not None:
            event = self.confirm_variation(frame, low, upper, floor_power_db)
            probe = self.variation
            if event is not None:
                trace["pending"] = False
            elif self.low_hold_frames and probe and (probe.local_low_since is not None
                                                     or probe.nearby_low_since is not None):
                trace["pending"] = True
        self.floor.append(low[:, :2])
        if self.low_variation and self.profile is not None:
            self.low_history.append((frame, low, floor_power_db))
        while self.high and (frame - self.high[0][0]) & 0xffffffff >= HIGH_WINDOW:
            self.high.popleft()
        if len(upper) >= 2:
            center = np.median(upper[:, :2], axis=0)
            local = upper[self.nearby(upper, center)]
            if len(local) >= 2:
                self.high.append((frame, center, float(np.quantile(local[:, 2], .75))))
        return event, trace

    def confirm(self, frame, low, upper):
        state = self.pending
        close = low[self.nearby(low, state.anchor)]
        threshold = max(3, state.baseline + EXTRA_POINTS)
        age = (frame - state.frame) & 0xffffffff
        raised = self.nearby(upper, state.anchor).sum() >= 2
        state.recovery = state.recovery + 1 if raised else 0
        state.hold.append(len(close) >= threshold and not raised)
        state.low_since, held = self.low_run(frame, state.low_since, len(close) > 0 and not raised)
        if state.low_since is None:
            state.unobserved_intervals = 0
        held -= state.unobserved_intervals
        count = sum(state.hold)
        trace = dict(pending=True, points=len(close), baseline=state.baseline, held=count,
                     target=HOLD_HITS, learned=state.learned)
        if state.recovery >= 3 or age >= self.descent_timeout:
            self.pending = None
            trace["pending"] = False
        elif held >= self.low_hold_frames and len(state.hold) == HOLD_WINDOW and state.hold[-1] and count >= HOLD_HITS:
            trace["pending"] = False
            return self.report(state, close, age, held), trace
        return None, trace

    def quiet_floor_height(self, frame, anchor, *, recent_exclusion=FLOOR_HISTORY_EXCLUDE, minimum=40):
        heights = []
        for number, low, _ in self.low_history:
            age = (frame - number) & 0xffffffff
            if recent_exclusion <= age <= FLOOR_HISTORY_FRAMES:
                close = low[self.nearby(low, anchor)]
                if len(close) >= 2:
                    heights.append(float(np.quantile(close[:, 2], .75)))
        if len(heights) < minimum:
            return None
        lo, center, hi = np.quantile(heights, [.1, .5, .9])
        return float(center) if hi-lo <= VARIATION_SPREAD_M else None

    def nearby_floor(self, low, anchor):
        return low[(np.abs(low[:, 3]) >= .15) & self.nearby(low, anchor, NEAR_FLOOR_RADIUS)]

    @staticmethod
    def floor_sample(points, power):
        if len(points) < 2 or power is None:
            return None
        return (*np.median(points[:, :2], axis=0), float(np.quantile(points[:, 2], .75)), power)

    @staticmethod
    def floor_motion(samples):
        valid = [i for i, sample in enumerate(samples) if sample is not None]
        if len(valid) < .8 * len(samples):
            return None
        x, y, height, power = np.array([samples[i] for i in valid]).T
        # Compare variation around slow changes in receiver power.
        noise = power - np.polyval(np.polyfit(valid, power, 1), valid)
        height_span = float(np.ptp(np.quantile(height, [.1, .9])))
        power_span = float(np.ptp(np.quantile(noise, [.1, .9])))
        return np.array([np.median(x), np.median(y)]), height_span, power_span

    def quiet_nearby_floor(self, frame, anchor):
        history = [self.floor_sample(self.nearby_floor(low, anchor), power)
                   for number, low, power in self.low_history
                   if 20 <= (frame-number) & 0xffffffff <= 60]
        if len(history) < 36:
            return None
        middle = len(history)//2
        quiet = [self.floor_motion(part) for part in (history[:middle], history[middle:])]
        if any(q is None or q[1] > VARIATION_SPREAD_M or q[2] > QUIET_POWER_SPREAD_DB for q in quiet):
            return None
        start, end = (q[0] for q in quiet)
        return (start + end)/2 if np.linalg.norm(start-end) <= FLOOR_POSITION_TOL else None

    def nearby_variation_evidence(self, probe, age):
        if not VARIATION_WAIT <= age < VARIATION_LIMIT or len(probe.nearby_samples) < VARIATION_WINDOW:
            return None
        if any(raised for _, raised in probe.nearby_samples):
            return None
        samples = [sample for sample, _ in probe.nearby_samples]
        if samples[-1] is None:
            return None
        center = len(samples)//2
        signatures = [self.floor_motion(half) for half in (samples[:center], samples[center:])]
        for summary in signatures:
            if summary is None:
                return None
            xy, heights, power = summary
            if (np.linalg.norm(xy-probe.nearby_reference) > FLOOR_POSITION_TOL
                    or heights < NEAR_HEIGHT_SPREAD_M or power < NEAR_POWER_SPREAD_DB):
                return None
        return dict(confirmation="floor_height_variation", variation_evidence="height_power_variation",
                    low_height_spread_m=[s[1] for s in signatures], floor_power_spread_db=[s[2] for s in signatures])

    @staticmethod
    def low_run(frame, since, observed):
        if not observed:
            return None, 0
        start = frame if since is None else since
        return start, (frame - start) & 0xffffffff

    def confirm_variation(self, frame, low, upper, power_db):
        probe = self.variation
        state = probe.descent
        age = (frame - state.frame) & 0xffffffff
        close = low[self.nearby(low, state.anchor)]
        raised = self.nearby(upper, state.anchor).sum() >= 2
        probe.raised_frames = probe.raised_frames + 1 if raised else 0
        limit = FLOOR_SHIFT_LIMIT if probe.reference_height is not None and probe.initial_extra >= 2 else VARIATION_LIMIT
        if age < FLOOR_SPARSE_WINDOW and len(close) < 2:
            probe.sparse_frames += 1
        may_return = probe.early_floor_height is not None and probe.sparse_frames >= FLOOR_SPARSE_HITS
        if may_return:
            limit = FLOOR_RETURN_LIMIT
        if age >= limit or probe.raised_frames >= 3:
            self.variation = None
            return None
        height = float(np.quantile(close[:, 2], .75)) if len(close) >= 2 else None
        extra = len(close) >= max(3, state.baseline + EXTRA_POINTS) and not raised
        if age < FLOOR_HISTORY_EXCLUDE:
            probe.initial_extra += int(extra)
        probe.samples.append((height, extra, raised))
        # One point can maintain the low observation; variation evidence still needs multiple points.
        probe.local_low_since, held = self.low_run(frame, probe.local_low_since, len(close) > 0 and not raised)
        evidence = None
        if held >= self.low_hold_frames:
            evidence = self.height_variation_evidence(probe, height, age, may_return)
        if probe.nearby_reference is not None:
            wider = self.nearby_floor(low, state.anchor)
            nearby_raised = self.nearby(upper, state.anchor, NEAR_FLOOR_RADIUS).sum() >= 2
            sample = self.floor_sample(wider, power_db)
            probe.nearby_samples.append((sample, nearby_raised))
            probe.nearby_low_since, nearby_held = self.low_run(
                frame, probe.nearby_low_since, len(wider) > 0 and not nearby_raised)
            if evidence is None and nearby_held >= self.low_hold_frames:
                evidence = self.nearby_variation_evidence(probe, age)
                close, held = wider, nearby_held
        if evidence is None:
            return None
        self.variation = None
        event = self.report(state, close, age, held)
        event.update(evidence)
        return event

    @staticmethod
    def height_variation_evidence(probe, height, age, may_return):
        if age < VARIATION_WAIT or height is None or len(probe.samples) < VARIATION_WINDOW:
            return None
        if any(raised for _, _, raised in probe.samples):
            return None
        rows = list(probe.samples)
        spreads, medians, counts, coverage = [], [], [], []
        for half in (rows[:VARIATION_WINDOW//2], rows[VARIATION_WINDOW//2:]):
            heights = [height for height, _, _ in half if height is not None]
            if len(heights) < len(half) - 4:
                return None
            coverage.append(len(heights))
            lo, center, hi = np.quantile(heights, [.1, .5, .9])
            if hi-lo < VARIATION_SPREAD_M:
                return None
            spreads.append(float(hi-lo))
            medians.append(float(center))
            counts.append(sum(extra for _, extra, _ in half))
        dense = min(coverage) >= VARIATION_WINDOW//2 - 2
        by_extra = dense and age < VARIATION_LIMIT and min(counts) >= 3 and sum(counts) >= 8
        by_shift = False
        if (dense and FLOOR_SHIFT_WAIT <= age < FLOOR_SHIFT_LIMIT and probe.reference_height is not None
                and probe.initial_extra >= 2):
            first, second = [center-probe.reference_height for center in medians]
            by_shift = first*second > 0 and min(abs(first), abs(second)) >= FLOOR_SHIFT_M
        by_return = (may_return and age >= VARIATION_LIMIT and min(counts) >= 8
                     and probe.early_floor_height - max(medians) >= FLOOR_RETURN_M)
        if not (by_extra or by_shift or by_return):
            return None
        event = dict(confirmation="floor_height_variation", low_height_spread_m=spreads)
        if not by_extra and by_shift:
            event.update(variation_evidence="height_shift", floor_reference_height_m=probe.reference_height,
                         floor_height_shifts_m=[first, second])
        elif not by_extra and by_return:
            event.update(variation_evidence="floor_return", floor_reference_height_m=probe.early_floor_height,
                         floor_height_shifts_m=[height-probe.early_floor_height for height in medians],
                         near_floor_sparse_frames=probe.sparse_frames)
        return event

    def report(self, state, close, age, held):
        x, y = map(float, state.anchor)
        height = float(np.quantile(close[:, 2], .75))
        side = "침대 투영 범위" if self.zone.left <= x <= self.zone.right else ("왼쪽" if x < self.zone.left else "오른쪽")
        self.pending = None
        self.confirmed = (state.anchor, max(3, state.baseline + EXTRA_POINTS))
        event = dict(method="point_height_floor", severity="suspected_fall", side=side,
                     x_m=x, y_m=y, height_m=height, height_drop_m=state.height-height,
                     duration_s=(age+1)/FRAME_HZ, motion_frame=state.frame, low_points=len(close),
                     reference_low_points=state.baseline,
                     reference="learned_empty" if state.learned else "pre_drop_after_empty_mask")
        if self.low_hold_frames:
            event["low_hold_s"] = held / FRAME_HZ
        if state.missed_frames:
            event["hold_missing_frames"] = state.missed_frames
        return event
