"""Doppler/height fall candidate followed by co-located floor persistence."""
from collections import deque
from dataclasses import dataclass,field
import numpy as np


@dataclass
class AreaState:
    motion: deque = field(default_factory=lambda:deque(maxlen=10))
    anchor: np.ndarray | None = None
    reference_frame: int | None = None
    prior_height: float = 0.
    radial_speed: float = 0.
    drop: float = 0.
    candidate_frame: int | None = None
    blocks: int = 0
    reported: bool = False
    cleared: int = 0
    recovered: bool = False


class DopplerFloorFusion:
    def __init__(self):
        self.states={}
        self.last_frame=None
        self.floor_history=deque(maxlen=12)

    def observe(self,frame,points,areas):
        if self.last_frame is not None and ((frame-self.last_frame)&0xffffffff)!=1:
            self.states.clear()
            self.floor_history.clear()
        self.last_frame=frame
        for name,indices in areas.items():
            state=self.states.setdefault(name,AreaState())
            local=points[indices]
            moving=local[abs(local[:,3])>=1.2]
            fast=local[local[:,3]>=1.2]
            # Test recent high, fast returns against a nearby lower return.
            for old_frame,anchor,height,speed in reversed(state.motion):
                age=(frame-old_frame)&0xffffffff
                if not 1<=age<=5:continue
                near=fast[np.linalg.norm(fast[:,:2]-anchor,axis=1)<=.65]
                if len(near)<1:continue
                current_height=float(np.quantile(near[:,2],.75))
                if (state.candidate_frame is None and not state.reported and height>=.35
                        and height-current_height>=.25 and current_height<=.35):
                    state.anchor=anchor.copy()
                    state.reference_frame=old_frame
                    state.prior_height=height
                    state.radial_speed=speed
                    state.drop=height-current_height
                    state.candidate_frame=frame
                    state.blocks=0
                    state.recovered=False
                    break
            if len(fast)>=2:
                center=np.median(fast[:,:2],axis=0)
                height=float(np.quantile(fast[:,2],.75))
                speed=float(np.quantile(abs(fast[:,3]),.75))
                state.motion.append((frame,center,height,speed))
            if state.anchor is not None:
                near=moving[np.linalg.norm(moving[:,:2]-state.anchor,axis=1)<=.65]
                if len(near)>=2 and np.quantile(near[:,2],.75)>=max(.6,state.prior_height-.1):
                    state.candidate_frame=None
                    state.blocks=0
                    state.reported=False
                    state.recovered=True

    def confirm(self,frame,residual,xyz,regions):
        events,trace,displayed=[],{},[]
        for name,region in regions.items():
            state=self.states.setdefault(name,AreaState())
            all_cells=region['floor']
            cells=all_cells[residual[all_cells]>0]
            if state.anchor is not None:
                cells=cells[np.linalg.norm(xyz[cells,:2]-state.anchor,axis=1)<=.65]
            if len(cells):
                cells=cells[residual[cells]>=.1*residual[cells].max()]
            displayed.extend(cells)
            power=float(residual[cells].sum())
            broad=len(cells)>=5 and np.ptp(xyz[cells,:2],axis=0).max()>=.25
            if state.candidate_frame is not None:
                prior=[row for row in self.floor_history
                       if 0<=((state.reference_frame-row[0])&0xffffffff)<=15]
                baseline=prior[-1][1] if prior else None
                reference=0.
                if baseline is not None:
                    # Identical cells and weights are compared before/after.
                    reference=float(baseline[cells].sum())
                elapsed=((frame-state.candidate_frame)&0xffffffff)*.1
                low_share=power/max(float(residual[region['upper']].sum())+power,1.)
                good=(baseline is not None and broad and low_share>=.65
                      and power>=max(1.,1.5*reference))
                state.blocks=state.blocks+1 if good else 0
                if state.blocks>=6 and elapsed>=3.:
                    z=float(np.average(xyz[cells,2],weights=residual[cells]))
                    events.append(dict(side=name,height_m=z,x_m=float(state.anchor[0]),
                        y_m=float(state.anchor[1]),duration_s=3.,method='doppler_floor',
                        motion_frame=state.candidate_frame,radial_speed_m_s=state.radial_speed,
                        height_drop_m=state.drop))
                    state.reported=True
                    state.candidate_frame=None
                elif elapsed>5. or (elapsed>1. and not state.blocks):
                    state.candidate_frame=None
                    state.blocks=0
            if state.reported:
                state.cleared=state.cleared+1 if not broad else 0
                if state.cleared>=4:
                    state.reported=False
                    state.blocks=0
            trace[name]=dict(cells=len(cells),coverage=len(all_cells),floor_power=power,
                blocks=state.blocks,pending=state.candidate_frame is not None,reported=state.reported,
                motion_frame=state.candidate_frame,radial_speed_m_s=state.radial_speed,
                recovered=state.recovered)
        self.floor_history.append((frame,residual.copy()))
        return events,trace,np.asarray(displayed,dtype=int)
