"""Conservative presence-loss warning. Thresholds are experimental at 10 Hz."""
from collections import deque
import numpy as np

SETTLE_FRAMES = 100  # 10 s at the configured 10 Hz; entry is not stable occupancy.
FLOOR_WINDOW_S = 10.0  # Do not attach a later entrant to an old disappearance.

class PresenceLoss:
    def __init__(self):
        self.last = None
        self.present_frames = 0
        self.armed = False
        self.missing_since = None
        self.rise_frame = None
        self.heights = deque(maxlen=20)
        self.rise_hits = 0
        self.level = 0
        self.floor_blocks = {}
        self.prior = None
        self.reference = None
        self.status = '재실 소실 감시 · 안정 재실 10초 대기'

    def observe(self, frame, points, occupancy):
        if self.last is not None and ((frame-self.last)&0xffffffff) != 1:
            self.__init__()
        self.last = frame
        present = occupancy == '사람 있음'
        if present:
            self.present_frames += 1
            self.missing_since = None
            self.level = 0
            self.floor_blocks.clear()
            self.reference = None
            if self.present_frames >= SETTLE_FRAMES:
                self.armed = True
                self.missing_since = None
                self.level = 0
                self.floor_blocks.clear()
                self.reference = None
            if len(points) >= 2:
                center = np.median(points[:,:2], axis=0)
                height = float(np.quantile(points[:,2], .75))
                rising = any(3 <= ((frame-f)&0xffffffff) <= 20 and height-z >= .25
                             and height >= 1. and np.linalg.norm(center-c) <= .65
                             for f,z,c in self.heights)
                self.rise_hits = self.rise_hits+1 if rising else 0
                if self.rise_hits >= 3:
                    self.rise_frame = frame
                self.heights.append((frame,height,center))
        else:
            self.present_frames = 0
            self.rise_hits = 0
            if self.armed and self.missing_since is None:
                self.missing_since = frame
                self.reference = None if self.prior is None else self.prior.copy()
                self.floor_blocks.clear()
        if self.missing_since is None:
            self.status = '재실 소실 감시 · 재실 확인됨' if self.armed else '재실 소실 감시 · 안정 재실 10초 대기'

    def confirm(self, frame, residual, xyz, regions):
        events = []
        if self.missing_since is None:
            self.prior = residual.copy()
            return events
        elapsed = ((frame-self.missing_since)&0xffffffff)*.1
        # A rise must precede THIS disappearance, never a later or stale rise.
        normal = self.rise_frame is not None and ((self.missing_since-self.rise_frame)&0xffffffff) <= 100
        if normal:
            self.status = '기상 후보 후 재실 소실 · 정상 이탈 가능'
            return events
        self.status = f'재실 소실 · 확인 대기 {min(elapsed,4):.1f}/4초'
        if elapsed > FLOOR_WINDOW_S:
            self.floor_blocks.clear()
            self.status = '재실 소실 · 확인 필요 · 바닥 연관 시간 초과'
            if self.level < 1:
                events.append(dict(method='presence_loss',severity='check',side='재실 영역',duration_s=elapsed))
                self.level = 1
            return events
        confirmed = None
        for side, region in regions.items():
            cells = region['floor']
            cells = cells[residual[cells] > 0]
            if len(cells):
                cells = cells[residual[cells] >= .1*residual[cells].max()]
            power = float(residual[cells].sum())
            reference = float(self.reference[cells].sum()) if self.reference is not None else None
            good = (reference is not None and len(cells) >= 5
                    and np.ptp(xyz[cells,:2],axis=0).max() >= .25
                    and power > max(1., 1.5*reference)
                    and power/max(power+float(residual[region['upper']].sum()),1.) >= .65)
            self.floor_blocks[side] = self.floor_blocks.get(side,0)+1 if good else 0
            if self.floor_blocks[side] >= 6:
                confirmed = side
        if elapsed >= 4:
            self.status = '재실 소실 · 확인 필요'
            if self.level < 1:
                events.append(dict(method='presence_loss',severity='check',side='재실 영역',duration_s=elapsed))
                self.level = 1
            if confirmed is not None:
                self.status = f'낙상 의심 · {confirmed} 바닥 반사 지속'
                if self.level < 2:
                    events.append(dict(method='presence_loss_floor',severity='suspected_fall',side=confirmed,duration_s=elapsed))
                    self.level = 2
        return events

    def trace(self):
        return dict(status=self.status,armed=self.armed,missing_frame=self.missing_since,
                    rise_frame=self.rise_frame,level=self.level,floor_blocks=dict(self.floor_blocks))
