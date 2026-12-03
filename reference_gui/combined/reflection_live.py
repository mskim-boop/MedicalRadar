"""Beamformed TLV8 power and persistent bedside floor-reflection detection."""
import json
import numpy as np

from radar_pose import transform
from tracking import ANT, RANGE_STEP
from fall_fusion import DopplerFloorFusion
from presence_loss import PresenceLoss

FRAME_BLOCK = 5
HOLD_BLOCKS = 6


class ReflectionGrid:
    def __init__(self, pose):
        radii = np.arange(128) * RANGE_STEP
        self.bins = np.flatnonzero((radii >= .3) & (radii <= 3.5))
        angle = np.deg2rad(np.arange(-50, 51, 4))
        az, el = np.meshgrid(angle, angle, indexing='ij')
        direction = np.stack((np.cos(el)*np.sin(az), np.cos(el)*np.cos(az), np.sin(el)), axis=-1)
        direction = direction[direction[..., 1] >= np.cos(np.deg2rad(50))]
        self.steering = (np.exp(-1j*np.pi*(direction[:, [0, 2]] @ ANT.T))/len(ANT)).astype(np.complex64)
        self.shape = (len(self.bins), len(direction))
        sensor = radii[self.bins, None, None] * direction[None, :, :]
        self.xyz = transform(sensor, pose)
        theta = np.linspace(0, 2*np.pi, 81)
        edge = np.deg2rad(50)
        rim = 3.5*np.column_stack((np.sin(edge)*np.cos(theta), np.full_like(theta, np.cos(edge)),
                                  np.sin(edge)*np.sin(theta)))
        self.outline = [transform(rim, pose)] + [transform([[0, 0, 0], rim[i]], pose) for i in (0, 20, 40, 60)]

    def power(self, block):
        beams = np.einsum('frc,dc->frd', np.asarray(block, dtype=np.complex64), self.steering)
        return np.mean(abs(beams)**2, axis=0).ravel()

    def floor_zones(self, zone, height):
        x, y, z = self.xyz.T
        floor = (y >= zone.front) & (y <= zone.back) & (z >= 0) & (z < min(.45, height-.12))
        return {
            '왼쪽': np.flatnonzero(floor & (x >= zone.left-zone.margin) & (x < zone.left)),
            '오른쪽': np.flatnonzero(floor & (x > zone.right) & (x <= zone.right+zone.margin)),
        }

    def transition_regions(self, zone=None, height=None):
        x,y,z = self.xyz.T
        low_top = min(.35,height-.12) if height is not None else .35
        low = (z >= -.25) & (z <= low_top)
        upper = (z > low_top+.1) & (z <= 2.3)
        if zone is None:
            return {'시야 내': dict(floor=np.flatnonzero(low),upper=np.flatnonzero(upper))}
        along = (y >= zone.front) & (y <= zone.back)
        return {
            '왼쪽': dict(floor=np.flatnonzero(low & along & (x >= zone.left-zone.margin) & (x < zone.left)),
                         upper=np.flatnonzero(upper & along & (x >= zone.left-zone.margin) & (x <= zone.right))),
            '오른쪽': dict(floor=np.flatnonzero(low & along & (x > zone.right) & (x <= zone.right+zone.margin)),
                           upper=np.flatnonzero(upper & along & (x >= zone.left) & (x <= zone.right+zone.margin))),
        }


class ReflectionMonitor:
    def __init__(self, path, context, pose, *, empty_seconds=30):
        self.grid = ReflectionGrid(pose)
        self.pose = dict(pose)
        self.path = path
        self.empty_seconds = empty_seconds
        self.learn_blocks = empty_seconds * 10 // FRAME_BLOCK
        # Beamforming bins are in sensor coordinates. Room pose only transforms
        # their display positions and must not invalidate the measured power.
        self.context = 'reflection-v2:' + json.loads(context)[1]
        self.baseline = None
        self.keep_completed_on_gap = False
        self.sessions = 0
        self.delay = 0
        self.learning = False
        self.samples = []
        self.block = []
        self.last = None
        self.power = None
        self.transition = DopplerFloorFusion()
        self.loss = PresenceLoss()
        self.status = ''
        self.floor_cells = np.empty(0,dtype=int)
        try:
            with np.load(path, allow_pickle=False) as data:
                baseline = data['upper']
                saved_context = str(data['context'])
                if saved_context.startswith('reflection-v1:'):
                    saved_context = 'reflection-v2:' + json.loads(saved_context[len('reflection-v1:'):])[1]
                if (saved_context == self.context and baseline.shape == (len(self.grid.xyz),)
                        and np.isfinite(baseline).all() and (baseline >= 0).all()):
                    self.baseline = baseline
                    self.sessions = int(data['sessions']) if 'sessions' in data else 1
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            pass

    def record(self):
        self.learning = True
        self.delay = 80
        self.samples.clear()
        self.break_stream()

    def break_stream(self, *, keep_completed=False):
        self.block.clear()
        self.transition = DopplerFloorFusion()
        self.loss = PresenceLoss()
        self.power = None
        self.floor_cells = np.empty(0,dtype=int)
        self.last = None
        if self.learning and not keep_completed:
            self.samples.clear()

    def update(self, frame, heat):
        if heat is None or (self.last is not None and (frame-self.last)&0xffffffff != 1):
            self.break_stream(keep_completed=self.keep_completed_on_gap)
        self.last = frame
        if heat is None:
            self.status = '판정 보류 · 복소 프레임 없음'
            return False
        if self.delay:
            self.delay -= 1
            self.status = f'반사 지도 학습 준비 · {(self.delay+9)//10}초'
            return False
        self.block.append(heat[self.grid.bins])
        if len(self.block) < FRAME_BLOCK:
            return False
        self.power = self.grid.power(self.block)
        self.block.clear()
        if self.learning:
            self.samples.append(self.power)
            self.status = f'빈 방 반사 지도 학습 · {len(self.samples)/2:g}/{self.empty_seconds}초'
            if len(self.samples) == self.learn_blocks:
                upper = np.quantile(self.samples, .98, axis=0).astype(np.float32)
                if self.baseline is not None:
                    upper = np.maximum(self.baseline,upper)
                sessions = self.sessions+1
                tmp = self.path.with_suffix('.tmp')
                try:
                    with tmp.open('wb') as stream:
                        np.savez_compressed(stream, context=self.context, upper=upper,sessions=sessions)
                    tmp.replace(self.path)
                except OSError:
                    self.learning = False
                    self.samples.clear()
                    raise
                self.samples.clear()
                self.learning = False
                self.baseline = upper
                self.sessions = sessions
        return True

    def residual(self):
        """Return thresholded power increases and dB above the empty-room limit."""
        if self.power is None or self.baseline is None or self.learning:
            return None
        threshold = 4 * np.maximum(self.baseline, np.quantile(self.baseline, .5))
        excess = self.power - threshold
        # Apply the same noise and angular-sidelobe gate in display and detection.
        peak_by_range = excess.reshape(self.grid.shape).max(axis=1, keepdims=True)
        visible = (excess.reshape(self.grid.shape) > np.maximum(1., .25*peak_by_range)).ravel()
        values = np.where(visible, np.maximum(excess, 0), 0)
        db = 10*np.log10(np.maximum(self.power, 1.)/np.maximum(threshold, 1.))
        return values, db

    def observe_motion(self, frame, points, zone=None, occupancy=None):
        xyz=transform(points[:,:3],self.pose)
        valid=(np.linalg.norm(points[:,:3],axis=1)>=.3)&(np.linalg.norm(points[:,:3],axis=1)<=3.5)
        valid&=(xyz[:,2]>=-.25)&(xyz[:,2]<=2.3)
        room=np.column_stack((xyz[valid],points[valid,3]))
        if zone is None:
            areas={'시야 내':np.arange(len(room))}
        else:
            x,y=room[:,:2].T
            along=(y>=zone.front)&(y<=zone.back)
            areas={
                '왼쪽':np.flatnonzero(along&(x>=zone.left-zone.margin)&(x<=zone.right)),
                '오른쪽':np.flatnonzero(along&(x>=zone.left)&(x<=zone.right+zone.margin)),
            }
        self.transition.observe(frame,room,areas)
        if occupancy is not None:
            selected = room
            if zone is not None:
                selected = room[(x>=zone.left)&(x<=zone.right)&along]
            self.loss.observe(frame,selected,occupancy)

    def detect(self, regions):
        residual = self.residual()
        if residual is None:
            self.floor_cells = np.empty(0,dtype=int)
            return [], {}
        events,trace,self.floor_cells = self.transition.confirm(self.last,residual[0], self.grid.xyz, regions)
        events.extend(self.loss.confirm(self.last,residual[0],self.grid.xyz,regions))
        return events,trace
