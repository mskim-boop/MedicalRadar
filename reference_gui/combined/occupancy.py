"""Room-specific empty-room baseline from 10 Hz complex range data."""
from pathlib import Path
import numpy as np


class Occupancy:
    def __init__(self, path, context, bins, *, empty_seconds=30):
        self.path = Path(path)
        self.context = context
        self.bins = bins
        self.empty_seconds = empty_seconds
        self.learn_examples = empty_seconds // 2
        self.examples = {}
        self.label = None
        self.recorded = []
        self.delay = 0
        self.frames = []
        self.last_frame = None
        self.history = []
        self.state = '판정 보류'
        self.raw_state = '판정 보류'
        self.power_margin = 0.
        self.motion_excess_db = None
        self.pending_since = None
        self.pending_empty = False
        if self.path.exists():
            try:
                with np.load(self.path, allow_pickle=False) as data:
                    if str(data['context']) == context:
                        for name in ('empty',):
                            if name in data:
                                values = data[name]
                                if values.ndim == 2 and values.shape[1] == 2*len(bins) and len(values) >= 5 and np.isfinite(values).all():
                                    self.examples[name] = values
            except (OSError, ValueError, KeyError):
                pass

    def record(self):
        self.label = "empty"
        self.delay = 80
        self.recorded.clear()
        self.frames.clear()
        self.history.clear()
        self.state = '판정 보류'
        self.raw_state = '판정 보류'
        self.power_margin = 0.
        self.motion_excess_db = None
        self.pending_since = None
        self.pending_empty = False

    def classify(self, value):
        empty = self.examples['empty']
        center = np.median(empty, axis=0)
        scale = np.maximum(1.48*np.median(abs(empty-center), axis=0), 2.)
        n = len(self.bins)

        def adjacent_score(features):
            return np.max((features[..., 1:]+features[..., :-1])/2, axis=-1)

        # Separate spatial power evidence from temporal instability. A phase
        # fluctuation alone must not unlock physiological estimates.
        reference_delta = (empty-center)/scale
        delta = (value-center)/scale
        power_reference = float(np.quantile(adjacent_score(abs(reference_delta[:, :n])), .95))
        motion_reference = float(np.quantile(adjacent_score(reference_delta[:, n:]), .95))
        power = float(adjacent_score(abs(delta[:n])))
        motion = float(adjacent_score(delta[n:]))
        power_empty = max(1.5, power_reference+.25)
        power_present = max(2.5, power_reference+1)
        motion_empty = max(1.5, motion_reference+.25)
        self.motion_excess_db = value[n:] - np.max(empty[:, n:], axis=0)
        self.power_margin = power - power_present
        if power >= power_present:
            return '사람 있음'
        if power <= power_empty and motion <= motion_empty:
            return '빈 방'
        # This also covers unchanged power with unstable phase: inconclusive,
        # not a person and not proof that the room is empty.
        return '판정 보류'

    def update(self, frame, heat):
        if heat is None or (self.last_frame is not None and ((frame-self.last_frame)&0xffffffff) != 1):
            self.frames.clear()
            self.history.clear()
            self.state = self.raw_state = '판정 보류'
            self.power_margin = 0.
            self.motion_excess_db = None
            self.pending_since = None
            self.pending_empty = False
        self.last_frame = frame
        if self.delay:
            if heat is not None:
                self.delay -= 1
            return f'빈 방 기록 시작까지 {(self.delay+9)//10}초 · 감지 구역에서 나오세요'
        if heat is not None:
            self.frames.append(heat[self.bins])
        if len(self.frames) == 20:
            data = np.array(self.frames)
            self.frames.clear()
            mean = data.mean(axis=0)
            power = np.mean(abs(data)**2, axis=(0,2))
            motion = np.mean(abs(data-mean)**2, axis=(0,2))
            value = 10*np.log10(1+np.r_[power,motion])
            if self.label:
                self.recorded.append(value)
                if len(self.recorded) >= self.learn_examples:
                    prior = self.examples.get(self.label)
                    samples = np.asarray(self.recorded)
                    self.examples[self.label] = samples if prior is None else np.vstack((prior,samples))[-120:]
                    tmp = self.path.with_suffix('.tmp')
                    with tmp.open('wb') as stream:
                        np.savez(stream,context=self.context,**self.examples)
                    tmp.replace(self.path)
                    self.label = None
                    self.recorded.clear()
            elif 'empty' in self.examples:
                self.history = (self.history+[self.classify(value)])[-3:]
                self.raw_state = self.history[0] if len(self.history)==3 and len(set(self.history))==1 else '판정 보류'
        if self.label:
            self.pending_since = None
            self.pending_empty = False
            name = '빈 방'
            return f'{name} 기록 중 {2*len(self.recorded)+len(self.frames)/10:.0f}/{self.empty_seconds}초'
        if 'empty' not in self.examples:
            self.pending_since = None
            self.pending_empty = False
            return '판정 보류 · 빈 방 기록 필요'
        if heat is None:
            return self.state
        # Radar frames are 10 Hz. Count only uninterrupted received data so
        # disconnects, missing heat and learning never become empty-room evidence.
        if self.raw_state == '판정 보류':
            if self.pending_since is None:
                self.pending_since = frame
            self.pending_empty = ((frame-self.pending_since)&0xffffffff) >= 30
            self.state = '빈 방' if self.pending_empty else '판정 보류'
        else:
            self.pending_since = None
            self.pending_empty = False
            self.state = self.raw_state
        return '빈 방 · 판정 보류 3초 지속' if self.pending_empty else self.state
