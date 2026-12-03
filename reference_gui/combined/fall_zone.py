"""Bedside fall candidates from area-level height, without tracking IDs."""
from collections import deque
from dataclasses import dataclass, field
import numpy as np


@dataclass(frozen=True)
class BedZone:
    left: float
    right: float
    front: float
    back: float
    margin: float
    height: float | None = None

    def __post_init__(self):
        values = [self.left,self.right,self.front,self.back,self.margin]
        if self.height is not None:
            values.append(self.height)
        if not np.isfinite(values).all() or not (
            self.left < self.right and self.front < self.back and .1 <= self.margin <= 2
            and (self.height is None or .25 <= self.height <= 1.5)
        ):
            raise ValueError('침대 X/Y 최소·최대와 좌우 폭(0.1~2m), 높이(0.25~1.5m)를 확인하세요.')

    def contains_bed(self, xyz):
        x,y,z = xyz.T
        return (x>=self.left)&(x<=self.right)&(y>=self.front)&(y<=self.back)

    def infer_height(self, background_xyz):
        # Persistent empty-room cells give a coarse height proxy.
        z = background_xyz[self.contains_bed(background_xyz),2]
        z = z[(z>=.25)&(z<=1.5)]
        counts, edges = np.histogram(z,bins=np.arange(.25,1.61,.15))
        peak = int(np.argmax(counts))
        if counts[peak]<3 or counts[peak]<.55*len(z):
            return None
        return float(np.median(z[(z>=edges[peak])&(z<edges[peak+1])]))


@dataclass
class Side:
    recent: deque = field(default_factory=lambda: deque(maxlen=7))
    hold: deque = field(default_factory=lambda: deque(maxlen=20))
    pending: bool = False
    reported: bool = False


class FallZoneDetector:
    def __init__(self, zone, height):
        self.zone = zone
        self.low = min(.45,height-.12)
        self.sides = {}
        self.last_frame = None
        self.status = '침대 옆 높이 변화 대기'

    def update(self, frame, xyz):
        if self.last_frame is not None and ((frame-self.last_frame)&0xffffffff)!=1:
            self.sides.clear()
        self.last_frame = frame
        x,y,z = xyz.T
        valid = (y>=self.zone.front)&(y<=self.zone.back)&(z>=0)&(z<=2.3)
        alerts, trace = [], {}
        for name, mask in (
            ('왼쪽',(x>=self.zone.left-self.zone.margin)&(x<self.zone.left)),
            ('오른쪽',(x>self.zone.right)&(x<=self.zone.right+self.zone.margin)),
        ):
            side = self.sides.setdefault(name,Side())
            heights = z[valid&mask]
            height = float(np.median(heights)) if len(heights)>=2 else None
            low = height is not None and height<self.low
            drop = max((old-height for old in side.recent if old is not None),default=0.) if low else 0.
            side.recent.append(height)
            if height is not None and height>=self.low+.15:
                side.pending=False
                side.reported=False
                side.hold.clear()
            if not side.pending and not side.reported and drop>=.5:
                side.pending=True
                side.hold.clear()
            if side.pending:
                side.hold.append(low)
                if sum(side.hold)<len(side.hold)-4:
                    side.pending=False
                    side.hold.clear()
                elif len(side.hold)==20 and low and sum(side.hold)>=16:
                    alerts.append(dict(side=name,height_m=height))
                    side.pending=False
                    side.reported=True
            trace[name] = dict(height_m=height, points=len(heights), drop_m=drop,
                               pending=side.pending, low_frames=sum(side.hold))
        pending = [f"{name} 저위치 확인 {row['low_frames']}/20" for name,row in trace.items() if row['pending']]
        self.status = ' · '.join(pending) if pending else '침대 옆 높이 변화 대기'
        return alerts,trace
