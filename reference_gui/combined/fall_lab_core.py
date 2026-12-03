"""Read-only replay, experiment labels, and existing fall-model integration."""
import csv,hashlib,json,math,os,queue,shutil,threading,time,uuid
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import datetime,timezone
from pathlib import Path
import numpy as np
from replay import CaptureIndex
from radar_pose import validate,transform
from tracking import RANGE_STEP
from fall_zone import BedZone
from fall_background import FallBackground
from reflection_live import ReflectionMonitor
from occupancy import Occupancy
from point_height_fall import PointHeightFall

HERE=Path(__file__).resolve().parent
ROOT=HERE.parent
VERSION='fall-lab-3'
KINDS={'fall':'낙상','normal_rise':'정상 기상','sit':'앉기','lie':'눕기','walk':'보행','empty':'빈방','note':'메모'}
BACKGROUND_FILES=('reflection_background.npz','fall_background.json','occupancy_calibration.npz','point_height_baseline.json')
FEATURES=['elapsed_s','frame','occupancy','occupancy_raw','points','height_m','radial_speed_m_s','floor_cells','floor_power','candidate','alert','frame_gap','background_ready','heat_present','background_sessions','background_learning',
          'height_fall_pending','height_floor_points','height_floor_reference','height_floor_hold','height_floor_target','height_floor_reference_kind']

def stamp():return datetime.now(timezone.utc).isoformat(timespec='milliseconds')
def atomic_json(path,value):
    path=Path(path);tmp=path.with_suffix(path.suffix+'.tmp')
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8');tmp.replace(path)
def digest(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
    return h.hexdigest()
def algorithm_id():
    h=hashlib.sha256()
    for name in ('fall_lab_core.py','fall_fusion.py','presence_loss.py','reflection_live.py','fall_background.py','occupancy.py','radar_pose.py','tracking.py','point_height_fall.py'):
        h.update(name.encode());h.update((HERE/name).read_bytes())
    return h.hexdigest()
def bed_from(value):
    if not value:return None
    return BedZone(**{k:(float(v) if v is not None else None) for k,v in value.items()})
def context_for(meta):
    profile_hash=meta.get('profile_sha256')
    if not profile_hash:
        current=(HERE/'profile_tracking.cfg').read_bytes();text=meta['profile']
        compatible=current.decode('utf-8').replace('\r\n','\n')==text.replace('\r\n','\n')
        profile_hash=hashlib.sha256(current if compatible else text.encode('utf-8')).hexdigest()
    return json.dumps([validate(meta['radar_pose']),profile_hash],sort_keys=True)
def copy_background(target,source=None):
    source=HERE if source is None else Path(source)
    target=Path(target);target.mkdir(parents=True,exist_ok=True)
    for name in BACKGROUND_FILES:
        if (Path(source)/name).is_file():shutil.copy2(Path(source)/name,target/name)

class Labels:
    def __init__(self,path):self.path=Path(path)
    def rows(self):
        result={}
        if not self.path.exists():return []
        for line in self.path.read_text(encoding='utf-8').splitlines():
            if not line.strip():continue
            row=json.loads(line)
            if row.get('op')=='delete':result.pop(row['id'],None)
            else:result[row['id']]=row
        return sorted(result.values(),key=lambda r:(r['start_s'],r['id']))
    def append(self,row):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.path.open('a',encoding='utf-8') as f:
            f.write(json.dumps(row,ensure_ascii=False,allow_nan=False)+'\n');f.flush();os.fsync(f.fileno())
    def add(self,kind,start,end=None,note=''):
        end=start if end is None else end
        if kind not in KINDS or not all(math.isfinite(v) and v>=0 for v in (start,end)) or end<start:raise ValueError('동작 종류와 시작/끝 시각을 확인하세요.')
        row=dict(id=uuid.uuid4().hex,op='add',kind=kind,start_s=float(start),end_s=float(end),note=note.strip(),created_utc=stamp(),source='manual')
        self.append(row);return row
    def delete(self,ident):self.append(dict(id=ident,op='delete',created_utc=stamp()))

def evaluate(labels,events,early=1.,late=5.,observed_start=None,observed_end=None,gaps=()):
    falls=[r for r in labels if r['kind']=='fall'];normal=[r for r in labels if r['kind'] not in ('fall','note')]
    alarms=[r for r in events if r.get('severity')!='check'];used=set();matches=[];not_observed=0
    for truth in falls:
        candidates=[(abs(e['elapsed_s']-truth['start_s']),i) for i,e in enumerate(alarms)
                    if i not in used and truth['start_s']-early<=e['elapsed_s']<=truth['end_s']+late]
        if candidates:
            _,index=min(candidates);used.add(index);matches.append(dict(label_id=truth['id'],event_index=index,delay_s=alarms[index]['elapsed_s']-truth['start_s']))
        elif ((observed_start is not None and truth['start_s']-early<observed_start) or (observed_end is not None and truth['end_s']+late>observed_end) or any(a<=truth['end_s']+late and b>=truth['start_s']-early for a,b in gaps)):not_observed+=1
    fp=sum(any(r['start_s']-early<=e['elapsed_s']<=r['end_s']+late for r in normal)
           for i,e in enumerate(alarms) if i not in used)
    tp=len(used);fn=len(falls)-tp-not_observed
    return dict(tp=tp,fn=fn,fp_labelled_normal=fp,unclassified_alarms=len(alarms)-tp-fp,
                not_fully_observed=not_observed,recall=tp/(tp+fn) if tp+fn else None,precision_labelled=tp/(tp+fp) if tp+fp else None,
                matches=matches,early_tolerance_s=early,late_tolerance_s=late,
                note='수동 표시 구간 기준. 미표시 구간의 알림은 오경보로 단정하지 않음.')

class Engine:
    def __init__(self,meta,background,*,low_variation=False,low_hold_seconds=0,empty_seconds=30):
        self.meta=meta;self.pose=validate(meta['radar_pose']);self.zone=bed_from(meta.get('bed_zone'))
        self.background = Path(background)
        self.context = context_for(meta)
        self.low_variation = low_variation
        self.low_hold_seconds = low_hold_seconds
        self.empty_seconds = empty_seconds
        self.last = None
        self.total_gaps = 0
        self.load_background()

    def load_background(self):
        self.reflection = ReflectionMonitor(self.background/'reflection_background.npz', self.context, self.pose,
                                            empty_seconds=self.empty_seconds)
        self.mask = FallBackground(self.background/'fall_background.json', self.context,
                                   empty_seconds=self.empty_seconds)
        self.occupancy = Occupancy(self.background/'occupancy_calibration.npz', self.context, self.reflection.grid.bins,
                                   empty_seconds=self.empty_seconds)
        self.regions = self.reflection.grid.transition_regions(self.zone, self.zone.height if self.zone else None)
        self.floor_bins = np.concatenate([region["floor"] for region in self.regions.values()])
        self.height_fall = PointHeightFall(self.zone, self.background/'point_height_baseline.json', self.context,
                                           low_variation=self.low_variation, low_hold_seconds=self.low_hold_seconds,
                                           empty_seconds=self.empty_seconds)
        self.trace = {}

    def learn_empty(self):
        self.background.mkdir(parents=True, exist_ok=True)
        self.reflection.record()
        self.mask.record()
        self.occupancy.record()

    def change_background(self, command):
        if command == 'learn_empty':
            self.learn_empty()
        elif command == 'reset_background':
            if self.background.exists():
                backups = self.background.parent/'background_resets'
                backups.mkdir(exist_ok=True)
                backup = backups/f'reset_{uuid.uuid4().hex}'
                self.background.rename(backup)
                try:
                    self.background.mkdir()
                except OSError:
                    backup.rename(self.background)
                    raise
            self.load_background()

    def room_points(self, points):
        xyz = transform(points[:, :3], self.pose)
        visible = (xyz[:, 2] >= -.25) & (xyz[:, 2] <= 2.3) & (np.linalg.norm(points[:, :3], axis=1) <= 3.5)
        return np.column_stack((xyz[visible], points[visible, 3]))

    def point_views(self, points, filtered):
        has_mask = self.mask.motion_cells is not None or self.mask.cells is not None
        subtract = has_mask and self.reflection.baseline is not None and not self.reflection.learning
        return {False: self.room_points(points), True: filtered if subtract else filtered[:0]}

    def process(self,frame,elapsed):
        number=frame['frame'];gap=0 if self.last is None else max(0,((number-self.last)&0xffffffff)-1)
        self.last=number;self.total_gaps+=gap
        occ_note=self.occupancy.update(number,frame['heat'])
        remaining = self.mask.remaining
        trained = self.mask.update(number,frame['points'])
        raw_room = self.room_points(frame['points']) if remaining or self.height_fall.profile is not None else None
        height_profile_learned = bool(remaining and self.height_fall.learn(raw_room, remaining, trained))
        points=self.mask.filter_motion(frame['points'])
        room=self.room_points(points)
        ready=self.reflection.update(number,frame['heat'])
        events=[]
        if gap or frame['heat'] is None or self.reflection.learning:self.trace={}
        trace=self.trace
        if frame['heat'] is not None and not self.reflection.learning and self.reflection.baseline is not None:
            self.reflection.observe_motion(number,points,self.zone,self.occupancy.state)
            if ready:
                events,trace=self.reflection.detect(self.regions);self.trace=trace
        mask_ready = self.mask.motion_cells is not None or self.mask.cells is not None
        point_ready = mask_ready and frame['heat'] is not None and self.reflection.baseline is not None and not self.reflection.learning and not self.mask.remaining
        floor_power_db = None
        if self.low_variation and point_ready and self.reflection.power is not None and self.floor_bins.size:
            floor_power = self.reflection.power[self.floor_bins].sum(dtype=float)
            floor_power_db = float(10*np.log10(1+floor_power))
        height_event, height_trace = self.height_fall.update(number, room, raw_room, point_ready,
                                                            floor_power_db=floor_power_db)
        if height_event:
            # Preserve the new event evidence if both detectors report this frame.
            events = [height_event, *(event for event in events if event.get('severity') == 'check')]
        for event in events:event.update(frame=number,elapsed_s=float(elapsed))
        moving=room[np.abs(room[:,3])>=.15]
        feature=dict(elapsed_s=float(elapsed),frame=number,occupancy=self.occupancy.state,occupancy_raw=self.occupancy.raw_state,
                     points=len(room),height_m=float(np.quantile(moving[:,2],.75)) if len(moving) else None,
                     radial_speed_m_s=float(moving[np.argmax(np.abs(moving[:,3])),3]) if len(moving) else None,
                     floor_cells=len(self.reflection.floor_cells),floor_power=sum(t.get('floor_power',0) for t in trace.values()),
                     candidate=height_trace.get('pending',False) or any(t.get('pending',False) for t in trace.values()),alert=any(e.get('severity')!='check' for e in events),
                     frame_gap=gap,heat_present=frame['heat'] is not None,background_ready=self.reflection.baseline is not None and not self.reflection.learning,
                     background_sessions=self.reflection.sessions,background_learning=self.reflection.learning,
                     height_fall_pending=height_trace.get('pending',False),height_floor_points=height_trace.get('points'),
                     height_floor_reference=height_trace.get('baseline'),height_floor_hold=height_trace.get('held'),
                     height_floor_target=height_trace.get('target'),
                     height_floor_reference_kind=('learned_empty' if self.height_fall.profile is not None else 'pre_drop') if point_ready else None)
        status=self.reflection.status if self.reflection.learning else ('도플러 / 바닥 반사 감시' if feature['background_ready'] else '빈방 반사 배경 필요 · 판정 대기')
        if frame['heat'] is None:status='복소 신호 없음 · 바닥 판정 불가'
        elif self.reflection.power is None and feature['background_ready']:status='복소 블록 누적 중 · 판정 대기'
        return dict(feature=feature,events=events,room=room,point_views=self.point_views(frame['points'],room),trace=trace,status=status,occupancy_note=occ_note,engine=self,map_updated=ready,height_profile_learned=height_profile_learned)
    def reflection_view(self,subtract=True):
        monitor=self.reflection
        if monitor.power is None:return np.empty((0,3)),np.empty(0),None
        residual=monitor.residual() if subtract else None
        if subtract:
            if residual is None:return np.empty((0,3)),np.empty(0),None
            excess,db=residual;indices=np.flatnonzero(excess>0);limits=(0,20)
        else:
            db=10*np.log10(np.maximum(monitor.power,1)/max(float(monitor.power.max()),1));indices=np.flatnonzero(db>=-18);limits=(-18,0)
        if len(indices)>2500:indices=indices[np.argsort(db[indices])[-2500:]]
        return monitor.grid.xyz[indices],db[indices],limits

class Case:
    def __init__(self,path,review_root=None):
        self.path=Path(path).resolve();self.meta=json.loads((self.path.parent/'metadata.json').read_text(encoding='utf-8'))
        validate(self.meta['radar_pose'])
        if not np.isclose(self.meta['frame_period_s'],.1) or not np.isclose(self.meta['range_step_m'],RANGE_STEP):raise ValueError('10Hz HRS 통합 UART 기록을 선택하세요.')
        before=self.path.stat();self.source_stat=(before.st_size,before.st_mtime_ns)
        self.index=CaptureIndex(self.path);self.sha=digest(self.path)
        after=self.path.stat()
        if self.source_stat!=(after.st_size,after.st_mtime_ns):raise ValueError('수집 중이거나 변경된 기록입니다. 수집 정지 후 다시 여세요.')
        self.work=(Path(review_root) if review_root else ROOT/'captures/fall_reviews')/(self.path.parent.name+'_'+self.sha[:12]);self.work.mkdir(parents=True,exist_ok=True)
        source_background=self.path.parent/'background';self.background_source='세션 보관 배경' if source_background.is_dir() else '현재 PC 배경 사본 (당시 배경 없음)'
        if not (self.work/'background').is_dir():copy_background(self.work/'background',source_background if source_background.is_dir() else HERE)
        self.times=np.asarray(self.index.times,dtype=float);timing=self.path.parent/'frame_times.csv'
        self.timing_basis='센서 프레임×0.1초 (이전 기록의 호스트 시각은 알 수 없음)'
        if timing.exists():
            with timing.open(encoding='utf-8-sig',newline='') as f:rows=list(csv.DictReader(f))
            if len(rows)!=len(self.index.numbers) or [int(r['frame']) for r in rows]!=self.index.numbers:raise ValueError('프레임 시각표와 UART 기록이 일치하지 않습니다.')
            times=np.asarray([float(r['elapsed_s']) for r in rows])
            if not np.isfinite(times).all() or times[0]<0 or np.any(np.diff(times)<0):raise ValueError('프레임 시각표가 올바르지 않습니다.')
            self.times=times;self.timing_basis='프레임 수신 호스트 시각 (영상과 공통 시간축)'
        self.duration=float(self.times[-1]);self.labels=Labels(self.work/'annotations.jsonl')
        source_labels=self.path.parent/'annotations.jsonl'
        if source_labels.is_file() and not self.labels.path.exists():shutil.copy2(source_labels,self.labels.path)
        self.events=[]
        for name in ('fall_events.jsonl',):
            source=self.path.parent/name
            if source.exists():
                mapping={number:float(at) for number,at in zip(self.index.numbers,self.times)}
                for line in source.read_text(encoding='utf-8').splitlines():
                    if line.strip():
                        event=json.loads(line);at=mapping.get(int(event['frame']))
                        if at is not None:self.events.append(dict(event,elapsed_s=at))
        self.preview=None;self.last_preview=-1
        self.training=[]
        commands=self.path.parent/'background_commands.jsonl'
        if commands.is_file():self.training=[json.loads(line) for line in commands.read_text(encoding='utf-8').splitlines() if line.strip()]
    def preview_at(self,seconds):
        current=self.path.stat()
        if self.source_stat!=(current.st_size,current.st_mtime_ns):raise ValueError('원본 기록이 변경되었습니다. 다시 열어주세요.')
        i=int(np.searchsorted(self.times,seconds,side='right')-1)
        if i<0:return None
        if self.preview is None:self.preview=Engine(self.meta,self.work/'background')
        # Seeking is display-only; a short contiguous heat block forms the map.
        if i!=self.last_preview:
            self.preview.reflection.break_stream()
            frames=[self.index.frame(j) for j in range(max(0,i-4),i+1)]
            for frame in frames:self.preview.reflection.update(frame['frame'],frame['heat'])
            self.last_preview=i
        frame = self.index.frame(i)
        room = self.preview.room_points(self.preview.mask.filter_motion(frame['points']))
        return dict(index=i,frame=frame['frame'],elapsed_s=float(self.times[i]),room=room,
                    point_views=self.preview.point_views(frame['points'], room),engine=self.preview,stale=seconds-self.times[i]>1.)
    def analyse(self,cancel,progress):
        config=dict(version=VERSION,algorithm=algorithm_id(),source_sha256=self.sha,metadata=self.meta,
                    backgrounds={p.name:digest(p) for p in sorted((self.work/'background').glob('*')) if p.is_file()})
        initial=self.path.parent/'background_initial'
        config['training_commands']=self.training
        config['initial_backgrounds']={p.name:digest(p) for p in sorted(initial.glob('*')) if p.is_file()} if initial.is_dir() else None
        key=hashlib.sha256(json.dumps(config,sort_keys=True,ensure_ascii=False).encode()).hexdigest()[:12]
        out=self.work/('analysis_'+key);out.mkdir(exist_ok=True)
        background=self.work/'background'
        if initial.is_dir() or self.training:
            baseline_source = initial if initial.is_dir() else background
            background=out/'background_replay';background.mkdir(exist_ok=True)
            for name in BACKGROUND_FILES:
                target=background/name
                if (baseline_source/name).is_file():shutil.copy2(baseline_source/name,target)
                else:target.unlink(missing_ok=True)
        engine=Engine(self.meta,background);features=[];events=[]
        commands = {}
        for entry in self.training:
            commands.setdefault(entry['frame'], []).append(entry['command'])
        for i,at in enumerate(self.times):
            if cancel.is_set():raise InterruptedError('분석 취소')
            frame=self.index.frame(i)
            for command in commands.get(frame['frame'], ()):
                engine.change_background(command)
            result=engine.process(frame,at);features.append(result['feature']);events.extend(result['events'])
            if i%50==0:progress(i,len(self.times))
        if digest(self.path)!=self.sha:raise ValueError('분석 중 원본이 변경되어 결과를 저장하지 않았습니다.')
        with (out/'features.csv').open('w',newline='',encoding='utf-8-sig') as f:
            writer=csv.DictWriter(f,fieldnames=FEATURES);writer.writeheader();writer.writerows(features)
        (out/'detected_events.jsonl').write_text(''.join(json.dumps(e,ensure_ascii=False)+'\n' for e in events),encoding='utf-8')
        atomic_json(out/'analysis.json',dict(config=config,frames=len(features),events=len(events),frame_gaps=engine.total_gaps,timing_basis=self.timing_basis,background_source=self.background_source,status='complete'))
        return features,events,out

@dataclass
class HourBoundary:
    folder: Path
    origin: float
    raw_frames: int
    dropped: int
    checksum: str


def local_hour(now):
    return now.astimezone().replace(minute=0, second=0, microsecond=0)


def segment_folder(first, hour):
    # GUI captures use root/YYYY/MM/DD/session. Preserve other callers' chosen root.
    root = first.parent
    if (root.name.isdigit() and root.parent.name.isdigit() and root.parent.parent.name.isdigit()
            and len(root.parent.parent.name) == 4):
        root = root.parents[2] / hour.strftime("%Y/%m/%d")
    path = root / hour.strftime("%Y%m%d%H%M%S_%f")
    if path.exists():
        path = path.with_name(path.name + "_" + uuid.uuid4().hex[:8])
    path.mkdir(parents=True, exist_ok=False)
    return path


def open_raw_files(stack, folder):
    raw = stack.enter_context((folder/'uart.bin').open('xb'))
    timing = stack.enter_context((folder/'frame_times.csv').open('x', newline='', encoding='utf-8'))
    writer = csv.DictWriter(timing, fieldnames=('frame','elapsed_s','received_utc'))
    writer.writeheader()
    return raw, timing, writer


def open_analysis_files(stack, folder, columns):
    features = stack.enter_context((folder/'features.csv').open('x', newline='', encoding='utf-8-sig'))
    events = stack.enter_context((folder/'fall_events.jsonl').open('x', encoding='utf-8'))
    writer = csv.DictWriter(features, fieldnames=columns)
    writer.writeheader()
    return features, events, writer


class LiveCapture:
    def __init__(self,port,pose,bed,folder,title='',link_factory=None,*,reuse_background=True,
                 background_source=None,engine_factory=Engine,feature_columns=FEATURES,include_views=True,
                 allow_ram=True, checked_raw=False, profile_name="profile_tracking.cfg"):
        self.engine_factory=engine_factory;self.feature_columns=feature_columns;self.include_views=include_views
        self.allow_ram = allow_ram
        self.checked_raw = checked_raw
        self.port=port;self.pose=validate(pose);self.zone=bed_from(bed);self.folder=Path(folder);self.folder.mkdir(parents=True,exist_ok=False)
        self.stop=threading.Event();self.commands=queue.Queue();self.frames=queue.Queue(maxsize=256);self.messages=queue.Queue();self.latest=queue.Queue(maxsize=2)
        self.started=time.monotonic();self.total=0;self.dropped=0;self.error=None;self.stop_warning=None;self.stop_confirmed=False;self.link_factory=link_factory
        self.iq_frames = 0
        self.last_packet_elapsed = self.last_iq_elapsed = None
        self.profile_name=profile_name
        profile=(HERE/profile_name).read_text(encoding='utf-8')
        self.meta=dict(fall_lab_version=VERSION,title=title,port=port,started_utc=stamp(),radar_pose=self.pose,bed_zone=asdict(self.zone) if self.zone else None,
                       profile=profile,profile_sha256=digest(HERE/profile_name),frame_period_s=.1,range_step_m=RANGE_STEP,
                       complex_layout='range FFT zero-Doppler complex TLV8, 12 channels; not raw ADC',timing_basis='host monotonic seconds from experiment start')
        self.meta['iq_transport'] = 'RAW1' if checked_raw else 'bridge'
        atomic_json(self.folder/'metadata.json',self.meta)
        background = self.folder/'background'
        background.mkdir()
        if reuse_background:
            copy_background(background, background_source)
        copy_background(self.folder/'background_initial', background)
        self.labels=Labels(self.folder/'annotations.jsonl')
        self.reader=threading.Thread(target=self.read,daemon=True);self.processor=threading.Thread(target=self.process,daemon=True)
    def begin(self):self.processor.start();self.reader.start()
    def elapsed(self):return time.monotonic()-self.started
    def alive(self):return self.reader.is_alive() or self.processor.is_alive()
    def read(self):
        link=None
        ready=False
        raw_enabled=False
        try:
            from ti_rom_loader import Link
            from combined_transport import start_demo,configure
            from tracking import parse
            link=(self.link_factory or Link)(self.port)
            self.messages.put(('status','HRS 연결 / 기존 펌웨어 확인 중'))
            if self.checked_raw:
                from patient_server.collector import command, wait_for_bridge
                from patient_server.raw_capture import Assembler
                if not wait_for_bridge(link, self.stop):
                    return
                link.status.clear()
                link.cmd('MODE:PRODUCT')
                link.pump(.4)
                if b'PRODUCT_MODE_READY' not in link.status:
                    raise RuntimeError('설치된 HRS 펌웨어에서 원신호 모드 응답 없음')
                assembler = Assembler()
            else:
                start_demo(link,self.stop,lambda text:self.messages.put(('status',text)),allow_ram=self.allow_ram)
            if self.stop.is_set():return
            ready=True
            self.messages.put(('status','레이더 측정 설정 적용 중'))
            configure(link,self.profile_name,stop=self.stop)
            if self.stop.is_set():return
            if self.checked_raw:
                command(link, 'rawCapture 1')
                raw_enabled=True
            self.messages.put(('status','측정 시작 · 첫 I/Q 원신호 대기'))
            pending=bytearray();last=time.monotonic()
            first = self.folder
            origin = 0.
            started_utc = datetime.fromisoformat(self.meta['started_utc'])
            hour = local_hour(started_utc)
            checksum = hashlib.sha256()
            first_frame = first_drop = 0
            with ExitStack() as files:
                raw, timing, writer = open_raw_files(files, first)
                flushed=time.monotonic();previous=None
                while not self.stop.is_set():
                    link.pump(.01)
                    if self.checked_raw:
                        # Channel 2 carries PM1; assemble and verify original TI packets from channel 3.
                        link.data.clear()
                        received_at = datetime.now(timezone.utc)
                        next_hour = local_hour(received_at)
                        while link.raw:
                            received = assembler.feed(link.raw.popleft())
                            if received is not None:
                                if next_hour != hour:
                                    dest = segment_folder(first, next_hour)
                                    origin = self.elapsed() - (received_at - next_hour).total_seconds()
                                    atomic_json(dest/'metadata.json', dict(self.meta,
                                        started_utc=next_hour.astimezone(timezone.utc).isoformat(),
                                        continuous_session=first.name))
                                    files.close()
                                    boundary = HourBoundary(dest, origin, self.total-first_frame,
                                                            self.dropped-first_drop, checksum.hexdigest())
                                    while self.processor.is_alive():
                                        try:
                                            self.frames.put(boundary, timeout=.1)
                                            break
                                        except queue.Full:
                                            continue
                                    else:
                                        raise RuntimeError('저장 처리 중단')
                                    raw, timing, writer = open_raw_files(files, dest)
                                    hour, checksum = next_hour, hashlib.sha256()
                                    first_frame, first_drop = self.total, self.dropped
                                checksum.update(received[1])
                                raw.write(received[1])
                                pending.extend(received[1])
                    else:
                        raw.write(link.data)
                        pending.extend(link.data)
                        link.data.clear()
                    for frame in parse(pending,recover=True):
                        if previous is not None and not 1<=((frame['frame']-previous)&0xffffffff)<=1000:raise ValueError('센서 프레임 초기화/중복 · 기록을 새로 시작하세요.')
                        previous=frame['frame'];at=self.elapsed();writer.writerow(dict(frame=frame['frame'],elapsed_s=at-origin,received_utc=stamp()));self.total+=1;last=time.monotonic()
                        self.last_packet_elapsed = at
                        if frame['heat'] is not None:
                            self.last_iq_elapsed = at
                            self.iq_frames += 1
                            if self.iq_frames == 1:
                                self.messages.put(('status','I/Q 원신호 수신 중 · 수집 파일 저장 중'))
                        try:self.frames.put_nowait((at,frame))
                        except queue.Full:self.dropped+=1
                    if time.monotonic()-flushed>=1:raw.flush();timing.flush();flushed=time.monotonic()
                    if time.monotonic()-last>5:raise TimeoutError('5초 동안 레이더 패킷 없음 · 새 실험으로 재시작하세요.')
        except Exception as error:self.error=str(error);self.messages.put(('error',str(error)))
        finally:
            if link:
                if ready or self.allow_ram:
                    try:
                        link.cli.clear();link.cmd('C:sensorStop');deadline=time.monotonic()+2
                        while time.monotonic()<deadline:
                            link.pump(.02)
                            if b'Done' in link.cli:self.stop_confirmed=True;break
                        if not self.stop_confirmed:self.stop_warning='sensorStop 응답 미확인 · 센서 정지 상태 확인 필요'
                    except Exception as error:self.stop_warning='센서 정지 오류: '+str(error)
                if raw_enabled:
                    try:
                        command(link, 'rawCapture 0', 2)
                    except (OSError, RuntimeError, TimeoutError) as error:
                        notes = (self.stop_warning, '원신호 종료 응답 미확인: '+str(error))
                        self.stop_warning = ' · '.join(note for note in notes if note)
                try:link.close()
                except Exception as error:self.error=self.error or str(error);self.messages.put(('error','포트 종료 오류: '+str(error)))
            while self.processor.is_alive():
                try:self.frames.put(None,timeout=.1);break
                except queue.Full:continue
    def process(self):
        count=0;events=0
        origin = 0.
        raw_before = dropped_before = 0
        try:
            engine=self.engine_factory(self.meta,self.folder/'background')
            with ExitStack() as files:
                f, log, writer = open_analysis_files(files, self.folder, self.feature_columns)
                views = {}
                while True:
                    item=self.frames.get()
                    if item is None:break
                    if isinstance(item, HourBoundary):
                        files.close()
                        old = self.folder
                        dest = item.folder
                        copy_background(dest/'background_initial', engine.background)
                        copy_background(dest/'background', engine.background)
                        engine.background = dest/'background'
                        for detector in (engine.mask, engine.occupancy, engine.reflection, engine.height_fall):
                            detector.path = engine.background / detector.path.name
                        atomic_json(old/'capture_result.json', dict(state='complete', error=None,
                            raw_frames=item.raw_frames, analysed_frames=count, events=events,
                            analysis_queue_drops=item.dropped, source_sha256=item.checksum,
                            ended_utc=json.loads((dest/'metadata.json').read_text())['started_utc'],
                            continued_in=dest.name))
                        self.folder, origin = dest, item.origin
                        raw_before += item.raw_frames
                        dropped_before += item.dropped
                        count = events = 0
                        self.labels = Labels(dest/'annotations.jsonl')
                        f, log, writer = open_analysis_files(files, dest, self.feature_columns)
                        self.messages.put(('segment', str(dest)))
                        continue
                    at, frame = item
                    while True:
                        try:
                            command = self.commands.get_nowait()
                        except queue.Empty:
                            break
                        try:
                            engine.change_background(command)
                        except (OSError, ValueError) as error:
                            if command == 'reset_background':
                                self.messages.put(('background_reset_failed', str(error)))
                            else:
                                self.messages.put(('status', f'빈방 학습 시작 실패 · {error}'))
                            continue
                        views = {}
                        entry = dict(command=command, frame=frame['frame'], elapsed_s=at-origin)
                        with (self.folder/'background_commands.jsonl').open('a', encoding='utf-8') as commands:
                            commands.write(json.dumps(entry)+'\n')
                        if command == 'reset_background':
                            self.messages.put(('background_reset', at))
                    result=engine.process(frame,at);writer.writerow(dict(result['feature'], elapsed_s=at-origin));count+=1
                    if result.get('training_error'):
                        self.messages.put(('training_error', result['training_error']))
                    if result['height_profile_learned'] and self.engine_factory is Engine:
                        detector=engine.height_fall
                        try:
                            detector.save_profile(HERE/'point_height_baseline.json', detector.profile)
                        except OSError as error:
                            self.messages.put(('status', f'현재 실험에 빈방 점 기준 적용 · 다음 실험용 저장 실패: {error}'))
                    if self.include_views:
                        if result['map_updated'] or engine.reflection.power is None or not views:
                            views={True:engine.reflection_view(True),False:engine.reflection_view(False)}
                        result['views']=views;result['floor_xyz']=engine.reflection.grid.xyz[engine.reflection.floor_cells].copy()
                    for event in result['events']:log.write(json.dumps(dict(event, elapsed_s=event['elapsed_s']-origin),ensure_ascii=False)+'\n');events+=1
                    if result['events']:self.messages.put(('events',result['events']))
                    if count%10==0:f.flush();log.flush()
                    result['elapsed_s']=at
                    try:self.latest.put_nowait(result)
                    except queue.Full:
                        self.latest.get_nowait();self.latest.put_nowait(result)
        except Exception as error:self.error=str(error);self.stop.set();self.messages.put(('error',str(error)))
        finally:
            try:atomic_json(self.folder/'capture_result.json',dict(state='failed' if self.error else 'complete',error=self.error,raw_frames=self.total-raw_before,analysed_frames=count,analysis_queue_drops=self.dropped-dropped_before,events=events,source_sha256=digest(self.folder/'uart.bin') if (self.folder/'uart.bin').exists() else None,sensor_stop_confirmed=self.stop_confirmed,sensor_stop_warning=self.stop_warning,ended_utc=stamp()))
            except Exception as error:self.error=str(error);self.messages.put(('error','수집 결과 파일 저장 실패: '+str(error)))
            self.messages.put(('done',None))
