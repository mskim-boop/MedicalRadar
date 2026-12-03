"""Sensor x-right/y-forward/z-up to room coordinates, metres/degrees."""
import numpy as np
FIELDS=('x','y','z','yaw','pitch','roll')
DEFAULT=dict.fromkeys(FIELDS,0.)

def validate(values):
 p={k:float(values[k]) for k in FIELDS}
 if not all(np.isfinite(v) for v in p.values()):raise ValueError('유한한 숫자로 입력하세요.')
 if any(abs(p[k])>1000 for k in ('x','y','z')):raise ValueError('위치는 ±1000m 안에서 입력하세요.')
 if any(abs(p[k])>360 for k in ('yaw','pitch','roll')):raise ValueError('각도는 ±360° 안에서 입력하세요.')
 return p

def rotation(p):
 yaw,pitch,roll=np.deg2rad([-p['yaw'],p['pitch'],p['roll']])
 c,s=np.cos(yaw),np.sin(yaw);rz=np.array([[c,-s,0],[s,c,0],[0,0,1]])
 c,s=np.cos(pitch),np.sin(pitch);rx=np.array([[1,0,0],[0,c,-s],[0,s,c]])
 c,s=np.cos(roll),np.sin(roll);ry=np.array([[c,0,s],[0,1,0],[-s,0,c]])
 return rz@rx@ry

def transform(points,p):
 points=np.asarray(points,dtype=float).reshape(-1,3)
 return points@rotation(p).T+np.array([p['x'],p['y'],p['z']])
