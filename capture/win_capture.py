"""Passive Windows frame capture backends and game-window detection (v1).

Safety & Anti-Cheat Contract (Vanguard / Riot TFT Policy):
- Strictly passive screen/window pixel capture only.
- NEVER opens game process handles, NEVER reads process memory, NEVER injects DLLs,
  NEVER hooks graphics APIs, NEVER sends synthetic inputs, and NEVER draws in-game overlays.
- Window discovery uses standard desktop window-manager queries (user32 EnumWindows / GetClientRect).
"""
from __future__ import annotations

import abc
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
import sys
import threading
import time
from typing import Callable, Sequence

import numpy as np
from PIL import Image

DEFAULT_GAME_WINDOW_TITLE = "League of Legends (TM) Client"
VALID_BACKENDS = ("auto", "wgc", "dxcam", "mss")
VALID_WINDOW_MATCH_MODES = ("exact", "contains")

_DPI_INITIALIZED = False


def enable_dpi_awareness() -> None:
    """Request Per-Monitor DPI Awareness v2 on Windows so window rects match physical pixels."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or sys.platform != "win32":
        return
    _DPI_INITIALIZED = True
    try:
        user32 = ctypes.windll.user32
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
        if hasattr(user32, "SetProcessDPIAware"):
            user32.SetProcessDPIAware()
    except Exception:
        pass


@dataclass(frozen=True)
class WindowInfo:
    """Desktop window geometry in physical screen pixels."""

    hwnd: int
    title: str
    left: int
    top: int
    width: int
    height: int
    is_minimized: bool = False

    @property
    def has_valid_rect(self) -> bool:
        return not self.is_minimized and self.width > 0 and self.height > 0


@dataclass(frozen=True)
class CapturedFrame:
    """One RGB uint8 frame (H, W, 3) from a FrameSource."""

    image: np.ndarray
    timestamp: float
    width: int
    height: int
    backend: str


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def _query_hwnd_win32(hwnd: int) -> WindowInfo | None:
    """Query one HWND via passive user32 window-manager functions (no process handles)."""
    if sys.platform != "win32":
        return None
    enable_dpi_awareness()
    user32 = ctypes.windll.user32
    if not user32.IsWindow(wintypes.HWND(hwnd)) or not user32.IsWindowVisible(wintypes.HWND(hwnd)):
        return None
    length = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
    title = ""
    if length > 0:
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(wintypes.HWND(hwnd), buf, length + 1)
        title = buf.value
    is_min = bool(user32.IsIconic(wintypes.HWND(hwnd)))
    crect = _RECT()
    pt = _POINT(0, 0)
    if not is_min and user32.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(crect)):
        w = int(crect.right - crect.left)
        h = int(crect.bottom - crect.top)
        if w > 0 and h > 0 and user32.ClientToScreen(wintypes.HWND(hwnd), ctypes.byref(pt)):
            return WindowInfo(
                hwnd=int(hwnd),
                title=title,
                left=int(pt.x),
                top=int(pt.y),
                width=w,
                height=h,
                is_minimized=False,
            )
    wrect = _RECT()
    if user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(wrect)):
        w = max(0, int(wrect.right - wrect.left))
        h = max(0, int(wrect.bottom - wrect.top))
        return WindowInfo(
            hwnd=int(hwnd),
            title=title,
            left=int(wrect.left),
            top=int(wrect.top),
            width=0 if is_min else w,
            height=0 if is_min else h,
            is_minimized=is_min,
        )
    return WindowInfo(hwnd=int(hwnd), title=title, left=0, top=0, width=0, height=0, is_minimized=is_min)


def get_window_info(hwnd: int) -> WindowInfo | None:
    """Return live geometry for an existing HWND, or None if destroyed/invisible."""
    return _query_hwnd_win32(hwnd)


def list_visible_windows() -> list[WindowInfo]:
    """Enumerate visible top-level desktop windows passively via user32 EnumWindows."""
    if sys.platform != "win32":
        return []
    enable_dpi_awareness()
    user32 = ctypes.windll.user32
    found: list[WindowInfo] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum_proc(hwnd: int, _lparam: int) -> bool:
        info = _query_hwnd_win32(int(hwnd))
        if info is not None and info.title:
            found.append(info)
        return True

    user32.EnumWindows(_enum_proc, 0)
    return found


def find_game_window(
    target_title: str = DEFAULT_GAME_WINDOW_TITLE,
    match_mode: str = "exact",
    window_provider: Callable[[], Sequence[WindowInfo]] | None = None,
) -> WindowInfo | None:
    """Find the target game window.

    Defaults to exact title match on 'League of Legends (TM) Client' so the Riot/League
    Lobby client ('League of Legends') is never matched by mistake.
    """
    mode = (match_mode or "exact").strip().lower()
    if mode not in VALID_WINDOW_MATCH_MODES:
        raise ValueError(f"Invalid window match_mode {match_mode!r}; expected {VALID_WINDOW_MATCH_MODES}")
    windows = list(window_provider() if window_provider is not None else list_visible_windows())
    wanted = target_title.strip()
    matches: list[WindowInfo] = []
    for w in windows:
        if mode == "exact":
            ok = w.title.strip() == wanted
        else:
            ok = wanted.lower() in w.title.lower()
        if ok:
            matches.append(w)
    if not matches:
        return None
    # Prefer non-minimized windows with valid non-zero client area (largest first).
    valid = [w for w in matches if w.has_valid_rect]
    if valid:
        return max(valid, key=lambda w: w.width * w.height)
    return matches[0]


class WindowDebouncer:
    """Debounce game-window presence/absence so alt-tab, loading, or reconnects don't split a match.

    - Requires continuous valid non-zero window dimensions for `start_debounce_sec` (~3s) before starting.
    - Once active:
      * If the window is minimized (e.g. fullscreen alt-tab) and `treat_minimized_as_present` is True,
        reports `'paused'` without starting the stop countdown.
      * If the window disappears or has 0x0 dimensions, waits `stop_debounce_sec` (~8-10s) of continuous
        absence before reporting `'stop'`. Reappearance resets the absence timer.
    """

    def __init__(
        self,
        start_debounce_sec: float = 3.0,
        stop_debounce_sec: float = 9.0,
        treat_minimized_as_present: bool = True,
    ) -> None:
        if start_debounce_sec < 0 or stop_debounce_sec < 0:
            raise ValueError("Debounce durations must be non-negative")
        self.start_debounce_sec = float(start_debounce_sec)
        self.stop_debounce_sec = float(stop_debounce_sec)
        self.treat_minimized_as_present = bool(treat_minimized_as_present)
        self.state: str = "waiting"
        self._present_since: float | None = None
        self._absent_since: float | None = None

    def update(self, window: WindowInfo | None, now: float) -> str:
        """Advance debounce state at timestamp `now` and return action state."""
        if self.state == "stopped":
            return "stopped"

        is_valid = window is not None and window.has_valid_rect
        is_minimized = window is not None and window.is_minimized

        if self.state == "waiting":
            if is_valid:
                if self._present_since is None:
                    self._present_since = now
                if now - self._present_since >= self.start_debounce_sec:
                    self.state = "active"
                    self._absent_since = None
                    return "start"
            else:
                self._present_since = None
            return "waiting"

        # self.state == "active"
        if is_valid:
            self._absent_since = None
            return "active"
        if is_minimized and self.treat_minimized_as_present:
            self._absent_since = None
            return "paused"
        if self._absent_since is None:
            self._absent_since = now
        if now - self._absent_since >= self.stop_debounce_sec:
            self.state = "stopped"
            return "stop"
        return "grace"


class FrameSource(abc.ABC):
    """Abstract frame capture backend producing RGB uint8 frames (H, W, 3)."""

    @property
    @abc.abstractmethod
    def backend_name(self) -> str:
        """Short identifier ('wgc', 'dxcam', 'mss', 'mock', 'file')."""

    @property
    @abc.abstractmethod
    def is_window_scoped(self) -> bool:
        """True only when capturing a single window surface directly (window-scoped WGC)."""

    @abc.abstractmethod
    def open(self) -> None:
        """Acquire OS capture resources."""

    @abc.abstractmethod
    def grab(self) -> CapturedFrame | None:
        """Return latest RGB frame, or None if temporarily unavailable."""

    @abc.abstractmethod
    def close(self) -> None:
        """Release capture resources cleanly."""

    def __enter__(self) -> FrameSource:
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class WgcFrameSource(FrameSource):
    """Primary backend: Windows Graphics Capture via `windows-capture`."""

    def __init__(
        self,
        hwnd: int | None = None,
        monitor_index: int | None = 1,
        startup_timeout: float = 3.0,
    ) -> None:
        self._hwnd = hwnd
        self._monitor_index = None if hwnd is not None else (monitor_index or 1)
        self._startup_timeout = float(startup_timeout)
        self._control = None
        self._lock = threading.Lock()
        self._first_frame_evt = threading.Event()
        self._latest: CapturedFrame | None = None
        self._closed = False

    @property
    def backend_name(self) -> str:
        return "wgc"

    @property
    def is_window_scoped(self) -> bool:
        return self._hwnd is not None

    def _build_capture(self, windows_capture_mod, draw_border: bool | None):
        return windows_capture_mod.WindowsCapture(
            cursor_capture=False,
            draw_border=draw_border,
            monitor_index=self._monitor_index,
            window_name=None,
            window_hwnd=self._hwnd,
        )

    def open(self) -> None:
        enable_dpi_awareness()
        import windows_capture  # lazy import so tests run on any platform

        self._closed = False
        self._latest = None
        self._first_frame_evt.clear()

        try:
            cap = self._build_capture(windows_capture, draw_border=False)
        except Exception:
            cap = self._build_capture(windows_capture, draw_border=None)

        @cap.event
        def on_frame_arrived(frame, capture_control):
            if self._closed:
                capture_control.stop()
                return
            # frame.frame_buffer is a temporary BGRA view over native mapped memory; copy immediately as RGB.
            buf = frame.frame_buffer
            if buf is None or buf.size == 0:
                return
            rgb = np.ascontiguousarray(buf[:, :, 2::-1])
            h, w = rgb.shape[:2]
            if w <= 0 or h <= 0:
                return
            snap = CapturedFrame(
                image=rgb,
                timestamp=time.time(),
                width=w,
                height=h,
                backend="wgc",
            )
            with self._lock:
                self._latest = snap
            self._first_frame_evt.set()

        @cap.event
        def on_closed():
            self._closed = True
            self._first_frame_evt.set()

        self._control = cap.start_free_threaded()
        if not self._first_frame_evt.wait(timeout=self._startup_timeout) or self._latest is None:
            self.close()
            raise RuntimeError("Windows Graphics Capture timed out waiting for initial frame")

    def grab(self) -> CapturedFrame | None:
        if self._closed:
            return None
        if self._hwnd is not None:
            info = get_window_info(self._hwnd)
            if info is None or not info.has_valid_rect:
                return None
        with self._lock:
            latest = self._latest
        if latest is None:
            return None
        # Return a fresh timestamped snapshot of the current buffer so steady-rate samplers stay smooth.
        return CapturedFrame(
            image=latest.image,
            timestamp=time.time(),
            width=latest.width,
            height=latest.height,
            backend="wgc",
        )

    def close(self) -> None:
        self._closed = True
        ctrl, self._control = self._control, None
        if ctrl is not None:
            try:
                if not ctrl.is_finished():
                    ctrl.stop()
            except Exception:
                pass


class DxcamFrameSource(FrameSource):
    """Monitor-capture fallback using DXGI Desktop Duplication (`dxcam`)."""

    def __init__(
        self,
        hwnd: int | None = None,
        monitor_index: int = 1,
        device_idx: int = 0,
    ) -> None:
        self._hwnd = hwnd
        self._output_idx = max(0, int(monitor_index) - 1)
        self._device_idx = int(device_idx)
        self._camera = None
        self._last_image: np.ndarray | None = None

    @property
    def backend_name(self) -> str:
        return "dxcam"

    @property
    def is_window_scoped(self) -> bool:
        return False

    def open(self) -> None:
        enable_dpi_awareness()
        import dxcam

        self._camera = dxcam.create(
            device_idx=self._device_idx,
            output_idx=self._output_idx,
            output_color="RGB",
        )
        if self._camera is None:
            raise RuntimeError("dxcam.create() returned None")
        # Verify initial frame (or valid region if window-targeted)
        first = self.grab()
        if first is None:
            # Retry briefly in case DXGI desktop duplication needs one refresh tick
            for _ in range(5):
                time.sleep(0.05)
                first = self.grab()
                if first is not None:
                    break
        if first is None:
            self.close()
            raise RuntimeError("dxcam failed to grab an initial frame")

    def _compute_region(self) -> tuple[int, int, int, int] | None:
        if self._hwnd is None:
            return None
        info = get_window_info(self._hwnd)
        if info is None or not info.has_valid_rect:
            return (0, 0, 0, 0)
        mon_w = int(getattr(self._camera, "width", 0))
        mon_h = int(getattr(self._camera, "height", 0))
        left = max(0, info.left)
        top = max(0, info.top)
        right = min(mon_w, info.left + info.width) if mon_w > 0 else info.left + info.width
        bottom = min(mon_h, info.top + info.height) if mon_h > 0 else info.top + info.height
        if right - left <= 0 or bottom - top <= 0:
            return (0, 0, 0, 0)
        return (left, top, right, bottom)

    def grab(self) -> CapturedFrame | None:
        if self._camera is None:
            return None
        region = self._compute_region()
        if region == (0, 0, 0, 0):
            return None
        arr = self._camera.grab(region=region) if region is not None else self._camera.grab()
        if arr is None:
            arr = self._last_image
            if arr is not None and region is not None:
                h, w = arr.shape[:2]
                if w != (region[2] - region[0]) or h != (region[3] - region[1]):
                    arr = None
        if arr is None:
            return None
        rgb = np.ascontiguousarray(arr, dtype=np.uint8)
        self._last_image = rgb
        h, w = rgb.shape[:2]
        return CapturedFrame(image=rgb, timestamp=time.time(), width=w, height=h, backend="dxcam")

    def close(self) -> None:
        cam, self._camera = self._camera, None
        self._last_image = None
        if cam is not None:
            try:
                if hasattr(cam, "release"):
                    cam.release()
                elif hasattr(cam, "stop"):
                    cam.stop()
            except Exception:
                pass
            del cam


class MssFrameSource(FrameSource):
    """Cross-monitor GDI/screen fallback using `mss`."""

    def __init__(self, hwnd: int | None = None, monitor_index: int = 1) -> None:
        self._hwnd = hwnd
        self._monitor_index = max(1, int(monitor_index))
        self._sct = None

    @property
    def backend_name(self) -> str:
        return "mss"

    @property
    def is_window_scoped(self) -> bool:
        return False

    def open(self) -> None:
        enable_dpi_awareness()
        import mss

        self._sct = mss.mss()
        if self.grab() is None and self._hwnd is None:
            self.close()
            raise RuntimeError("mss failed to grab an initial monitor frame")

    def grab(self) -> CapturedFrame | None:
        if self._sct is None:
            return None
        if self._hwnd is not None:
            info = get_window_info(self._hwnd)
            if info is None or not info.has_valid_rect:
                return None
            box = {"left": info.left, "top": info.top, "width": info.width, "height": info.height}
        else:
            monitors = self._sct.monitors
            idx = min(self._monitor_index, len(monitors) - 1) if len(monitors) > 1 else 0
            box = monitors[idx]
        shot = self._sct.grab(box)
        bgra = np.asarray(shot, dtype=np.uint8)
        rgb = np.ascontiguousarray(bgra[:, :, 2::-1])
        h, w = rgb.shape[:2]
        return CapturedFrame(image=rgb, timestamp=time.time(), width=w, height=h, backend="mss")

    def close(self) -> None:
        sct, self._sct = self._sct, None
        if sct is not None:
            try:
                sct.close()
            except Exception:
                pass


class MockFrameSource(FrameSource):
    """Deterministic in-memory FrameSource for unit tests."""

    def __init__(
        self,
        frames: Sequence[np.ndarray] | Callable[[int], np.ndarray | None],
        backend_name: str = "mock",
        is_window_scoped: bool = False,
        loop: bool = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._frames = frames
        self._backend = backend_name
        self._window_scoped = bool(is_window_scoped)
        self._loop = bool(loop)
        self._clock = clock
        self._index = 0
        self.is_open = False

    @property
    def backend_name(self) -> str:
        return self._backend

    @property
    def is_window_scoped(self) -> bool:
        return self._window_scoped

    def open(self) -> None:
        self.is_open = True
        self._index = 0

    def grab(self) -> CapturedFrame | None:
        if not self.is_open:
            return None
        if callable(self._frames):
            arr = self._frames(self._index)
            self._index += 1
        else:
            if not self._frames:
                return None
            if self._index >= len(self._frames):
                if not self._loop:
                    return None
                self._index = 0
            arr = self._frames[self._index]
            self._index += 1
        if arr is None:
            return None
        rgb = np.ascontiguousarray(arr, dtype=np.uint8)
        h, w = rgb.shape[:2]
        return CapturedFrame(
            image=rgb,
            timestamp=float(self._clock()),
            width=w,
            height=h,
            backend=self._backend,
        )

    def close(self) -> None:
        self.is_open = False


class FileFrameSource(FrameSource):
    """Image file or directory FrameSource for offline testing and mask setup."""

    def __init__(
        self,
        path: Path | str,
        backend_name: str = "file",
        is_window_scoped: bool = False,
        loop: bool = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = Path(path)
        self._backend = backend_name
        self._window_scoped = bool(is_window_scoped)
        self._loop = bool(loop)
        self._clock = clock
        self._files: list[Path] = []
        self._cached_single: np.ndarray | None = None
        self._index = 0

    @property
    def backend_name(self) -> str:
        return self._backend

    @property
    def is_window_scoped(self) -> bool:
        return self._window_scoped

    def open(self) -> None:
        if not self._path.exists():
            raise FileNotFoundError(f"Frame source path not found: {self._path}")
        if self._path.is_dir():
            exts = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}
            self._files = sorted(p for p in self._path.iterdir() if p.suffix.lower() in exts)
            if not self._files:
                raise ValueError(f"No image files found in directory: {self._path}")
            self._cached_single = None
        else:
            self._files = [self._path]
            with Image.open(self._path) as im:
                self._cached_single = np.ascontiguousarray(np.asarray(im.convert("RGB"), dtype=np.uint8))
        self._index = 0

    def grab(self) -> CapturedFrame | None:
        if not self._files:
            return None
        if self._cached_single is not None:
            if self._index > 0 and not self._loop:
                return None
            self._index += 1
            rgb = self._cached_single
        else:
            if self._index >= len(self._files):
                if not self._loop:
                    return None
                self._index = 0
            with Image.open(self._files[self._index]) as im:
                rgb = np.ascontiguousarray(np.asarray(im.convert("RGB"), dtype=np.uint8))
            self._index += 1
        h, w = rgb.shape[:2]
        return CapturedFrame(
            image=rgb,
            timestamp=float(self._clock()),
            width=w,
            height=h,
            backend=self._backend,
        )

    def close(self) -> None:
        self._files = []
        self._cached_single = None


def create_frame_source(
    backend: str = "auto",
    hwnd: int | None = None,
    monitor_index: int = 1,
) -> FrameSource:
    """Create and open a live FrameSource, falling back cleanly in 'auto' mode (wgc -> dxcam -> mss)."""
    choice = (backend or "auto").strip().lower()
    if choice not in VALID_BACKENDS:
        raise ValueError(f"Invalid backend {backend!r}; expected one of {VALID_BACKENDS}")

    builders: dict[str, Callable[[], FrameSource]] = {
        "wgc": lambda: WgcFrameSource(hwnd=hwnd, monitor_index=monitor_index),
        "dxcam": lambda: DxcamFrameSource(hwnd=hwnd, monitor_index=monitor_index),
        "mss": lambda: MssFrameSource(hwnd=hwnd, monitor_index=monitor_index),
    }

    order = ("wgc", "dxcam", "mss") if choice == "auto" else (choice,)
    errors: list[str] = []
    for name in order:
        src = builders[name]()
        try:
            src.open()
            return src
        except Exception as exc:
            try:
                src.close()
            except Exception:
                pass
            errors.append(f"{name}: {exc}")
    raise RuntimeError("Failed to initialize any capture backend (" + "; ".join(errors) + ")")
