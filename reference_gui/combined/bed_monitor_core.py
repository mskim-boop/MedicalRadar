"""Point-height monitoring with an installation-specific background snapshot."""
from collections import Counter, deque
from dataclasses import asdict, dataclass
from functools import partial
import hashlib
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import numpy as np
from scipy.spatial import cKDTree
from serial.tools.list_ports import comports

from raw_floor_power import RawFloorPowerFall
from below_floor_fall import (
    BelowFloorFall, DescentFloorPowerFall, EmptyFloorPowerFall, FloorPowerRedistributionFall,
    LowFloorPowerFall, PendingFloorPowerFall, VacantFloorMotionFall,
)
from bed_vitals import BedVitals, EMPTY, PRESENT, PRESENT_CONFIRM, UNCERTAIN, ScenePresence
from fall_lab_core import (
    Engine, FEATURES, HERE, ROOT, LiveCapture, atomic_json, bed_from, context_for, copy_background, digest,
)
from hrs_port import paired_port
from point_height_fall import FLOOR_MIN
from radar_pose import transform, validate
from reflection_live import FRAME_BLOCK
from tracking import RANGE_STEP
from waveform_vitals import FS, WINDOW, frame_delta


MAX_TRAINING_LOSS = 2  # missing frames at 10 Hz
EMPTY_LEARN_SECONDS = 10

MONITOR_FIELDS = FEATURES + ["presence", "heart_bpm", "breath_per_min", "heart_held", "breath_held",
                             "floor_power_raw", "floor_power_residual", "height_raw_m", "height_residual_m",
                             "height_iq_m", "heart_mean_bpm", "breath_mean_per_min"]

MIN_PEAK_ABOVE_MATTRESS_M = .15


def installation_ready(engine):
    return (engine.zone is not None and engine.height_fall.profile is not None
            and (engine.mask.motion_cells is not None or engine.mask.cells is not None)
            and not engine.mask.remaining and engine.reflection.baseline is not None
            and not engine.reflection.learning)


class Installation:
    def __init__(self, root, meta, sensor):
        setup = [context_for(meta), asdict(bed_from(meta["bed_zone"])), sensor]
        key = hashlib.sha256(json.dumps(setup, sort_keys=True).encode()).hexdigest()[:20]
        self.path = Path(root) / key
        self.meta = meta

    def archive(self):
        archive_root = self.path.parent / "archives" / self.path.name
        archive_root.mkdir(parents=True, exist_ok=True)
        if not self.path.is_dir():
            return None
        backup = archive_root / uuid4().hex
        self.path.rename(backup)
        return backup

    def save(self, background):
        if self.path.is_dir():
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".learning-", dir=self.path.parent) as work:
            staged = Path(work) / "background"
            copy_background(staged, background)
            staged.rename(self.path)


@dataclass(frozen=True)
class BedEcho:
    xyz: np.ndarray
    height: float
    peak_power: float



    @classmethod
    def from_cells(cls, origin, heights, weights, peak_power):
        order = heights.argsort()
        cumulative = np.cumsum(weights[order], dtype=float)
        middle = order[cumulative.searchsorted(cumulative[-1] / 2)]
        return cls(origin, float(heights[middle]), float(peak_power))


class CeilingBedEcho:
    """Localize a changing range bin with repeated, above-background bed reflections."""

    # Fourfold temporal power over the strongest empty example in the bed range.
    MIN_BED_MOTION_DB = 6.
    MIN_MOTION_EXCESS_DB = 12.
    MIN_LOCAL_GAIN = 4.
    MIN_CLUSTER_CELLS = 4

    def __init__(self, support, directions_per_range):
        self.cells = support.raised_cells
        self.xyz = support.raised_xyz
        self.range_index = self.cells // directions_per_range
        self.bed_ranges = np.unique(self.range_index)
        self.previous = deque(maxlen=2)
        self.last_frame = None
        self.echo = None
        if self.cells.size:
            nearby = cKDTree(self.xyz).query_ball_point(self.xyz, .25, return_sorted=True)
            self.neighbors = np.full((len(nearby), max(map(len, nearby))), len(nearby), dtype=int)
            for i, indices in enumerate(nearby):
                self.neighbors[i, :len(indices)] = indices

    def reset(self):
        self.previous.clear()
        self.last_frame = None
        self.echo = None

    def has_bed_motion(self, motion_db):
        return motion_db is not None and bool(np.any(motion_db[self.bed_ranges] >= self.MIN_BED_MOTION_DB))

    def update(self, frame, residual, power, baseline, motion_db):
        if self.last_frame is None or frame_delta(frame, self.last_frame) != FRAME_BLOCK:
            self.reset()
        self.last_frame = frame
        self.echo = None
        if motion_db is None or not self.cells.size:
            self.previous.clear()
            return None

        # The last array entry pads neighborhoods at grid/bed edges.
        w = np.append(residual[self.cells], 0.)
        local = w[self.neighbors]
        count = np.count_nonzero((local > 0) & (local >= .35 * w[:-1, None]), axis=1)
        measured = np.append(power[self.cells], 0.)[self.neighbors].sum(axis=1, dtype=float)
        empty = np.append(baseline[self.cells], 0.)[self.neighbors].sum(axis=1, dtype=float)
        valid = ((w[:-1] > 0) & (w[:-1] >= .15 * w.max()) & (count >= self.MIN_CLUSTER_CELLS)
                 & (1 + measured >= self.MIN_LOCAL_GAIN * (1 + empty))
                 & (motion_db[self.range_index] >= self.MIN_MOTION_EXCESS_DB))
        nearby = np.append(valid, False)[self.neighbors].any(axis=1)
        if len(self.previous) == self.previous.maxlen:
            persistent = valid & self.previous[0] & self.previous[1]
            if persistent.any():
                i = int(np.argmax(np.where(persistent, w[:-1], -1.)))
                neighbors = self.neighbors[i]
                cluster = neighbors[(local[i] > 0) & (local[i] >= .35 * w[i])]
                self.echo = BedEcho.from_cells(self.xyz[i], self.xyz[cluster, 2], w[cluster], w[i])
        self.previous.append(nearby)
        return self.echo


class BedHeightTrack:
    """Reacquire a measured bed echo near a recent primary I/Q observation."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.reference_frame = None
        self.origin = None
        self.strong_reference = False

    def select(self, frame, primary, support, residual, power, limit, strong_iq, *, occupied=False):
        if primary is not None:
            self.origin = primary.xyz
            self.reference_frame = frame
            self.strong_reference = strong_iq
            return primary
        if (self.reference_frame is None or frame_delta(frame, self.reference_frame) > 3 * FS
                or not (strong_iq or self.strong_reference)):
            return None
        # Track renewals require a fresh, dominant cluster in an already occupied bed.
        cells, xyz = support.raised_cells, support.raised_xyz
        weights = residual[cells]
        peak = weights.max()
        if peak <= 0:
            return None
        near_anchor = np.sum((xyz - self.origin) ** 2, axis=1) <= .25 ** 2
        candidates = np.flatnonzero(near_anchor & (weights >= .5 * peak))
        for i in candidates[np.argsort(-weights[candidates], kind="stable")]:
            local = np.flatnonzero(np.sum((xyz - xyz[i]) ** 2, axis=1) <= .25 ** 2)
            cluster = local[weights[local] >= .35 * weights[i]]
            if len(cluster) < 8:
                continue
            indices = cells[local]
            gain = (1 + power[indices].sum(dtype=float)) / (1 + limit[indices].sum(dtype=float))
            if gain < 4:
                continue
            if occupied and strong_iq and weights[i] >= .8 * peak and gain >= 10:
                self.reference_frame = frame
                self.origin = xyz[i]
                self.strong_reference = True
            return BedEcho.from_cells(xyz[i], xyz[cluster, 2], weights[cluster], weights[i])
        return None


class BedPresenceSupport:
    """Corroborate calibrated I/Q changes with repeated returns over the mattress."""

    def __init__(self, zone, grid_xyz=None):
        self.zone = zone
        self.hits = deque()
        self.bed_cells = np.empty(0, dtype=int)
        self.bed_xyz = np.empty((0, 3))
        if grid_xyz is not None and zone is not None and zone.height is not None:
            self.bed_cells = np.flatnonzero(self.over_bed(grid_xyz))
            self.bed_xyz = grid_xyz[self.bed_cells]
        self.raised_cells = (self.bed_cells[self.bed_xyz[:, 2] >= zone.height + MIN_PEAK_ABOVE_MATTRESS_M]
                             if self.bed_cells.size else self.bed_cells)
        self.raised_xyz = grid_xyz[self.raised_cells] if self.raised_cells.size else np.empty((0, 3))
        self.anchor_frame = None
        self.anchor_cells = np.empty(0, dtype=int)
        self.start_frame = None
        self.last_frame = self.iq_since = None
        self.confirmed_since = None

    def over_bed(self, points):
        x, y, z = points[:, :3].T
        zone = self.zone
        return ((x >= zone.left) & (x <= zone.right) & (y >= zone.front) & (y <= zone.back)
                & (z >= zone.height - .05) & (z <= zone.height + .50))

    def locate(self, points, frame):
        self.anchor_frame = frame
        if not self.bed_cells.size:
            return
        # Select a real return, including when several separate reflectors are present.
        center = np.median(points, axis=0)
        point = points[np.argmin(np.linalg.norm(points - center, axis=1))]
        offsets = self.bed_xyz - point
        self.anchor_cells = self.bed_cells[np.sum(offsets * offsets, axis=1) <= .20**2]

    def reflection_echo(self, residual):
        """Power-weighted median height of nearby, above-background mattress returns."""
        if residual is None or not self.raised_cells.size:
            return None
        power = residual[self.raised_cells]
        peak = int(power.argmax())
        if power[peak] <= 0:
            return None
        origin = self.raised_xyz[peak]
        nearby = (power >= .35 * power[peak]) & (np.sum((self.raised_xyz - origin)**2, axis=1) <= .25**2)
        if np.count_nonzero(nearby) < 8:
            return None
        heights, weights = self.raised_xyz[nearby, 2], power[nearby]
        return BedEcho.from_cells(origin, heights, weights, power[peak])

    def update(self, frame, moving, iq_state, available, residual=None):
        if self.last_frame is None or frame_delta(frame, self.last_frame) != 1 or not available:
            self.hits.clear()
            self.anchor_frame = None
            self.anchor_cells = np.empty(0, dtype=int)
            self.start_frame = frame
            self.iq_since = None
            self.confirmed_since = None
        self.last_frame = frame
        zone = self.zone
        if not available or zone is None or zone.height is None:
            return False
        while self.hits and frame_delta(frame, self.hits[0]) >= 5 * FS:
            self.hits.popleft()
        on_bed = self.over_bed(moving)
        if np.any(on_bed):
            self.hits.append(frame)
            self.locate(moving[on_bed, :3], frame)
        if iq_state != PRESENT:
            self.iq_since = None
            self.confirmed_since = None
            return False
        if self.iq_since is None:
            self.iq_since = frame
        if not self.hits:
            # A quiet occupant may disappear from the Doppler points. Extend an existing
            # confirmation only with a fresh above-background echo near the last bed point.
            supported = (self.confirmed_since is not None and self.anchor_frame is not None
                         and frame_delta(frame, self.anchor_frame) < 15 * FS
                         and residual is not None and np.any(residual[self.anchor_cells] > 0))
            if not supported:
                self.confirmed_since = None
        elif (self.confirmed_since is None and frame_delta(frame, self.iq_since) >= 3 * FS
              and frame_delta(self.hits[-1], self.hits[0]) >= FS):
            self.confirmed_since = frame
        return self.confirmed_since is not None

    def awaiting_confirmation(self, frame, iq_state):
        if self.start_frame is None or not self.hits:
            return False
        # Occupancy needs three 2-second I/Q windows before it can decide.
        return ((iq_state == UNCERTAIN and frame_delta(frame, self.start_frame) < 6 * FS)
                or (self.iq_since is not None and frame_delta(frame, self.iq_since) < 3 * FS))

    def covers(self, start, end):
        return (self.confirmed_since is not None and
                frame_delta(end, self.confirmed_since) >= frame_delta(end, start))


class EmptyLearningGuard:
    """Treat returns seen consistently during the operator-cleared warm-up as fixtures."""

    def __init__(self, zone):
        self.scene = ScenePresence(zone)
        self.counts = Counter()
        self.cells = set()
        self.samples = 0

    @staticmethod
    def keys(points):
        return map(tuple, np.floor(points[:, :3] / .10).astype(int).tolist())

    @classmethod
    def without_fixtures(cls, points, cells):
        if not cells:
            return points
        return points[np.array([cell not in cells for cell in cls.keys(points)], dtype=bool)]

    def observe(self, frame, local, power, *, preparing):
        if preparing:
            self.counts.update(set(self.keys(local)))
            self.samples += 1
            return False
        if self.counts:
            # Multipath points move between neighboring bins even in an empty room.
            # Expand recurrent clusters so that bin-edge jitter is not a new arrival.
            self.cells = {
                (x + dx, y + dy, z + dz)
                for (x, y, z), count in self.counts.items() if count >= .10 * self.samples
                for dx in (-2, -1, 0, 1, 2) for dy in (-2, -1, 0, 1, 2) for dz in (-1, 0, 1)
            }
            self.counts.clear()
        novel = self.without_fixtures(local, self.cells)
        height = float(np.quantile(novel[:, 2], .75)) if len(novel) else None
        return self.scene.add(frame, height, power) == PRESENT


class BedReflectionPresence:
    """Confirm a quiet occupant when calibrated I/Q changes are concentrated over the mattress."""

    MIN_BED_GAIN = 10 ** (2 / 10)
    MIN_BED_FLOOR_GAIN = 10 ** (4 / 10)
    MIN_BED_FLOOR_EXCESS = 4
    MIN_BED_LOW_PEAK_RATIO = 3
    TALL_WINDOW = 5 * FS // FRAME_BLOCK + 1
    MIN_TALL_SAMPLES = 8
    ECHO_GAP = 2 * FS
    MAX_WEAK_ECHO_AGE = 6 * FS

    def __init__(self):
        self.since = None
        self.localized_since = None
        self.has_bed_echo = False
        self.tall_samples = deque(maxlen=self.TALL_WINDOW)
        self.last_tall = None
        self.strong_echo = None
        self.height_iq_m = None

    def update(self, frame, *, enabled, iq_present, bed=None, floor=None, low_peak=None, peak_above_bed=None,
               echo=None):
        if not enabled:
            self.has_bed_echo = False
            self.localized_since = None
            self.tall_samples.clear()
            self.last_tall = None
            self.strong_echo = None
            self.height_iq_m = None
        elif bed is not None:
            bed_raw, bed_limit, bed_excess, bed_peak = bed
            floor_raw, floor_limit, floor_excess = floor
            bed_gain = (1 + bed_raw) / (1 + bed_limit)
            floor_gain = (1 + floor_raw) / (1 + floor_limit)
            self.has_bed_echo = (bed_gain >= self.MIN_BED_GAIN and bed_gain >= self.MIN_BED_FLOOR_GAIN * floor_gain
                                 and bed_excess >= self.MIN_BED_FLOOR_EXCESS * (1 + floor_excess))
            localized = (self.has_bed_echo and floor_gain <= 1 and low_peak is not None
                         and bed_peak >= self.MIN_BED_LOW_PEAK_RATIO * (1 + low_peak))
            if not localized:
                self.localized_since = None
            elif self.localized_since is None:
                self.localized_since = frame
            quiet_floor = floor_gain <= 1
            self.height_iq_m = echo.height if echo is not None and iq_present else None
            self.observe_peak(frame, quiet_floor, peak_above_bed, echo)
        if not iq_present:
            self.since = None
            self.last_tall = None
            self.strong_echo = None
            self.height_iq_m = None
        elif not self.has_bed_echo:
            if not self.confirmed(frame) or self.last_tall is None or frame_delta(frame, self.last_tall) > self.ECHO_GAP:
                self.since = None
        elif self.since is None:
            self.since = frame
        if self.since is None:
            return EMPTY
        return PRESENT if self.confirmed(frame) else UNCERTAIN

    def observe_peak(self, frame, quiet_floor, peak_above_bed, echo):
        if (not quiet_floor or (self.tall_samples and
                                frame_delta(frame, self.tall_samples[-1][0]) != FRAME_BLOCK)):
            self.tall_samples.clear()
            self.last_tall = None
            self.strong_echo = None
        if quiet_floor:
            tall = (self.has_bed_echo and peak_above_bed is not None
                    and peak_above_bed >= MIN_PEAK_ABOVE_MATTRESS_M)
            self.tall_samples.append((frame, tall))
            if tall:
                self.last_tall = frame
                if echo is not None:
                    self.strong_echo = frame, echo
            elif echo is not None and self.strong_echo is not None and self.confirmed(frame):
                previous_frame, previous = self.strong_echo
                if (frame_delta(frame, previous_frame) <= self.MAX_WEAK_ECHO_AGE
                        and np.linalg.norm(echo.xyz - previous.xyz) <= .32
                        and echo.peak_power >= .05 * previous.peak_power):
                    self.last_tall = frame

    def confirmed(self, frame):
        return self.since is not None and frame_delta(frame, self.since) >= PRESENT_CONFIRM

    def covers(self, start, end):
        if not self.confirmed(end):
            return False
        duration = frame_delta(end, start)
        if self.localized_since is not None and frame_delta(end, self.localized_since) >= duration:
            return True
        # A weak individual return can be multipath. Check where the strongest
        # above-background bed reflection stayed over the entire alarm window.
        return (len(self.tall_samples) == self.TALL_WINDOW and self.tall_samples[-1][0] == end
                and frame_delta(end, self.tall_samples[0][0]) >= duration
                and sum(tall for _, tall in self.tall_samples) >= self.MIN_TALL_SAMPLES)


class BedHeightPresence:
    """Confirm bed occupancy only from a measured I/Q bed height."""

    WARMUP = 6 * FS
    MAX_MISSING = 3 * FS

    def __init__(self):
        self.reset()

    def reset(self):
        self.frame = self.started = self.height_since = self.last_height = None
        self.occupied = False

    def update(self, frame, height, *, available, iq_present=False):
        if not available or (self.frame is not None and frame_delta(frame, self.frame) != 1):
            self.reset()
        if not available:
            return UNCERTAIN
        if self.started is None:
            self.started = frame
        self.frame = frame
        if height is not None:
            if self.height_since is None:
                self.height_since = frame
            self.last_height = frame
            self.occupied = self.occupied or frame_delta(frame, self.height_since) >= PRESENT_CONFIRM
            return PRESENT if self.occupied else UNCERTAIN
        self.height_since = None
        if self.occupied and frame_delta(frame, self.last_height) <= self.MAX_MISSING:
            return PRESENT
        self.occupied = False
        self.last_height = None
        # The I/Q vote takes six seconds. Allow one map interval to localize it at startup.
        warmup = self.WARMUP + (FRAME_BLOCK if iq_present else 0)
        return UNCERTAIN if frame_delta(frame, self.started) < warmup else EMPTY


class BedMonitorEngine(Engine):
    def __init__(self, meta, background, installation=None, *, empty_seconds=EMPTY_LEARN_SECONDS):
        super().__init__(meta, background, low_variation=True, low_hold_seconds=5, empty_seconds=empty_seconds)
        self.vitals = BedVitals.for_monitor(self.zone)
        self.scene = ScenePresence(self.zone)
        self.sensor_xyz = np.array([self.pose[key] for key in ("x", "y", "z")])
        self.floor_display = (None, None)
        self.installation = installation
        self.persist_pending = False
        self.training_start = self.last_training_heat = None
        self.saved = installation is not None and installation.path.is_dir()

    def load_background(self):
        super().load_background()
        self.height_fall.max_hold_missing = 2
        self.mask.max_missing = MAX_TRAINING_LOSS
        self.reflection.keep_completed_on_gap = True
        self.bed_support = BedPresenceSupport(self.zone, self.reflection.grid.xyz)
        self.ceiling_echo = (CeilingBedEcho(self.bed_support, self.reflection.grid.shape[1])
                             if sys.platform == "win32" and np.isclose(self.pose["pitch"], -90.) else None)
        self.height_track = BedHeightTrack()
        self.bed_reflection = BedReflectionPresence()
        self.bed_height_presence = BedHeightPresence()
        self.bedside_low_cells = np.empty(0, dtype=int)
        if self.bed_support.bed_cells.size:
            x, y, z = self.reflection.grid.xyz.T
            zone = self.zone
            self.bedside_low_cells = np.flatnonzero(
                (x >= zone.left-zone.margin) & (x <= zone.right+zone.margin)
                & (y >= zone.front) & (y <= zone.back) & (z >= -.25)
                & (z <= min(.35, zone.height-.08)))
        self.bed_residual = None
        self.below_fall = BelowFloorFall(self.height_fall) if self.zone is not None else None
        self.regional_power = {}
        self.raw_floor_fall = RawFloorPowerFall()
        self.empty_power_fall = EmptyFloorPowerFall()
        self.low_power_fall = LowFloorPowerFall()
        self.pending_power_fall = PendingFloorPowerFall()
        self.descent_power_fall = DescentFloorPowerFall()
        self.floor_redistribution_fall = FloorPowerRedistributionFall()
        self.vacant_floor_motion_fall = VacantFloorMotionFall()
        self.training_guard = EmptyLearningGuard(self.zone)
        self.fixture_cells = set()
        if self.mask.motion_cells is not None:
            try:
                saved = json.loads(self.mask.path.read_text(encoding="utf-8"))
                self.fixture_cells = {tuple(cell) for cell in saved.get("bed_fixture_cells", [])}
            except (OSError, ValueError, TypeError):
                pass

    def change_background(self, command):
        if command == "reset_background":
            backup = self.installation.archive() if self.installation else None
            try:
                super().change_background(command)
            except OSError:
                if backup is not None:
                    backup.rename(self.installation.path)
                raise
            self.saved = self.persist_pending = False
            self.scene.reset()
            self.fixture_cells.clear()
            return
        if command == "learn_empty":
            if self.saved:
                raise ValueError("이 설치의 빈방 기준이 이미 저장되어 있습니다.")
            if self.persist_pending:
                raise ValueError("빈방 학습이 이미 진행 중입니다.")
        super().change_background(command)
        if command == "learn_empty":
            self.persist_pending = True
            self.training_guard = EmptyLearningGuard(self.zone)
            self.training_start = self.last_training_heat = None

    def process(self, frame, elapsed):
        raw_room = self.room_points(frame["points"])
        moving_raw = raw_room[np.abs(raw_room[:, 3]) >= .15]
        local = self.height_fall.points_in_zone(moving_raw) if self.zone is not None else moving_raw
        training_error = None
        if self.persist_pending:
            number = frame["frame"]
            if self.training_start is None:
                self.training_start = elapsed
                self.last_training_heat = (number - 1) & 0xffffffff
            gap = frame_delta(number, self.last_training_heat)
            if gap > MAX_TRAINING_LOSS + int(frame["heat"] is not None) or gap == 0:
                training_error = "I/Q 수신이 길게 끊겨 빈방 학습을 중단했습니다. 다시 시작하세요."
            elif elapsed - self.training_start > 120:
                training_error = "2분 동안 유효한 표본을 채우지 못했습니다. 수신 상태를 확인하고 다시 시작하세요."
            elif frame["heat"] is not None and self.training_guard.observe(
                    number, local, self.floor_display, preparing=self.mask.remaining > self.mask.sample_frames):
                training_error = "사람이 감지되어 빈방 학습을 중단했습니다."
            if frame["heat"] is not None:
                self.last_training_heat = number
            if training_error:
                # Retain incomplete files for diagnosis, separate from the next attempt.
                super().change_background("reset_background")
                self.persist_pending = False
        result = super().process(frame, elapsed)
        if (self.persist_pending and not self.mask.remaining and not self.reflection.learning
                and self.occupancy.label is None):
            self.persist_pending = False
            if self.installation and installation_ready(self):
                try:
                    learned = json.loads(self.mask.path.read_text(encoding="utf-8"))
                    learned["bed_fixture_cells"] = sorted(self.training_guard.cells)
                    atomic_json(self.mask.path, learned)
                    self.installation.save(self.background)
                except OSError as error:
                    training_error = f"빈방 학습 저장 실패 · {error}"
                else:
                    self.saved = True
                    self.fixture_cells = self.training_guard.cells
                    self.scene.reset()
            elif not installation_ready(self):
                training_error = "빈방 기준이 모두 준비되지 않았습니다. 빈 상태에서 다시 시작하세요."
        result["training_progress"] = None
        if self.persist_pending:
            target = self.mask.sample_frames
            delay = max(self.mask.remaining - target, self.reflection.delay, self.occupancy.delay)
            if delay:
                result["training_progress"] = f"빈방 학습 준비 · {delay / 10:.1f}초 남음"
            else:
                points = target - self.mask.remaining
                power = len(self.reflection.samples) * FRAME_BLOCK if self.reflection.learning else target
                iq = len(self.occupancy.recorded) * 20 if self.occupancy.label else target
                result["training_progress"] = f"빈방 학습 중 · 유효 표본 {min(points, power, iq)}/{target}"
        result["training_error"] = training_error
        result["installation_ready"] = installation_ready(self)
        result["installation_saved"] = self.saved
        result["events"] = []
        feature = result["feature"]
        if self.reflection.power is None or not self.floor_bins.size:
            self.bed_residual = None
            self.floor_display = (None, None)
            self.regional_power = {}
        elif result["map_updated"]:
            raw = float(self.reflection.power[self.floor_bins].sum(dtype=float))
            residual = self.reflection.residual()
            self.bed_residual = residual[0] if residual is not None else None
            filtered = float(residual[0][self.floor_bins].sum(dtype=float)) if residual is not None else None
            self.floor_display = (raw, filtered)
            self.regional_power = (
                {name: (float(10*np.log10(1+self.reflection.power[region["floor"]].sum(dtype=float))),
                        float(10*np.log10(1+residual[0][region["floor"]].sum(dtype=float))))
                 for name, region in self.regions.items() if region["floor"].size}
                if residual is not None else {})
        raw_height = float(np.quantile(moving_raw[:, 2], .75)) if len(moving_raw) else None
        below = self.below_floor_points(frame["points"])
        result["height_below_limit_m"] = (
            float(np.quantile(below[:, 2], .75)) if raw_height is None and len(below) else None)
        local_height = float(np.quantile(local[:, 2], .75)) if len(local) else None
        number, heat = frame["frame"], frame["heat"]
        scene_points = local
        if self.occupancy.raw_state != PRESENT:
            scene_points = EmptyLearningGuard.without_fixtures(local, self.fixture_cells)
        scene_height = float(np.quantile(scene_points[:, 2], .75)) if len(scene_points) else None
        scene_presence = self.scene.add(number, scene_height, self.floor_display) if result["installation_ready"] else UNCERTAIN
        available = result["installation_ready"] and heat is not None
        self.bed_support.update(number, moving_raw, self.occupancy.raw_state,
                                available=available, residual=self.bed_residual)
        self.reflection_presence(number, result)
        presence = self.bed_height_presence.update(
            number, self.bed_reflection.height_iq_m, available=available,
            iq_present=sys.platform == "win32" and self.occupancy.raw_state == PRESENT)
        vacant = available and presence == EMPTY
        feature["height_fall_pending"] = False
        result["raw_floor_mode"] = True
        monitor_floor = vacant and not self.standing_return(result["room"])
        event = self.raw_floor_fall.observe(number, self.floor_display[0], result["map_updated"], monitor_floor)
        if event is not None:
            result["events"].append(dict(event, frame=number, elapsed_s=float(elapsed)))
        reading = self.vitals.update(number, heat, raw_room, presence=presence)
        distance = None
        if presence == PRESENT and local_height is not None:
            target = local[local[:, 2] >= local_height-.15, :3]
            distance = float(np.median(np.linalg.norm(target-self.sensor_xyz, axis=1)))
        heart_mean, breath_mean = self.vitals.minute_means
        result["display_rates"] = (heart_mean, None), (breath_mean, None)
        result["minute_average"] = self.vitals.minute_view
        result["vital_wait"] = ""
        if presence == PRESENT:
            if self.vitals.wait_frames:
                result["vital_wait"] = f"재실 확인 {60 - (self.vitals.wait_frames + FS - 1) // FS}/60초"
            elif self.vitals.waves.reading.state == "packet_loss":
                result["vital_wait"] = "I/Q 누락 많음 · 수신 확인 중"
            elif self.vitals.waves.reading.frames < WINDOW:
                result["vital_wait"] = f"원신호 {self.vitals.waves.reading.frames // FS}/40초"
            else:
                result["vital_wait"] = "신호 확인 중"
        result["signal_waves"], result["signal_preview"] = self.vitals.display_waves(number, heat, reading, distance)
        feature.update(reading.fields(), alert=bool(result["events"]), candidate=feature["height_fall_pending"],
                       floor_power_raw=self.floor_display[0], floor_power_residual=self.floor_display[1],
                       height_raw_m=raw_height, height_residual_m=self.residual_height(result, heat),
                       height_iq_m=self.bed_reflection.height_iq_m if not result["events"] else None,
                       heart_mean_bpm=heart_mean, breath_mean_per_min=breath_mean)
        return result

    def standing_return(self, room):
        """Identify a measured 1–2 m return above empty-room I/Q variation at its range."""
        zone = self.zone
        motion = self.occupancy.motion_excess_db
        if self.ceiling_echo is None or zone is None or motion is None or not len(room):
            return False
        x, y, z = room[:, :3].T
        inside = ((x >= zone.left - zone.margin) & (x <= zone.right + zone.margin)
                  & (y >= zone.front) & (y <= zone.back) & (z >= 1.) & (z <= 2.))
        if not inside.any():
            return False
        active_bins = self.occupancy.bins[motion >= CeilingBedEcho.MIN_BED_MOTION_DB]
        distances = np.linalg.norm(room[inside, :3] - self.sensor_xyz, axis=1)
        point_bins = np.rint(distances / RANGE_STEP).astype(int)
        return bool(np.any(np.abs(point_bins[:, None] - active_bins) <= 1))

    def pending_floor_power(self):
        if len(self.regional_power) < 2:
            return None, None
        side = max(self.regional_power, key=lambda name: self.regional_power[name][1])
        raw, residual = self.regional_power[side]
        other = max(values[1] for name, values in self.regional_power.items() if name != side)
        floor = self.regions[side]["floor"]
        baseline = 10 * np.log10(1 + self.reflection.baseline[floor].sum(dtype=float))
        if (residual - other >= self.pending_power_fall.MIN_SIDE_MARGIN_DB
                and raw - baseline >= self.pending_power_fall.MIN_GAIN_DB):
            return side, residual
        return None, None

    def reflection_presence(self, frame, result):
        cells = self.bed_support.bed_cells
        iq_present = self.occupancy.raw_state == PRESENT
        enabled = (result["installation_ready"] and result["feature"]["heat_present"]
                   and self.occupancy.raw_state != EMPTY and self.bed_residual is not None
                   and cells.size > 0 and not result["events"])
        # A static change in the room can pass the global I/Q power vote and form a
        # compact bed echo. Require temporal evidence before accepting any ceiling height.
        if self.ceiling_echo is not None and not self.ceiling_echo.has_bed_motion(self.occupancy.motion_excess_db):
            enabled = False
        if not enabled or not iq_present:
            self.height_track.reset()
        local_echo = None
        if self.ceiling_echo is not None:
            if not enabled or not (iq_present or self.bed_height_presence.occupied
                                   or self.occupancy.power_margin >= 0):
                self.ceiling_echo.reset()
            elif result["map_updated"]:
                self.ceiling_echo.update(frame, self.bed_residual, self.reflection.power, self.reflection.baseline,
                                         self.occupancy.motion_excess_db)
            local_echo = self.ceiling_echo.echo
        height_supported = iq_present or local_echo is not None
        if not enabled or not result["map_updated"]:
            return self.bed_reflection.update(frame, enabled=enabled, iq_present=height_supported)
        power, limit = self.reflection.power, self.reflection.baseline
        excess = self.bed_residual[cells]
        peak = int(excess.argmax())
        bed = (float(power[cells].sum(dtype=float)), float(limit[cells].sum(dtype=float)),
               float(excess.sum(dtype=float)), float(excess[peak]))
        floor = (self.floor_display[0], float(limit[self.floor_bins].sum(dtype=float)), self.floor_display[1])
        low = self.bedside_low_cells
        low_peak = float(self.bed_residual[low].max()) if low.size else None
        echo = self.bed_support.reflection_echo(self.bed_residual) if iq_present else None
        if iq_present and sys.platform == "win32":
            echo = self.height_track.select(frame, echo, self.bed_support, self.bed_residual, power, limit,
                                            self.occupancy.power_margin >= .5, occupied=self.bed_height_presence.occupied)
        if echo is None:
            echo = local_echo
        return self.bed_reflection.update(frame, enabled=True, iq_present=height_supported, bed=bed, floor=floor,
                                          low_peak=low_peak,
                                          peak_above_bed=self.bed_support.bed_xyz[peak, 2] - self.zone.height,
                                          echo=echo)


    def residual_height(self, result, heat):
        if not result["installation_ready"] or self.persist_pending or heat is None:
            return None
        room = result["room"]
        moving = room[np.abs(room[:, 3]) >= .15]
        residual = EmptyLearningGuard.without_fixtures(moving, self.fixture_cells)
        return float(np.quantile(residual[:, 2], .75)) if len(residual) else 0.0

    def below_floor_points(self, points):
        sensor = points[:, :3]
        nearby = transform(sensor[np.linalg.norm(sensor, axis=1) <= 3.5], self.pose)
        return nearby[nearby[:, 2] < -.25]

    def below_floor_height(self, points):
        below = self.below_floor_points(points)
        return float(np.quantile(below[:, 2], .75)) if len(below) else None


BED_PROFILE = "profile_bed_grouped.cfg" if sys.platform == "win32" else "profile_tracking.cfg"


def installation_for(port, pose, bed, *, installation_root=None, sensor=None):
    zone = bed_from(bed)
    pose = validate(pose)
    if zone is None:
        raise ValueError("침대 구역을 입력하세요.")
    if sensor is None:
        device = next((p for p in comports() if p.device == port and paired_port(p)), None)
        if device is None:
            raise ValueError("연결된 HRS 포트를 선택하세요.")
        sensor = device.serial_number or device.location
    meta = dict(radar_pose=pose, bed_zone=asdict(zone), profile_sha256=digest(HERE / BED_PROFILE))
    profiles = Path(installation_root or ROOT / "data/monitor_installations")
    return Installation(profiles, meta, sensor)


def start_capture(port, pose, bed, folder, *, installation_root=None, legacy=None, sensor=None):
    installation = installation_for(port, pose, bed, installation_root=installation_root, sensor=sensor)
    meta = installation.meta
    profiles = installation.path.parent
    first_setup = not profiles.is_dir() or not any(profiles.iterdir())
    if first_setup and legacy is not None and installation_ready(Engine(meta, legacy)):
        installation.save(legacy)
    available = installation.path.is_dir() and installation_ready(Engine(meta, installation.path))
    if installation.path.exists() and not available:
        raise ValueError("저장된 설치 배경을 읽을 수 없습니다. 설치 배경 경로를 확인하세요.")
    linux = sys.platform.startswith("linux")
    link_factory = None
    if linux:
        from patient_server.raw_capture import PatientLink
        link_factory = partial(PatientLink, exclusive=True)
    capture = LiveCapture(port, meta["radar_pose"], meta["bed_zone"], folder, title="HRS 병상 모니터",
                          link_factory=link_factory, allow_ram=not linux, checked_raw=linux, profile_name=BED_PROFILE,
                          reuse_background=available, background_source=installation.path,
                          engine_factory=partial(BedMonitorEngine, installation=installation),
                          feature_columns=MONITOR_FIELDS, include_views=False)
    return capture, available
