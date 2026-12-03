"""Live VMD candidate estimation; GPL-3.0, adapted from upstream MATLAB VMD."""
import numpy as np
from scipy import signal

def vmd(x,alpha=5000,K=3,tol=1e-6):
    # Even length is required by the MATLAB mirroring/reconstruction indexing.
    x=np.asarray(x)[:len(x)//2*2]; n=len(x)
    f=np.r_[x[:n//2][::-1],x,x[n//2:][::-1]]; T=len(f)
    freq=np.arange(T)/T-.5
    fh=np.fft.fftshift(np.fft.fft(f));fh[:T//2]=0
    u=np.zeros((K,T),complex); omega=np.arange(K)*.5/K
    total=np.zeros(T,complex)
    for iteration in range(499):
        old=u.copy()
        total=old[-1]+total-old[0]
        for k in range(K):
            if k:total=u[k-1]+total-old[k]
            u[k]=(fh-total)/(1+alpha*(freq-omega[k])**2)
            power=abs(u[k,T//2:])**2
            omega[k]=np.dot(freq[T//2:],power)/max(power.sum(),1e-30)
        if np.sum(abs(u-old)**2)/T < tol:break
    full=np.zeros_like(u);full[:,T//2:]=u[:,T//2:]
    full[:,np.arange(T//2,0,-1)]=np.conj(u[:,T//2:])
    full[:,0]=np.conj(full[:,-1])
    modes=np.fft.ifft(np.fft.ifftshift(full,axes=1),axis=1).real[:,T//4:3*T//4]
    return modes,omega,iteration+1


def estimate(window, distance):
    phase, amplitude, range_snr, step = window[:, 1:].T
    prefix = f'VMD · {distance:.2f} m'
    if np.median(range_snr[-100:]) <= 8:
        return f'{prefix} · weak reflection'
    if np.max(step[-100:]) > 2.8 or np.std(amplitude[-100:]) / max(np.mean(amplitude[-100:]), 1e-9) > .7:
        return f'{prefix} · motion, waiting'
    return estimate_phase(phase, prefix)


def estimate_phase(phase, prefix, fs=20):
    heart, breathing, reason = phase_candidates(phase, fs)
    hr = f'{heart * 60:.0f} BPM' if heart else '--'
    rr = f'{breathing * 60:.0f} /min' if breathing else '--'
    return f'{prefix}   Heart candidate {hr}   Breathing candidate {rr}' + (f' · {reason}' if reason else '')


def phase_candidates(phase, fs=20, include_candidate=False):
    def result(hr, rr, reason, ambiguous=None):
        base=(hr,rr,reason)
        return base+(ambiguous,) if include_candidate else base
    x = signal.detrend(phase)
    x = signal.sosfiltfilt(signal.butter(2, [.1, 2], fs=fs, btype='bandpass', output='sos'), x)
    if np.std(x) < 1e-8:
        return result(None, None, '위상 변화 부족')
    modes, centers, _ = vmd(x / np.std(x), alpha=5000*(fs/20)**2)
    def candidate(band, threshold):
        valid = np.flatnonzero((centers * fs >= band[0]) & (centers * fs <= band[1]))
        if not len(valid):
            return None, '대역 내 VMD 모드 없음'
        mode = modes[valid[np.argmax(np.var(modes[valid], axis=1))]]
        if np.std(mode) < .01:
            return None, '모드 에너지 부족'
        f, power = signal.periodogram(mode[2*fs:-fs], fs=fs, window='hann', nfft=4096)
        mask = (f >= band[0]) & (f <= band[1])
        peak = np.argmax(power[mask])
        ratio = power[mask][peak] / max(np.median(power[mask]), 1e-20)
        if 10 * np.log10(max(ratio, 1e-20)) < threshold:
            return None, '피크 대비 잡음이 큼'
        return float(f[mask][peak]), ''

    breathing, _ = candidate((.1, .6), 6)
    heart, reason = candidate((.9, 2), 8)
    # Optional second search separates the heart band before decomposition.
    # Harmonic rejection still applies; this is not independent validation.
    secondary=False
    if include_candidate and heart is None:
        high = signal.sosfiltfilt(signal.butter(2, [.8, 2.2], fs=fs, btype='bandpass', output='sos'), x)
        if np.std(high) >= max(1e-8, .01*np.std(x)):
            modes, centers, _ = vmd(high/np.std(high), alpha=5000*(fs/20)**2)
            heart, reason = candidate((.9, 2), 8)
            secondary=heart is not None
    if breathing and heart and any(abs(heart - n * breathing) < .05 for n in range(2, 9)):
        return result(None, breathing, '호흡 고조파와 겹침', heart)
    if secondary:return result(None, breathing, '심박 대역 재탐색 · 검증 필요', heart)
    return result(heart, breathing, reason)
