"""
Windows system-audio spectrum visualizer.
- Captures speaker output via WASAPI loopback (pyaudiowpatch)
- FFT -> log-spaced frequency bars
- Borderless, topmost, color-keyed transparent pygame window
- System-tray menu toggles click-through mode or exits the app
"""

import os
import sys
import json
import ctypes
from ctypes import wintypes
import threading
import numpy as np
import pygame
import pyaudiowpatch as pyaudio
import pystray
from PIL import Image, ImageDraw


# ---------- config loading ----------
def _config_path():
    """Locate config.json next to the running script or the bundled exe."""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "config.json")


def _load_config():
    defaults = {
        "orientation":    "right",
        "click_through":  True,
        "window_opacity": 200,
        "long_axis":      900,
        "short_axis":     220,
        "edge_margin":    8,
        "num_bars":       48,
        "bar_gap":        3,
        "fft_size":       2048,
        "freq_range":     [30.0, 16000.0],
        "db_range":       [-70.0, 0.0],
        "colors": {
            "background_key": [0, 0, 0],
            "top":            [255,  90, 160],
            "bottom":         [ 90, 200, 255],
            "peak":           [255, 255, 255],
        },
        "smoothing": {
            "attack":     1.0,
            "decay":      0.82,
            "peak_decay": 0.96,
        },
    }
    try:
        with open(_config_path(), "r", encoding="utf-8") as f:
            user = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return defaults

    merged = dict(defaults)
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            sub = dict(merged[k])
            sub.update(v)
            merged[k] = sub
        else:
            merged[k] = v
    return merged


def _save_click_through(enabled):
    """Persist the tray toggle without changing other user settings."""
    path = _config_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            user = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        user = {}

    user["click_through"] = bool(enabled)
    temp_path = path + ".tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(user, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(temp_path, path)
        return True
    except OSError:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return False


_CFG = _load_config()


# ---------- Win32 bindings (proper argtypes — ctypes' default 32-bit int
# would corrupt 64-bit HWND values like HWND_TOPMOST = -1) ----------
_user32 = ctypes.windll.user32
_user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.UINT,
]
_user32.SetWindowPos.restype = wintypes.BOOL
_user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
_user32.SetWindowLongW.restype = ctypes.c_long
_user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongW.restype = ctypes.c_long
_user32.SetLayeredWindowAttributes.argtypes = [
    wintypes.HWND, wintypes.COLORREF, wintypes.BYTE, wintypes.DWORD,
]
_user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
_user32.GetParent.argtypes = [wintypes.HWND]
_user32.GetParent.restype = wintypes.HWND
_user32.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
_user32.GetAncestor.restype = wintypes.HWND
_user32.SystemParametersInfoW.argtypes = [
    wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT,
]
_user32.SystemParametersInfoW.restype = wintypes.BOOL


# ---------- config (all values come from config.json with defaults) ----------
NUM_BARS       = _CFG["num_bars"]
FFT_SIZE       = _CFG["fft_size"]
F_LOW, F_HIGH  = _CFG["freq_range"]

# Orientation — which screen edge to dock to. Bars grow AWAY from that edge.
#   "bottom" | "top" | "right" | "left"
ORIENTATION    = _CFG["orientation"]
CLICK_THROUGH  = bool(_CFG["click_through"])

# Logical dimensions, as if oriented at the bottom (bars stand up from a baseline).
# For "right" / "left" the actual window swaps these (becomes tall and narrow).
LONG_AXIS      = _CFG["long_axis"]
SHORT_AXIS     = _CFG["short_axis"]
EDGE_MARGIN    = _CFG["edge_margin"]
WINDOW_OPACITY = _CFG["window_opacity"]

BAR_GAP        = _CFG["bar_gap"]
BG_COLORKEY    = tuple(_CFG["colors"]["background_key"])
TOP_COLOR      = tuple(_CFG["colors"]["top"])
BOTTOM_COLOR   = tuple(_CFG["colors"]["bottom"])
PEAK_COLOR     = tuple(_CFG["colors"]["peak"])

ATTACK         = _CFG["smoothing"]["attack"]
DECAY          = _CFG["smoothing"]["decay"]
PEAK_DECAY     = _CFG["smoothing"]["peak_decay"]

DB_FLOOR, DB_CEIL = _CFG["db_range"]

# Derived: actual pygame window dimensions
if ORIENTATION in ("bottom", "top"):
    WIDTH, HEIGHT = LONG_AXIS, SHORT_AXIS
else:  # "right" | "left"
    WIDTH, HEIGHT = SHORT_AXIS, LONG_AXIS


# ---------- audio capture ----------
class LoopbackCapture:
    """Pulls samples from the default speaker's loopback into a ring buffer."""

    def __init__(self):
        self.pa = pyaudio.PyAudio()
        self.device = self.pa.get_default_wasapi_loopback()
        self.rate = int(self.device["defaultSampleRate"])
        self.channels = int(self.device["maxInputChannels"])
        self.buffer = np.zeros(FFT_SIZE, dtype=np.float32)
        self.lock = threading.Lock()
        self.stream = None

    def _on_audio(self, in_data, frame_count, time_info, status):
        samples = np.frombuffer(in_data, dtype=np.float32)
        if self.channels > 1:
            samples = samples.reshape(-1, self.channels).mean(axis=1)
        with self.lock:
            n = samples.size
            if n >= FFT_SIZE:
                self.buffer[:] = samples[-FFT_SIZE:]
            else:
                self.buffer[:-n] = self.buffer[n:]
                self.buffer[-n:] = samples
        return (None, pyaudio.paContinue)

    def start(self):
        self.stream = self.pa.open(
            format=pyaudio.paFloat32,
            channels=self.channels,
            rate=self.rate,
            input=True,
            frames_per_buffer=1024,
            input_device_index=self.device["index"],
            stream_callback=self._on_audio,
        )

    def snapshot(self):
        with self.lock:
            return self.buffer.copy()

    def stop(self):
        if self.stream is not None:
            self.stream.stop_stream()
            self.stream.close()
        self.pa.terminate()


# ---------- Windows: layered topmost + optional input pass-through ----------
GWL_EXSTYLE       = -20
WS_EX_LAYERED     = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE  = 0x08000000
LWA_COLORKEY      = 0x00000001
LWA_ALPHA         = 0x00000002
HWND_TOPMOST      = -1
SWP_NOSIZE        = 0x0001
SWP_NOMOVE        = 0x0002
SWP_NOACTIVATE    = 0x0010
SWP_FRAMECHANGED  = 0x0020
SWP_SHOWWINDOW    = 0x0040
SPI_GETWORKAREA   = 0x0030


def screen_work_area():
    rect = wintypes.RECT()
    _user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
    return rect.left, rect.top, rect.right, rect.bottom


def initial_position():
    left, top, right, bottom = screen_work_area()
    aw, ah = right - left, bottom - top
    if ORIENTATION == "bottom":
        return left + (aw - WIDTH) // 2, bottom - HEIGHT - EDGE_MARGIN
    if ORIENTATION == "top":
        return left + (aw - WIDTH) // 2, top + EDGE_MARGIN
    if ORIENTATION == "right":
        return right - WIDTH - EDGE_MARGIN, top + (ah - HEIGHT) // 2
    if ORIENTATION == "left":
        return left + EDGE_MARGIN, top + (ah - HEIGHT) // 2
    return left, top


def set_window_click_through(hwnd, enabled):
    """Enable or disable mouse pass-through on an existing window."""
    ex = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    if enabled:
        ex |= WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
    else:
        ex &= ~(WS_EX_TRANSPARENT | WS_EX_NOACTIVATE)
    _user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex)
    _user32.SetWindowPos(
        hwnd, HWND_TOPMOST, 0, 0, 0, 0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
    )


def apply_window_styles(colorkey_rgb, opacity, click_through):
    hwnd = pygame.display.get_wm_info()["window"]

    ex = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    ex |= WS_EX_LAYERED
    _user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex)
    # A layered window with WS_EX_TRANSPARENT passes mouse input to the
    # window underneath it. WS_EX_NOACTIVATE keeps it from taking focus.
    set_window_click_through(hwnd, click_through)

    r, g, b = colorkey_rgb
    cref = (b << 16) | (g << 8) | r  # COLORREF = 0x00BBGGRR
    # colorkey + global alpha together: colorkey pixels fully transparent,
    # everything else gets the alpha value.
    _user32.SetLayeredWindowAttributes(
        hwnd, cref, opacity, LWA_COLORKEY | LWA_ALPHA
    )

    x, y = initial_position()
    _user32.SetWindowPos(hwnd, HWND_TOPMOST, x, y, 0, 0,
                         SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW)
    return hwnd


def reassert_topmost(hwnd):
    _user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                         SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)


def start_window_drag():
    """Let Windows handle dragging like a title bar (smooth, snaps to edges)."""
    user32 = ctypes.windll.user32
    hwnd = pygame.display.get_wm_info()["window"]
    WM_NCLBUTTONDOWN = 0x00A1
    HTCAPTION = 2
    user32.ReleaseCapture()
    user32.SendMessageW(hwnd, WM_NCLBUTTONDOWN, HTCAPTION, 0)


# ---------- system tray ----------
class TrayController:
    def __init__(self, toggle_event_type, click_through):
        self.toggle_event_type = toggle_event_type
        self._click_through = click_through
        self._lock = threading.Lock()
        self.icon = pystray.Icon(
            "AudioVisualizer",
            self._make_icon(),
            "Audio Visualizer",
            menu=pystray.Menu(
                pystray.MenuItem(
                    "鼠标穿透（不阻挡操作）",
                    self._request_toggle,
                    checked=lambda item: self.click_through,
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出", self._request_quit),
            ),
        )

    @staticmethod
    def _make_icon():
        image = Image.new("RGBA", (64, 64), (20, 24, 36, 255))
        draw = ImageDraw.Draw(image)
        colors = (
            (90, 200, 255, 255),
            (150, 145, 225, 255),
            (255, 90, 160, 255),
        )
        heights = (22, 42, 30, 50, 36)
        for i, height in enumerate(heights):
            x = 8 + i * 10
            draw.rounded_rectangle(
                (x, 57 - height, x + 6, 57),
                radius=3,
                fill=colors[min(i * len(colors) // len(heights), 2)],
            )
        return image

    @property
    def click_through(self):
        with self._lock:
            return self._click_through

    def _post_event(self, event_type):
        try:
            pygame.event.post(pygame.event.Event(event_type))
        except pygame.error:
            pass

    def _request_toggle(self, icon, item):
        self._post_event(self.toggle_event_type)

    def _request_quit(self, icon, item):
        self._post_event(pygame.QUIT)

    def set_click_through(self, enabled):
        with self._lock:
            self._click_through = enabled
        self.icon.update_menu()

    def start(self):
        threading.Thread(
            target=self.icon.run,
            name="audio-visualizer-tray",
            daemon=True,
        ).start()

    def stop(self):
        self.icon.stop()


# ---------- spectrum helpers ----------
def make_bin_indices(rate):
    edges = np.geomspace(F_LOW, min(F_HIGH, rate / 2), NUM_BARS + 1)
    fft_freqs = np.fft.rfftfreq(FFT_SIZE, 1.0 / rate)
    return np.searchsorted(fft_freqs, edges)


def lerp_color(a, b, t):
    return (
        int(a[0] + (b[0] - a[0]) * t),
        int(a[1] + (b[1] - a[1]) * t),
        int(a[2] + (b[2] - a[2]) * t),
    )


# ---------- main loop ----------
def main():
    cap = LoopbackCapture()
    cap.start()
    bin_idx = make_bin_indices(cap.rate)
    window_fn = np.hanning(FFT_SIZE).astype(np.float32)

    pygame.init()
    pygame.display.set_caption("Audio Visualizer")
    screen = pygame.display.set_mode((WIDTH, HEIGHT), pygame.NOFRAME)
    hwnd = apply_window_styles(BG_COLORKEY, WINDOW_OPACITY, CLICK_THROUGH)
    toggle_event_type = pygame.event.custom_type()
    tray = TrayController(toggle_event_type, CLICK_THROUGH)
    tray.start()
    clock = pygame.time.Clock()

    bar_vals  = np.zeros(NUM_BARS, dtype=np.float32)
    peak_vals = np.zeros(NUM_BARS, dtype=np.float32)

    # Bars are always drawn onto a canvas as if oriented at the bottom
    # (LONG_AXIS × SHORT_AXIS), then rotated to fit the actual window.
    canvas = pygame.Surface((LONG_AXIS, SHORT_AXIS))
    bar_w = (LONG_AXIS - BAR_GAP * (NUM_BARS + 1)) / NUM_BARS
    rotate_deg = {"bottom": 0, "right": 90, "top": 180, "left": 270}[ORIENTATION]

    click_through = CLICK_THROUGH
    running = True
    while running:
        for e in pygame.event.get():
            if e.type == pygame.QUIT:
                running = False
            elif e.type == toggle_event_type:
                click_through = not click_through
                set_window_click_through(hwnd, click_through)
                tray.set_click_through(click_through)
                _save_click_through(click_through)
            elif e.type == pygame.KEYDOWN and e.key == pygame.K_ESCAPE:
                running = False
            elif (not click_through and
                  e.type == pygame.MOUSEBUTTONDOWN and e.button == 1):
                start_window_drag()

        # FFT
        samples = cap.snapshot()
        spectrum = np.abs(np.fft.rfft(samples * window_fn)) / FFT_SIZE

        # bin into NUM_BARS using max-pool per band (more reactive than mean)
        new_vals = np.empty(NUM_BARS, dtype=np.float32)
        for i in range(NUM_BARS):
            lo = bin_idx[i]
            hi = max(bin_idx[i] + 1, bin_idx[i + 1])
            new_vals[i] = spectrum[lo:hi].max()

        # dB scale -> normalized 0..1
        db = 20.0 * np.log10(new_vals + 1e-9)
        new_vals = np.clip((db - DB_FLOOR) / (DB_CEIL - DB_FLOOR), 0.0, 1.0)

        # asymmetric smoothing: snap up, ease down
        rising = new_vals > bar_vals
        bar_vals = np.where(
            rising,
            bar_vals + (new_vals - bar_vals) * ATTACK,
            bar_vals * DECAY,
        )
        peak_vals = np.maximum(peak_vals * PEAK_DECAY, bar_vals)

        # draw onto the logical canvas (bottom-oriented), then rotate to fit
        canvas.fill(BG_COLORKEY)
        usable_h = SHORT_AXIS - 8
        for i in range(NUM_BARS):
            x = int(BAR_GAP + i * (bar_w + BAR_GAP))
            w = max(1, int(bar_w))
            h = int(bar_vals[i] * usable_h)
            if h > 1:
                col = lerp_color(BOTTOM_COLOR, TOP_COLOR, bar_vals[i])
                pygame.draw.rect(canvas, col, (x, SHORT_AXIS - h, w, h))
            ph = int(peak_vals[i] * usable_h)
            if ph > 3:
                pygame.draw.rect(canvas, PEAK_COLOR, (x, SHORT_AXIS - ph - 2, w, 2))

        screen.fill(BG_COLORKEY)
        if rotate_deg == 0:
            screen.blit(canvas, (0, 0))
        else:
            screen.blit(pygame.transform.rotate(canvas, rotate_deg), (0, 0))

        pygame.display.flip()
        clock.tick(60)

        # Re-assert topmost every frame — cheap, robust against SDL2 / other
        # apps quietly resetting Z-order on focus changes, alt-tab, etc.
        reassert_topmost(hwnd)

    tray.stop()
    cap.stop()
    pygame.quit()


if __name__ == "__main__":
    main()
