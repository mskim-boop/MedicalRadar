"""USB R8BR measurement transport and command replies."""
import struct
import time

import serial


class Link:
 def __init__(self,port='COM4',*,exclusive=None):
  self.s=serial.Serial(port=None,baudrate=921600,timeout=.02,write_timeout=2,exclusive=exclusive)
  self.s.dtr=False;self.s.rts=False;self.s.port=port;self.s.open()
  self.buf=bytearray();self.cli=bytearray();self.data=bytearray();self.status=bytearray()

 def cmd(self,s):self.s.write((s+'\n').encode())

 def pump(self,seconds=.002,once=False):
  end=time.monotonic()+seconds
  while time.monotonic()<end:
   self.buf.extend(self.s.read(max(1,self.s.in_waiting)))
   while len(self.buf)>=11:
    k=self.buf.find(b'R8BR')
    if k<0:del self.buf[:-3];break
    if k:del self.buf[:k]
    if len(self.buf)<11:break
    ch,n,seq=struct.unpack_from('<BHI',self.buf,4)
    if ch>2 or n>1024:del self.buf[0];continue
    if len(self.buf)<11+n:break
    [self.status,self.cli,self.data][ch].extend(self.buf[11:11+n]);del self.buf[:11+n]
   if once:break

 def close(self):self.s.close()


def command(link,text,timeout=6):
    link.cli.clear();link.cmd('C:'+text);until=time.monotonic()+timeout
    while time.monotonic()<until:
        link.pump(.02)
        if b'Error' in link.cli or b'not recognized' in link.cli:raise RuntimeError('firmware rejected '+text+': '+bytes(link.cli[-180:]).decode(errors='replace'))
        if b'Done' in link.cli and text.encode() in link.cli:return bytes(link.cli)
    raise TimeoutError('no firmware reply: '+text)
