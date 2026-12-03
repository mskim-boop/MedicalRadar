"""Experimental reflection-cluster tracking and selected-target phase analysis."""
import struct
from collections import deque
import numpy as np
MAGIC=bytes.fromhex('0201040306050807')
SLOPE=int(78*(1<<26)/(2.7e3*900))*(2.7e3*900)/(1<<26)*1e12
RANGE_STEP=299792458*6250000/(2*SLOPE*128)
ANT=np.array([[tx[0]+rx[0],tx[1]+rx[1]] for tx in [(0,0),(2,2),(0,2)] for rx in [(1,1),(1,0),(0,1),(0,0)]])

def parse(buf, *, recover=False):
 frames=[]
 while True:
  i=buf.find(MAGIC)
  if i<0:
   if len(buf)>7:del buf[:-7]
   break
  if i:del buf[:i]
  if len(buf)<40:break
  _,version,total,platform,frame,cycles,n,ntlv,sub=struct.unpack_from('<8s8I',buf)
  if not 40<=total<=65536 or ntlv>16:del buf[0];continue
  if len(buf)<total:break
  raw=bytes(buf[:total])
  try:
   decoded=_decode_packet(raw,frame,n,ntlv)
  except ValueError:
   if not recover:
    del buf[:total]
    raise
   # The broken packet length may include the next packet's header.
   del buf[:len(MAGIC)]
   continue
  del buf[:total]
  frames.append(decoded)
 return frames


def _decode_packet(raw,frame,n,ntlv):
 total=len(raw);pos=40;points=np.empty((0,4));heat=None
 for _ in range(ntlv):
  if pos+8>total:raise ValueError('Truncated TLV')
  typ,length=struct.unpack_from('<II',raw,pos);pos+=8
  if pos+length>total:raise ValueError('TLV length')
  if typ==1:
   if length!=n*16:raise ValueError('Point count')
   points=np.frombuffer(raw,dtype='<f4',count=n*4,offset=pos).reshape(n,4).copy()
   if not np.isfinite(points).all():raise ValueError('Nonfinite coordinates')
  if typ==8:
   if length!=128*12*4:raise ValueError('Expected 128 range bins / 12 virtual antennas')
   a=np.frombuffer(raw,dtype='<i2',count=128*12*2,offset=pos).reshape(128,12,2)
   heat=a[:,:,1].astype(float)+1j*a[:,:,0].astype(float)
  pos+=length
 return dict(frame=frame,points=points,heat=heat,raw=raw)


class Tracker:
 def __init__(self):self.tracks={};self.next_id=1
 def update(self,points):
  p=points[:,:3];p=p[(np.linalg.norm(p,axis=1)<3.5)&(p[:,1]>.3)&(abs(p[:,0])<2)&(abs(p[:,2])<2)]
  groups=[];todo=set(range(len(p)))
  while todo:
   group=[todo.pop()];front=list(group)
   while front:
    i=front.pop();near=[j for j in todo if np.linalg.norm(p[j]-p[i])<.35]
    todo.difference_update(near);group.extend(near);front.extend(near)
   if len(group)>=2:groups.append((p[group].mean(0),len(group)))
  groups=sorted(groups,key=lambda g:g[1],reverse=True)[:8]
  for tr in self.tracks.values():tr['miss']+=1;tr['ambiguous']=False
  pairs=sorted((float(np.linalg.norm(tr['pos']-g[0])),id,j) for id,tr in self.tracks.items() for j,g in enumerate(groups))
  used=set();assigned=set()
  for d,id,j in pairs:
   if d>.55 or id in assigned or j in used:continue
   tr=self.tracks[id];tr['motion']=float(np.linalg.norm(groups[j][0]-tr['pos']));tr['pos']=.6*tr['pos']+.4*groups[j][0];tr['miss']=0;tr['hits']+=1
   tr['ambiguous']=sum(np.linalg.norm(g[0]-tr['pos'])<.55 for g in groups)>1
   assigned.add(id);used.add(j)
  for j,(pos,count) in enumerate(groups):
   if j not in used:
    self.tracks[self.next_id]=dict(pos=pos,hits=1,miss=0,motion=0.,ambiguous=False);self.next_id+=1
  self.tracks={id:t for id,t in self.tracks.items() if t['miss']<10}
  return {id:t for id,t in self.tracks.items() if t['hits']>=5 and t['miss']==0}

def nearest_track(active):
    """Choose the nearest unambiguous centroid in sensor coordinates."""
    valid = (key for key, track in active.items() if not track['ambiguous'])
    return min(valid, key=lambda key: (np.linalg.norm(active[key]['pos']), key), default=None)


class VitalPhase:
    """Keep independent phase paths across adjacent ranges and virtual channels."""
    def __init__(self, distance=None):
        self.distance = distance
        self.samples = deque(maxlen=400)
        self.last_frame = None
        self.status = '복소 위상 누적 준비'
        ranges = np.arange(128)*RANGE_STEP
        self.bins = (np.flatnonzero((ranges>=.4)&(ranges<=3.5)) if distance is None
                     else np.flatnonzero(abs(ranges-distance)<=1.5*RANGE_STEP))

    def add(self, frame, heat):
        if heat is None or (self.last_frame is not None and ((frame-self.last_frame)&0xffffffff) != 1):
            self.samples.clear()
        self.last_frame = frame
        if heat is None:
            return
        z = heat[self.bins]
        noise = np.median(abs(heat[2:]), axis=0)
        snr = 20*np.log10((abs(z)+1e-9)/(noise+1e-9))
        self.samples.append((z, snr))
        self.status = f'위상 {len(self.samples)/10:.1f}/40초 · 다중 거리/채널'

    def ranked_phase(self):
        z = np.asarray([v[0] for v in self.samples])
        if len(z)<50:
            return None
        recent = z[-50:]
        snr = np.median([v[1] for v in list(self.samples)[-50:]], axis=0)
        steps = abs(np.angle(z[1:]*z[:-1].conj()))
        cv = np.std(abs(recent),axis=0)/np.maximum(np.mean(abs(recent),axis=0),1e-9)
        good = (snr>8)&(np.max(steps[-49:],axis=0)<2.8)&(cv<.7)&(np.mean(steps>=2.8,axis=0)<.01)
        rank = snr-10*cv-4*np.quantile(steps,.95,axis=0)
        return z, good, rank

    def paths(self, limit=6):
        quality = self.ranked_phase()
        if quality is None:
            return []
        z, good, rank = quality
        paths = []
        for row in np.argsort(np.max(np.where(good,rank,-np.inf),axis=1))[::-1]:
            channels = np.argsort(np.where(good[row],rank[row],-np.inf))[::-1]
            paths.extend((self.bins[row]*RANGE_STEP, int(c), np.unwrap(np.angle(z[:,row,c])))
                         for c in channels[:3] if good[row,c])
            if len(paths)>=limit:
                break
        return paths[:limit]

    def nearby_paths(self, distance):
        quality = self.ranked_phase()
        if quality is None:
            return []
        z, good, rank = quality
        nearby = abs(self.bins * RANGE_STEP - distance) <= 1.5 * RANGE_STEP + 1e-8
        rows, channels = np.nonzero(good & nearby[:, None])
        order = np.argsort(rank[rows,channels])[::-1]
        return [(self.bins[rows[i]] * RANGE_STEP, int(channels[i]),
                 np.unwrap(np.angle(z[:,rows[i],channels[i]]))) for i in order]

    def result(self):
        if not self.samples:
            return np.array([]), np.array([])
        z = np.asarray([v[0] for v in self.samples])
        row, channel = np.unravel_index(np.argmax(np.mean(abs(z)**2,axis=0)),z.shape[1:])
        return np.arange(len(z))*.1, np.unwrap(np.angle(z[:,row,channel]))
