"""Display the newest TI range-FFT I/Q frame from HRS Wi-Fi captures."""

import argparse
import os
from pathlib import Path
import time
import tkinter as tk
from tkinter import ttk

from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
import numpy as np

from combined.tracking import parse


MAX_READ = 1024 * 1024
LIVE_SECONDS = 4
BACKGROUND = '#101a29'
PLOT = '#0b1421'
TEXT = '#e9f0fa'
MUTED = '#a7b8cd'
GRID = '#293a4f'
I_COLOR = '#64deeb'
Q_COLOR = '#ffb969'


class CaptureTail:
    def __init__(self, folder):
        self.folder = folder
        self.path = None
        self.offset = 0
        self.pending = bytearray()

    def poll(self):
        path = max(self.folder.glob('hrs-wifi-*.bin'), default=None)
        if path is None:
            return None

        try:
            with path.open('rb') as capture:
                stat = os.fstat(capture.fileno())
                new_file = self.path != path or stat.st_size < self.offset
                if new_file or stat.st_size - self.offset > MAX_READ:
                    self.path = path
                    self.offset = max(0, stat.st_size - MAX_READ)
                    self.pending.clear()
                if stat.st_size <= self.offset:
                    return None
                capture.seek(self.offset)
                block = capture.read(min(MAX_READ, stat.st_size - self.offset))
        except FileNotFoundError:
            return None

        self.offset += len(block)
        self.pending.extend(block)
        frames = parse(self.pending, recover=True)
        for frame in reversed(frames):
            if frame['heat'] is not None:
                timestamp = min(stat.st_mtime, time.time()) if new_file else time.time()
                return path, frame, timestamp
        return None


class Viewer:
    def __init__(self, root, folder):
        self.root = root
        self.folder = folder
        self.capture = CaptureTail(folder)
        self.latest = None
        self.antenna = tk.StringVar(value='0')
        self.message = tk.StringVar(value='I/Q 프레임 수신 대기')
        self.details = tk.StringVar(value=str(folder))

        root.title('HRS Wi-Fi I/Q 원신호')
        root.geometry('1080x690')
        root.minsize(800, 520)
        root.configure(background=BACKGROUND)

        header = tk.Frame(root, background=BACKGROUND)
        header.pack(fill='x', padx=28, pady=(22, 12))
        self.label(header, 'HRS Wi-Fi I/Q 원신호', size=22, bold=True).pack(anchor='w')
        self.label(header, 'TI TLV 8 · 레인지 FFT · I/Q 정수값', muted=True).pack(anchor='w')
        controls = tk.Frame(root, background=BACKGROUND)
        controls.pack(fill='x', padx=28, pady=(2, 10))
        self.status = self.label(controls, variable=self.message, size=11, bold=True)
        self.status.pack(side='left')
        ttk.Button(controls, text='저장 폴더 열기', command=self.open_folder).pack(side='right')
        select = ttk.Combobox(controls, width=5, state='readonly', textvariable=self.antenna,
                              values=tuple(str(index) for index in range(12)))
        select.pack(side='right', padx=(9, 18))
        select.bind('<<ComboboxSelected>>', self.update_plot)
        self.label(controls, '가상 안테나', muted=True).pack(side='right')

        figure = Figure(figsize=(10, 5), dpi=100, facecolor=PLOT, layout='constrained')
        self.axes = figure.add_subplot(facecolor=PLOT)
        self.axes.set_xlim(0, 127)
        self.axes.set_ylim(-1, 1)
        self.axes.set_xlabel('Range bin', color=MUTED)
        self.axes.set_ylabel('I / Q value', color=MUTED)
        self.axes.tick_params(colors=MUTED)
        self.axes.grid(color=GRID, linewidth=.7, alpha=.7)
        self.axes.axhline(0, color=MUTED, linewidth=.7, alpha=.5)
        for spine in self.axes.spines.values():
            spine.set_color(GRID)
        self.x = np.arange(128)
        self.line_i, = self.axes.plot([], [], color=I_COLOR, label='I', linewidth=1.6)
        self.line_q, = self.axes.plot([], [], color=Q_COLOR, label='Q', linewidth=1.6)
        self.axes.legend(loc='upper right', ncols=2, facecolor=PLOT,
                         edgecolor=GRID, labelcolor=TEXT)
        self.canvas = FigureCanvasTkAgg(figure, master=root)
        self.canvas.get_tk_widget().pack(fill='both', expand=True, padx=28)
        self.label(root, variable=self.details, muted=True).pack(anchor='w', padx=29, pady=(12, 15))
        self.canvas.draw()
        self.refresh()

    @staticmethod
    def label(parent, text='', *, variable=None, size=10, bold=False, muted=False):
        return tk.Label(parent, text=text, textvariable=variable, background=BACKGROUND,
                        foreground=MUTED if muted else TEXT, anchor='w',
                        font=('Malgun Gothic', size, 'bold' if bold else 'normal'))

    def open_folder(self):
        try:
            os.startfile(self.folder)
        except OSError as error:
            self.details.set(f'저장 폴더를 열 수 없습니다. {error}')

    def update_plot(self, _event=None):
        if self.latest is None:
            return
        path, frame, _timestamp = self.latest
        wave = frame['heat'][:, int(self.antenna.get())]
        self.line_i.set_data(self.x, wave.real)
        self.line_q.set_data(self.x, wave.imag)
        peak = max(1.0, float(np.abs(wave.real).max()), float(np.abs(wave.imag).max()))
        self.axes.set_ylim(-1.08 * peak, 1.08 * peak)
        self.details.set(f'프레임 {frame["frame"]}  ·  {path.name}')
        self.canvas.draw_idle()

    def refresh(self):
        try:
            latest = self.capture.poll()
        except OSError:
            self.message.set('수신 파일을 읽을 수 없습니다')
            self.status.configure(foreground=Q_COLOR)
        else:
            if latest is not None:
                self.latest = latest
                self.update_plot()
            if self.latest is not None:
                age = max(0, time.time() - self.latest[2])
                if age < LIVE_SECONDS:
                    self.message.set('수신 중')
                    self.status.configure(foreground=I_COLOR)
                else:
                    self.message.set(f'새 프레임 대기 · 마지막 수신 {int(age)}초 전')
                    self.status.configure(foreground=Q_COLOR)
        self.root.after(200, self.refresh)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture_folder', type=Path)
    args = parser.parse_args()
    folder = args.capture_folder.resolve()
    if not folder.is_dir():
        parser.error(f'수신 폴더를 찾을 수 없습니다. {folder}')

    root = tk.Tk()
    Viewer(root, folder)
    root.mainloop()


if __name__ == '__main__':
    main()
