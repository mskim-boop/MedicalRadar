"""Trailing 60-second means of new valid estimates; no imputation."""
from collections import deque
import math

class MinuteAverage:
 def __init__(self):self.clear()
 def clear(self):self.rows=deque();self.started=None;self.last_id=None
 def add(self,now,heart,breath,identity=None):
  if identity is not None and identity==self.last_id:return
  self.last_id=identity
  if self.started is None:self.started=now
  clean=lambda x:float(x) if x is not None and math.isfinite(x) and x>0 else None
  self.rows.append((now,clean(heart),clean(breath)))
 def view(self,now):
  while self.rows and self.rows[0][0]<=now-60:self.rows.popleft()
  elapsed=min(60,max(0,now-self.started)) if self.started is not None else 0
  result=dict(ready=elapsed>=60,elapsed_s=elapsed,total=len(self.rows))
  for col,key in ((1,'hr'),(2,'rr')):
   valid=[(row[0],row[col]) for row in self.rows if row[col] is not None]
   age=now-valid[-1][0] if valid else None
   result[key+'_valid']=len(valid)
   result[key+'_age_s']=age
   result[key+'_mean']=sum(v for _,v in valid)/len(valid) if valid else None
   result[key+'_display']=result[key+'_mean'] if result['ready'] and age is not None and age<=2 else None
  return result
