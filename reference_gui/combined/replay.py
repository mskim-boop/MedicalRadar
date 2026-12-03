"""Stream saved combined UART frames without opening a serial port."""
from pathlib import Path
from tracking import parse


def saved_frames(path, period=.1, start=0.):
    pending = bytearray()
    first = None
    with Path(path).open('rb') as stream:
        while chunk := stream.read(65536):
            pending.extend(chunk)
            for frame in parse(pending):
                if first is None:
                    first = frame['frame']
                elapsed = ((frame['frame']-first)&0xffffffff)*period
                if elapsed > 7*86400:
                    raise ValueError('기록 중 센서 프레임 번호가 초기화되었습니다.')
                if elapsed >= start:
                    yield elapsed,frame

class CaptureIndex:
    """Index complete packets once, then read any frame directly."""
    def __init__(self,path,period=.1):
        self.path=Path(path)
        self.offsets=[]
        self.numbers=[]
        self.period=period
        pending=bytearray()
        size=self.path.stat().st_size
        with self.path.open('rb') as stream:
            while stream.tell()<size:
                pending.extend(stream.read(min(65536,size-stream.tell())))
                original=bytes(pending)
                base=stream.tell()-len(original)
                search=0
                for frame in parse(pending,recover=True):
                    found=original.find(frame['raw'],search)
                    if found<0:
                        raise ValueError('프레임 위치를 찾지 못했습니다.')
                    self.offsets.append(base+found)
                    self.numbers.append(frame['frame'])
                    search=found+len(frame['raw'])
        if not self.offsets:
            raise ValueError('완전한 HRS 통합 프레임이 없습니다.')
        self.times=[((n-self.numbers[0])&0xffffffff)*period for n in self.numbers]
        if any(b<a or b>7*86400 for a,b in zip(self.times,self.times[1:])):
            raise ValueError('프레임 시간이 역행하거나 센서가 재시작된 기록입니다.')
        self.duration=self.times[-1]

    def frame(self,index):
        import struct
        with self.path.open('rb') as stream:
            stream.seek(self.offsets[index])
            header=stream.read(40)
            if len(header)!=40:
                raise ValueError('파일이 변경되었거나 프레임 헤더가 손상됐습니다.')
            total=struct.unpack_from('<I',header,12)[0]
            if not 40<=total<=65536:
                raise ValueError('프레임 크기가 올바르지 않습니다.')
            data=header+stream.read(total-40)
        frames=parse(bytearray(data))
        if not frames:
            raise ValueError('파일이 변경되었거나 프레임이 손상됐습니다.')
        return frames[0]
