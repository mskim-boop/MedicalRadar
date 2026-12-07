import sys,time,struct,json,argparse
from pathlib import Path
import serial
if sys.stdout is not None:sys.stdout.reconfigure(encoding='utf-8')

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
 def read(self,n,timeout=3):
  end=time.monotonic()+timeout
  while len(self.cli)<n and time.monotonic()<end:self.pump(once=True)
  if len(self.cli)<n:raise TimeoutError(f'Need {n} bytes; got {self.cli.hex()}; bridge {self.status[-200:]!r}')
  v=bytes(self.cli[:n]);del self.cli[:n];return v
 def response(self,timeout=3):
  n=int.from_bytes(self.read(2,timeout),'big')
  if not 2<=n<=4096:raise ValueError(f'Invalid ROM response length {n}')
  b=self.read(n-1,timeout)
  if sum(b[1:])&255 != b[0]:raise ValueError('ROM checksum mismatch')
  return b[1:]
 def packet(self,payload):
  b=b'\xaa'+struct.pack('>H',len(payload)+2)+bytes([sum(payload)&255])+payload
  for i in range(0,len(b),110):self.cmd('H:'+b[i:i+110].hex())
 def ack(self,payload,timeout=3):
  self.packet(payload);r=self.response(timeout)
  if r!=b'\x00\xcc':raise ValueError(f'Expected ACK: {r.hex()}')
 def boot(self):
  self.cmd('DATA_BAUD:921600');self.pump(.3)
  self.cmd('BOOT_FLASH');self.pump(1);self.cli.clear()
  self.cmd('BREAK');print('BREAK response',self.response().hex(),flush=True)
  self.ack(b'\x20');print('PING ACK',flush=True)
 def close(self):self.s.close()

if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('--probe',action='store_true');p.add_argument('--ram-image');p.add_argument('--out',default='work/adc_ram_test');a=p.parse_args()
 l=Link()
 try:
  l.boot()
  l.packet(b'\x23');print('STATUS',l.response().hex(),flush=True)
  l.ack(b'\x2f');print('VERSION',l.response().hex(),flush=True)
  if a.ram_image:
   b=Path(a.ram_image).read_bytes()
   l.ack(b'\x21'+struct.pack('>4I',len(b),4,4,0),10)
   l.packet(b'\x23');status=l.response();print('OPEN RAM',status.hex(),flush=True)
   if status not in (b'\x40',b'\x40\x00\x00\x00'):raise RuntimeError('RAM OPEN failed')
   for i in range(0,len(b),96):
    l.ack(b'\x26'+b[i:i+96],10)
    if i%24000==0:print(f'RAM {i}/{len(b)}',flush=True)
   print('All RAM chunks acknowledged',flush=True)
   l.ack(b'\x22'+struct.pack('>I',4),10)
   print('RAM CLOSE ACK; capturing application UART',flush=True)
   l.pump(20)
   out=Path(a.out);out.mkdir(parents=True,exist_ok=True)
   (out/'cli_and_adc.bin').write_bytes(l.cli);(out/'data_uart.bin').write_bytes(l.data);(out/'bridge_status.txt').write_bytes(l.status)
   print('UART bytes',len(l.cli),'data bytes',len(l.data),flush=True)
   print(l.cli.split(b'R8IQ')[0].decode(errors='replace'),flush=True)
 finally:l.close()
