"""DroidMirror PC receiver - Tkinter GUI (two-window layout).

- Window 1 (App, tk.Tk): always-visible control window. Listens for the
  phone's discovery broadcast and auto-connects; shows status, a manual
  disconnect button, and toggles the mirror window's always-on-top. Closing it
  (X / Alt+F4) hides it to the system tray instead of quitting, so it keeps
  waiting for the phone in the background. Quit from the tray menu.
- Window 2 (MirrorWindow, tk.Toplevel): borderless video window. Shows the live
  frames, aspect-locked. Wheel = zoom, drag = move, drag the top/bottom edge
  = crop (hide rows the app leaves empty), right-click = menu (メニュー = show
  window 1 / 再接続 / 切り取りを解除 / 切断). Created on the first frame, kept across a 再接続,
  destroyed on disconnect. On Windows the decode thread draws each frame
  straight into it with GDI (GdiPresenter), bypassing Tk for video.

Only one receiver runs per session: launching it again (e.g. from the Start
menu shortcut it keeps up to date) just brings the running one's window up.
"""

import ctypes
import json
import logging
import logging.handlers
import os
import queue
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

import numpy as np
from PIL import Image, ImageDraw, ImageTk

import autostart
import mirror_crop
import phone_setup
import relaunch
import single_instance
import startmenu
import updater
import version
from discovery import DiscoveryListener
from stream_client import StreamClient, send_version_notice
from version import __version__

try:
    import pystray
    _HAS_TRAY = True
except ImportError:
    pystray = None
    _HAS_TRAY = False

PORT = 5000
MIN_MIRROR_WIDTH = 160

# Mouse cursor over the mirror window's top/bottom edge (drag = crop).
MIRROR_EDGE_CURSOR = "sb_v_double_arrow"

# UI poll tick for status / discovery / fps messages. Windows timers only tick
# every ~15.6 ms, so this really runs at ~64 Hz, not 250 Hz. That is why video
# frames do not go through here on Windows: the decode thread draws them
# directly (GdiPresenter). Only the first frame, and every frame on the
# PhotoImage fallback path, waits for this poll.
POLL_INTERVAL_MS = 4

# Self-update (packaged exe): first look a little after startup, so it does
# not compete with connecting to the phone, then every few hours.
UPDATE_FIRST_CHECK_MS = 10_000
UPDATE_CHECK_INTERVAL_MS = 6 * 60 * 60 * 1000

# A refused phone keeps broadcasting until it hears from us; tell it again at
# most this often.
MISMATCH_RENOTIFY_S = 10.0

# Win32 window-style constants, used to make the borderless mirror window
# enumerable by Alt+Tab and screen-share pickers (Discord/Zoom).
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000

# Persist the last-used IP, window geometries and options between runs. Stored
# in the user's home dir so it does not pollute the repository.
SETTINGS_PATH = Path.home() / ".droidmirror.json"

# Runs windowed (pythonw / PyInstaller --windowed), so there is no console to
# see errors in; keep a small rotating log next to the settings instead.
LOG_PATH = Path.home() / ".droidmirror.log"

log = logging.getLogger("droidmirror")


def setup_logging() -> None:
    try:
        handler = logging.handlers.RotatingFileHandler(
            LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
        )
    except OSError:
        return
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(threadName)s %(name)s: %(message)s")
    )
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)

    # Uncaught exceptions in background threads otherwise go to a stderr that
    # does not exist under pythonw.
    def _thread_excepthook(args):
        log.error(
            "uncaught exception in thread %s",
            args.thread.name if args.thread else "?",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    threading.excepthook = _thread_excepthook


def load_settings() -> dict:
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_settings(data: dict) -> None:
    try:
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except OSError:
        pass


def _make_tray_image() -> Image.Image:
    """A simple blue phone glyph for the system-tray icon (no icon file needed)."""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([20, 6, 44, 58], radius=6, fill=(60, 140, 235))
    draw.rectangle([24, 13, 40, 49], fill=(18, 18, 18))       # screen
    draw.ellipse([30, 52, 34, 56], fill=(18, 18, 18))         # home button
    return img


def _parse_geometry(geom: str):
    """Parse 'WxH+X+Y' (X/Y optional) into (w, h, x, y); None entries if absent."""
    try:
        size, _, rest = geom.partition("+")
        w_str, _, h_str = size.partition("x")
        w, h = int(w_str), int(h_str)
        x = y = None
        if rest:
            xs, _, ys = rest.partition("+")
            x, y = int(xs), int(ys)
        return w, h, x, y
    except (ValueError, AttributeError):
        return None


def _fit(w: int, h: int, area_w: int, area_h: int) -> tuple[int, int]:
    """Largest size with w:h's aspect that fits in area_w x area_h."""
    scale = min(area_w / w, area_h / h)
    return max(1, round(w * scale)), max(1, round(h * scale))


# ---------- Windows GDI frame presenter ----------

class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


_BI_RGB = 0
_DIB_RGB_COLORS = 0
_SRCCOPY = 0x00CC0020
_HALFTONE = 4


def _load_gdi():
    """Private user32/gdi32 handles with argtypes set, so we do not clobber
    the shared ctypes.windll ones. None when not on Windows."""
    if sys.platform != "win32":
        return None, None
    try:
        user32 = ctypes.WinDLL("user32")
        gdi32 = ctypes.WinDLL("gdi32")
        vp, i, u = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint
        user32.GetDC.restype = vp
        user32.GetDC.argtypes = [vp]
        user32.ReleaseDC.restype = i
        user32.ReleaseDC.argtypes = [vp, vp]
        gdi32.SetDIBitsToDevice.restype = i
        gdi32.SetDIBitsToDevice.argtypes = [vp, i, i, u, u, i, i, u, u, vp, vp, u]
        gdi32.StretchDIBits.restype = i
        gdi32.StretchDIBits.argtypes = [vp, i, i, i, i, i, i, i, i, vp, vp, u, u]
        gdi32.SetStretchBltMode.restype = i
        gdi32.SetStretchBltMode.argtypes = [vp, i]
        gdi32.SetBrushOrgEx.restype = i
        gdi32.SetBrushOrgEx.argtypes = [vp, i, i, vp]
        return user32, gdi32
    except (OSError, AttributeError):
        return None, None


_user32, _gdi32 = _load_gdi()


class GdiPresenter:
    """Draws BGRA frames straight onto a window's client area with GDI.

    present() is called from the decode thread. Drawing into another thread's
    window with GDI sends that window no messages, so it cannot deadlock with
    the Tk thread. This skips the old Tk path (numpy flip + PIL resize +
    PhotoImage, ~44 ms per frame at phone resolution, ~16 fps) and the Tk
    timer, which on Windows only ticks every ~15.6 ms.
    """

    def __init__(self, hwnd: int, crop=mirror_crop.NO_CROP):
        self._hwnd = hwnd
        self._lock = threading.Lock()
        self._area = (0, 0)
        self._crop = crop   # (top, bottom) share of the frame's rows not drawn
        self._last = None   # last frame (uncropped), redrawn after a resize or expose
        self.presented = 0  # frames drawn, for the measured-fps readout

    @classmethod
    def create(cls, hwnd: int, crop=mirror_crop.NO_CROP):
        if _user32 is None or not hwnd:
            return None
        return cls(hwnd, crop)

    def set_view(self, width: int, height: int, crop) -> None:
        """The client area's size and the crop to draw with, updated together."""
        with self._lock:
            self._area = (width, height)
            self._crop = crop

    def present(self, bgra) -> bool:
        """Draw a frame now. Returns False once closed (window going away)."""
        bgra = np.ascontiguousarray(bgra)
        with self._lock:
            if self._hwnd is None:
                return False
            self._last = bgra
            self._draw(bgra)
            self.presented += 1
        return True

    def redraw(self) -> None:
        with self._lock:
            if self._hwnd is not None and self._last is not None:
                self._draw(self._last)

    def close(self) -> None:
        """Stop drawing. Call before the window is destroyed; waits for an
        in-flight draw to finish."""
        with self._lock:
            self._hwnd = None
            self._last = None

    def _draw(self, bgra) -> None:
        # Called with self._lock held, so _area and _crop are a consistent pair.
        area_w, area_h = self._area
        if area_w <= 1 or area_h <= 1:
            return  # not laid out yet; redraw() runs on the first <Configure>
        # Only the visible rows. A row slice of a C-contiguous array is still
        # C-contiguous, so its data pointer can go to GDI as is (no copy).
        start, stop = mirror_crop.crop_rows(bgra.shape[0], self._crop, area_h)
        rows = bgra[start:stop]
        h, w = rows.shape[:2]
        header = _BITMAPINFOHEADER(
            ctypes.sizeof(_BITMAPINFOHEADER), w, -h, 1, 32, _BI_RGB, 0, 0, 0, 0, 0
        )  # negative height = top-down rows, matching the numpy layout
        hdc = _user32.GetDC(self._hwnd)
        if not hdc:
            return
        try:
            bits = rows.ctypes.data
            if w <= area_w and h <= area_h and min(area_w - w, area_h - h) <= 2:
                # Normal case: the decoder already scaled it for this window.
                x, y = (area_w - w) // 2, (area_h - h) // 2
                _gdi32.SetDIBitsToDevice(
                    hdc, x, y, w, h, 0, 0, 0, h, bits, ctypes.byref(header), _DIB_RGB_COLORS
                )
            else:
                # Still at an old size (first frame, or just after a zoom):
                # stretch it until the decoder catches up with the new size.
                dst_w, dst_h = _fit(w, h, area_w, area_h)
                x, y = (area_w - dst_w) // 2, (area_h - dst_h) // 2
                _gdi32.SetStretchBltMode(hdc, _HALFTONE)
                _gdi32.SetBrushOrgEx(hdc, 0, 0, None)
                _gdi32.StretchDIBits(
                    hdc, x, y, dst_w, dst_h, 0, 0, w, h, bits, ctypes.byref(header),
                    _DIB_RGB_COLORS, _SRCCOPY,
                )
        finally:
            _user32.ReleaseDC(self._hwnd, hdc)


class MirrorWindow(tk.Toplevel):
    """Borderless, aspect-locked video window."""

    def __init__(
        self, master, src_size, initial_geometry, topmost: bool, on_draw_size=None,
        on_show_main=None, on_reconnect=None, on_disconnect=None, can_reconnect=None,
        initial_crop=mirror_crop.NO_CROP,
    ):
        """src_size is the stream's (width, height). on_draw_size((w, h)) is
        called on the Tk thread whenever the size frames should be decoded to
        changes (window created, zoomed or cropped). on_show_main() /
        on_reconnect() / on_disconnect() run from the right-click menu;
        can_reconnect() says whether 再接続 is available right now.
        initial_crop is the (top, bottom) crop to start with (see mirror_crop)."""
        super().__init__(master)
        self.src_w, self.src_h = src_size
        self.aspect = self.src_w / self.src_h
        # Set before the first geometry: the window's height depends on it.
        self._crop = initial_crop
        self._drag = None       # edge drag in progress (crop), or None
        self._cursor = ""       # cursor currently set on the surface
        self._on_draw_size = on_draw_size
        self._on_show_main = on_show_main
        self._on_reconnect = on_reconnect
        self._on_disconnect = on_disconnect
        self._can_reconnect = can_reconnect
        self._topmost = bool(topmost)
        # Title is invisible (no title bar) but is read by screen-share pickers
        # as the window's display name. Kept distinct from the control window's
        # "DroidMirror" title so the two are easy to tell apart in the picker.
        self.title("DroidMirror - ミラー画面")
        self.overrideredirect(True)
        self.configure(bg="black")
        self.attributes("-topmost", self._topmost)

        # The surface frames are drawn on. With GDI (Windows) it is a Frame
        # with an empty background: Tk then never paints it. A Canvas (or a
        # Frame with a colour) repaints itself in its background colour on
        # every resize and every configure(), cursor changes included, wiping
        # the GDI-drawn frame until the next one arrives: the window flashed
        # black when the cursor turned into the crop arrow and all through a
        # crop drag. Without GDI, render() needs a Canvas for its image item.
        if _user32 is not None:
            self.surface = tk.Frame(self, bg="", highlightthickness=0)
        else:
            self.surface = tk.Canvas(self, bg="black", highlightthickness=0)
        self.surface.pack(fill="both", expand=True)

        self._photo = None      # keep a reference or Tk garbage-collects it
        self._image_id = None
        self._fallback_shown = 0
        self._move_off = (0, 0)

        self._apply_initial_geometry(initial_geometry)
        self._force_app_window()

        # Windows: the decode thread draws frames straight into the surface.
        # None elsewhere (or if GDI is unavailable): render() uses PhotoImage.
        self.presenter = (
            GdiPresenter.create(self.surface.winfo_id(), crop=self._crop)
            if isinstance(self.surface, tk.Frame) else None
        )
        # Resized or exposed: put the last frame back (nothing else paints
        # the surface), and re-target the decoder's size.
        self.surface.bind("<Configure>", self._on_surface_configure)
        self.surface.bind("<Expose>", self._schedule_redraw)

        # Wheel to resize. Bound on both the window and the surface so the
        # whole surface is interactive.
        for w in (self, self.surface):
            w.bind("<MouseWheel>", self._on_wheel)        # Windows / macOS
            w.bind("<Button-4>", self._on_wheel_linux_up)  # X11 scroll up
            w.bind("<Button-5>", self._on_wheel_linux_dn)  # X11 scroll down

        # Drag the top/bottom edge to crop, anywhere else to move (title-bar
        # like); the cursor turns into a double arrow over an edge. Bound on
        # the window only: the surface's bindtags include its toplevel, so
        # events on the surface reach these too, and binding both would run
        # each handler twice.
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Motion>", self._on_hover)
        self.bind("<Leave>", self._on_leave)

        # Right-click menu. Bound on the window only: the surface's bindtags
        # include its toplevel, so binding both would pop the menu twice.
        self._menu = tk.Menu(self, tearoff=0)
        self._menu.add_command(
            label="メニュー", command=lambda: self._run_menu_action(self._on_show_main)
        )
        self._menu.add_command(
            label="再接続", command=lambda: self._run_menu_action(self._on_reconnect)
        )
        self._reconnect_index = self._menu.index("end")
        self._menu.add_command(
            label="切り取りを解除", command=lambda: self._run_menu_action(self.reset_crop)
        )
        self._reset_crop_index = self._menu.index("end")
        self._menu.add_separator()
        self._menu.add_command(
            label="切断", command=lambda: self._run_menu_action(self._on_disconnect)
        )
        self.bind("<Button-3>", self._show_menu)

    # ---------- right-click menu ----------

    def _show_menu(self, event):
        available = self._can_reconnect is None or self._can_reconnect()
        self._menu.entryconfigure(
            self._reconnect_index, state="normal" if available else "disabled"
        )
        self._menu.entryconfigure(
            self._reset_crop_index,
            state="normal" if mirror_crop.is_cropped(self._crop) else "disabled",
        )
        try:
            self._menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                self._menu.grab_release()
            except tk.TclError:
                pass  # window already gone

    def _run_menu_action(self, callback):
        # Run once the menu has closed: 切断 destroys this window and its menu.
        if callback is not None:
            self.master.after_idle(callback)

    # ---------- geometry ----------

    def _apply_initial_geometry(self, initial_geometry):
        w = h = x = y = None
        parsed = _parse_geometry(initial_geometry) if initial_geometry else None
        if parsed is not None:
            w, _saved_h, x, y = parsed
        if not w or w < MIN_MIRROR_WIDTH:
            # Default: fit a tall phone within ~900px height.
            w = max(MIN_MIRROR_WIDTH, round(900 * self.aspect))
        h = mirror_crop.window_height(w, self.aspect, self._crop)
        if x is None or y is None:
            # Place near the control window.
            x = self.master.winfo_x() + self.master.winfo_width() + 20
            y = self.master.winfo_y()
        self.geometry(f"{w}x{h}+{x}+{y}")

    def current_geometry(self) -> str:
        return self.geometry()

    def set_topmost(self, on: bool):
        self._topmost = bool(on)
        self.attributes("-topmost", self._topmost)

    # ---------- Windows: make the borderless window shareable ----------

    def _force_app_window(self):
        """Make this borderless window enumerable by Alt+Tab and screen-share
        pickers (Discord/Zoom).

        overrideredirect(True) makes Tk create the OS window with
        WS_EX_TOOLWINDOW, which excludes it from the taskbar, Alt+Tab and the
        window lists those apps build. Swap in WS_EX_APPWINDOW so Windows treats
        it as a normal application window, then re-map it so the change is
        picked up. No-op on non-Windows platforms.
        """
        if sys.platform != "win32":
            return
        try:
            self.update_idletasks()
            user32 = ctypes.windll.user32
            user32.GetParent.restype = ctypes.c_void_p
            user32.GetParent.argtypes = [ctypes.c_void_p]
            user32.GetWindowLongW.restype = ctypes.c_long
            user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.SetWindowLongW.restype = ctypes.c_long
            user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]

            # winfo_id() is the inner Tk window; its parent is the OS top-level
            # wrapper that carries the window styles.
            hwnd = user32.GetParent(self.winfo_id()) or self.winfo_id()
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            style = (style & ~WS_EX_TOOLWINDOW) | WS_EX_APPWINDOW
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)

            # Hide + reshow so the taskbar / Alt+Tab / share pickers re-evaluate.
            self.withdraw()
            self.after(10, self._reshow)
        except (OSError, AttributeError, tk.TclError):
            pass

    def _reshow(self):
        try:
            self.deiconify()
            self.attributes("-topmost", self._topmost)
        except tk.TclError:
            pass

    # ---------- mouse: crop (top/bottom edge) or move (elsewhere) ----------

    def _edge_at(self, y_root: int):
        """The edge ("top" / "bottom") under screen y, or None.

        Uses the root coordinate: event.y is relative to whichever widget got
        the event (window or surface)."""
        return mirror_crop.hit_edge(y_root - self.winfo_rooty(), self.winfo_height())

    def _set_cursor(self, name: str):
        if name != self._cursor:
            self._cursor = name
            self.surface.configure(cursor=name)

    def _on_hover(self, event):
        if self._drag is not None:
            state = event.state if isinstance(event.state, int) else 0
            if state & 0x100:  # Button1Mask: the drag is still going
                return  # keep the double arrow for the whole drag
            # <Motion> without button 1 held: the ButtonRelease-1 that ends the
            # drag was lost (e.g. to the right-click menu). Drop the stale drag.
            self._drag = None
        on_edge = self._edge_at(event.y_root) is not None
        self._set_cursor(MIRROR_EDGE_CURSOR if on_edge else "")

    def _on_leave(self, _event):
        if self._drag is None:
            self._set_cursor("")

    def _on_press(self, event):
        edge = self._edge_at(event.y_root)
        if edge is None:
            self._drag = None
            self._start_move(event)
            return
        self._drag = {
            "edge": edge,
            "start_crop": self._crop,
            "start_y_root": event.y_root,
            "start_geom": (
                self.winfo_x(), self.winfo_y(), self.winfo_width(), self.winfo_height()
            ),
        }
        self._set_cursor(MIRROR_EDGE_CURSOR)

    def _on_drag(self, event):
        drag = self._drag
        if drag is None:
            self._on_move(event)
            return
        crop, geom = mirror_crop.drag_step(
            drag["start_geom"], self.aspect, drag["start_crop"], drag["edge"],
            event.y_root - drag["start_y_root"],
        )
        current = (self.winfo_x(), self.winfo_y(), self.winfo_width(), self.winfo_height())
        if crop != self._crop or geom != current:
            self._apply_crop(crop, geom)

    def _on_release(self, _event):
        self._drag = None
        px, py = self.winfo_pointerxy()
        inside = (
            self.winfo_rootx() <= px < self.winfo_rootx() + self.winfo_width()
            and self.winfo_rooty() <= py < self.winfo_rooty() + self.winfo_height()
        )
        on_edge = inside and self._edge_at(py) is not None
        self._set_cursor(MIRROR_EDGE_CURSOR if on_edge else "")

    def _apply_crop(self, crop, geom):
        """Show crop in a window at geom = (x, y, w, h)."""
        x, y, w, h = geom
        self._crop = crop
        if self.presenter is not None:
            # Before the resize, so the next frame already uses the new crop;
            # <Configure> sets it again with the final size.
            self.presenter.set_view(w, h, crop)
        self.geometry(f"{w}x{h}+{x}+{y}")
        if self.presenter is not None:
            # Apply the new geometry now rather than at idle time and draw the
            # frame straight away: the picture follows the drag at once, a
            # still phone screen sends no new frame, and after a top-edge drag
            # Windows leaves the old pixels top-aligned (shifted) until redrawn.
            self.update_idletasks()
            self.presenter.redraw()

    def reset_crop(self):
        """Show the whole frame again (right-click menu 切り取りを解除). The
        window grows around the picture, which stays where it is."""
        try:
            if not self.winfo_exists() or not mirror_crop.is_cropped(self._crop):
                return
        except tk.TclError:
            return  # window already gone (menu action ran after a disconnect)
        self._drag = None
        geom = mirror_crop.recrop_geometry(
            self.winfo_x(), self.winfo_y(), self.winfo_width(), self.winfo_height(),
            self.aspect, self._crop, mirror_crop.NO_CROP, "content",
        )
        self._apply_crop(mirror_crop.NO_CROP, geom)

    @property
    def crop(self):
        """The current (top, bottom) crop (see mirror_crop)."""
        return self._crop

    # ---------- move ----------

    def _start_move(self, event):
        self._move_off = (event.x_root - self.winfo_x(), event.y_root - self.winfo_y())

    def _on_move(self, event):
        x = event.x_root - self._move_off[0]
        y = event.y_root - self._move_off[1]
        self.geometry(f"+{x}+{y}")

    # ---------- resize (wheel) ----------

    def _on_wheel(self, event):
        self._zoom(1.1 if event.delta > 0 else 1 / 1.1)

    def _on_wheel_linux_up(self, _event):
        self._zoom(1.1)

    def _on_wheel_linux_dn(self, _event):
        self._zoom(1 / 1.1)

    def _zoom(self, factor: float):
        new_w = max(MIN_MIRROR_WIDTH, round(self.winfo_width() * factor))
        new_h = mirror_crop.window_height(new_w, self.aspect, self._crop)
        self.geometry(f"{new_w}x{new_h}+{self.winfo_x()}+{self.winfo_y()}")

    # ---------- rendering ----------

    @property
    def frames_shown(self) -> int:
        if self.presenter is not None:
            return self.presenter.presented
        return self._fallback_shown

    def _on_surface_configure(self, event):
        if self.presenter is not None:
            self.presenter.set_view(event.width, event.height, self._crop)
        if event.width > 1 and event.height > 1 and self._on_draw_size is not None:
            # Decode straight to the on-screen size: no per-frame resize later.
            # With a crop that is the full frame whose visible rows fill it.
            self._on_draw_size(mirror_crop.decode_size(
                self.src_w, self.src_h, self._crop, event.width, event.height
            ))
        self._schedule_redraw()

    def _schedule_redraw(self, _event=None):
        # after_idle: once pending geometry changes have been applied, so the
        # frame is drawn at the surface's final size.
        if self.presenter is not None:
            self.after_idle(self.presenter.redraw)

    def destroy(self):
        # Stop the decode thread drawing before the window handle goes away.
        if self.presenter is not None:
            self.presenter.close()
        super().destroy()

    def render(self, frame_bgra):
        """Show a frame from the Tk thread (first frame, or no GDI)."""
        if self.presenter is not None:
            self.presenter.present(frame_bgra)
            return
        canvas = self.surface
        if not isinstance(canvas, tk.Canvas):
            return  # GDI surface whose presenter could not be made
        canvas_w = canvas.winfo_width()
        canvas_h = canvas.winfo_height()
        if canvas_w <= 1 or canvas_h <= 1:
            return
        start, stop = mirror_crop.crop_rows(frame_bgra.shape[0], self._crop, canvas_h)
        frame_bgra = frame_bgra[start:stop]
        h, w = frame_bgra.shape[:2]
        # Scale to fit the canvas while preserving aspect (canvas already matches
        # the aspect, so this fills it with negligible letterboxing). Usually a
        # no-op: the decoder already scaled the frame to this size.
        draw_w, draw_h = _fit(w, h, canvas_w, canvas_h)

        image = Image.frombuffer(
            "RGB", (w, h), np.ascontiguousarray(frame_bgra), "raw", "BGRX", 0, 1
        )
        if (draw_w, draw_h) != (w, h):
            image = image.resize((draw_w, draw_h), Image.Resampling.BILINEAR)
        photo = ImageTk.PhotoImage(image)
        self._photo = photo
        self._fallback_shown += 1

        cx, cy = canvas_w // 2, canvas_h // 2
        if self._image_id is None:
            self._image_id = canvas.create_image(cx, cy, image=photo, anchor="center")
        else:
            canvas.coords(self._image_id, cx, cy)
            canvas.itemconfig(self._image_id, image=photo)


class App(tk.Tk):
    def __init__(self, start_hidden: bool = False, updated_from: str | None = None):
        """updated_from: the version this one replaced, when started right
        after a self-update (announced once)."""
        super().__init__()
        self.title("DroidMirror")
        self.minsize(320, 200)

        self._settings = load_settings()
        # Nothing saved yet: the very first launch on this PC.
        first_run = not self._settings
        saved_main = self._settings.get("main_geometry")
        if isinstance(saved_main, str) and saved_main:
            try:
                self.geometry(saved_main)
            except tk.TclError:
                self.geometry("420x260")
        else:
            self.geometry("420x260")

        self._frame_q: queue.Queue = queue.Queue(maxsize=1)
        self._status_q: queue.Queue = queue.Queue()
        self._hello_q: queue.Queue = queue.Queue()
        self._fps_q: queue.Queue = queue.Queue()
        self._connecting = False
        self._aspect = None              # phone width / height, from first frame
        self._phone_fps = None           # phone's fps setting (0 = unlimited)
        self.mirror: MirrorWindow | None = None
        # Set once the mirror exists: the decode thread then draws frames
        # into it directly instead of queueing them for the Tk thread.
        self._presenter: GdiPresenter | None = None
        self._shown_sample = None        # (time, frames_shown) for display fps
        self._mismatch_notice = None     # ((ip, phone version), time) last refused
        self._update_release: updater.Release | None = None  # newer release, once known
        self._update_busy = False        # downloading / installing an update
        self._update_announced: set[str] = set()  # versions already announced in the tray
        self._update_notice_until_connected = False  # "update the phone too" is showing

        self.client = StreamClient(
            on_frame=self._on_frame,
            on_status=self._queue_status,
            on_fps=self._queue_fps,
        )
        self.discovery = DiscoveryListener(on_hello=self._queue_hello)
        self._tray_icon = None
        self._phone_setup: phone_setup.PhoneSetupDialog | None = None

        self._build_ui()
        self._fit_height()

        # Migrate a stale autostart script (e.g. one without --background)
        # written by an older build to the current format.
        autostart.refresh_if_installed()

        # Keep a Start menu shortcut so Windows search finds the app. Off the
        # Tk thread: the first time it runs PowerShell (~1 s).
        threading.Thread(
            target=self._ensure_start_menu, daemon=True, name="DroidMirror-StartMenu"
        ).start()

        self.discovery.start()
        self._create_tray_icon()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(POLL_INTERVAL_MS, self._poll)

        if updater.supported():
            self.after(UPDATE_FIRST_CHECK_MS, self._check_for_update)
        if updated_from:
            # Give the tray icon a moment to appear before it shows a balloon.
            self.after(2000, self._announce_update_done, updated_from)

        # Login autostart (--background): stay hidden in the tray and keep
        # waiting for the phone, without popping the control window. Only hide
        # when there's a tray to reopen from; otherwise the app would be
        # unreachable, so fall back to showing the window.
        if start_hidden and self._tray_icon is not None:
            self.withdraw()
        elif first_run:
            # Someone who just downloaded the PC app most likely has no phone
            # app yet: offer the QR code right away.
            self.after(300, self._open_phone_setup)

    def report_callback_exception(self, exc, val, tb):
        # Tk callback errors (e.g. inside _poll) would otherwise vanish.
        log.error("exception in Tk callback", exc_info=(exc, val, tb))

    # ---------- system tray ----------

    def _create_tray_icon(self):
        if not _HAS_TRAY:
            return
        items = [pystray.MenuItem("開く", self._on_tray_open, default=True)]
        if updater.supported():
            # 「更新を確認」, or 「vX.Y.Z に更新」 once a newer release is known.
            items.append(pystray.MenuItem(self._tray_update_text, self._on_tray_update))
        items += [
            pystray.MenuItem("再起動", self._on_tray_restart),
            pystray.MenuItem("終了", self._on_tray_quit),
        ]
        menu = pystray.Menu(*items)
        self._tray_icon = pystray.Icon(
            "DroidMirror", _make_tray_image(), f"DroidMirror {version.label(__version__)}", menu
        )
        # pystray's run() blocks on its own message loop; keep it off the Tk
        # thread. Menu callbacks fire here, so they marshal back via after().
        threading.Thread(target=self._tray_icon.run, daemon=True).start()

    def _on_tray_open(self, _icon=None, _item=None):
        self.after(0, self._show_window)

    def _on_tray_quit(self, _icon=None, _item=None):
        self.after(0, self._quit_app)

    def _on_tray_restart(self, _icon=None, _item=None):
        self.after(0, self._restart_app)

    def _tray_update_text(self, _item=None) -> str:
        release = self._update_release
        if release is not None:
            return f"{version.label(release.version)} に更新"
        return "更新を確認"

    def _on_tray_update(self, _icon=None, _item=None):
        self.after(0, self._on_tray_update_ui)

    def _on_tray_update_ui(self):
        if self._update_release is not None:
            self._on_update_clicked()
        else:
            self._show_window()  # the result appears in the window
            self._check_for_update(manual=True)

    def _refresh_tray_menu(self):
        if self._tray_icon is not None:
            try:
                self._tray_icon.update_menu()
            except Exception:
                log.debug("tray menu refresh failed", exc_info=True)

    def _tray_notify(self, message: str):
        """Balloon from the tray icon: the window is often hidden there."""
        if self._tray_icon is not None:
            try:
                self._tray_icon.notify(message, "DroidMirror")
            except Exception:
                log.debug("tray notification failed", exc_info=True)

    def _call_soon(self, func, *args):
        """From a background thread: run func on the Tk thread."""
        try:
            self.after(0, func, *args)
        except (RuntimeError, tk.TclError):
            pass  # shutting down

    def _show_window(self):
        self.deiconify()
        self.lift()
        self.focus_force()

    def request_show(self):
        """Thread-safe: another launch of the app asked us to show up."""
        log.info("another launch asked to show the window")
        self.after(0, self._show_window)

    # ---------- self-update (packaged exe only) ----------

    def _set_update_notice(self, text: str | None, button: bool = False):
        self._update_notice_until_connected = False  # replaced, whatever it was
        if not text:
            self.update_var.set("")
            self.update_row.pack_forget()
            return
        self.update_var.set(text)
        if button:
            self.update_button.pack(side="right", padx=(8, 0))
        else:
            self.update_button.pack_forget()
        # Leave room for the button only when it is there.
        self.update_label.configure(wraplength=290 if button else 370)
        if not self.update_row.winfo_manager():
            self.update_row.pack(fill="x", pady=(0, 8), before=self.fps_label)
        self._fit_height()

    def _clear_update_notice_later(self, text: str, delay_ms: int):
        """Hide an informational notice after a while, unless it changed."""
        self.after(delay_ms, lambda: self.update_var.get() == text and self._set_update_notice(None))

    def _check_for_update(self, manual: bool = False):
        """Ask GitHub for a newer release in the background. The automatic
        check re-arms itself; manual ones (tray 「更新を確認」) report every
        outcome, automatic ones only a newer release."""
        if not manual:
            self.after(UPDATE_CHECK_INTERVAL_MS, self._check_for_update)
        if self._update_busy:
            return
        if manual:
            self._set_update_notice("更新を確認しています...")

        def work():
            try:
                release, error = updater.check_for_update(), None
            except Exception as e:  # offline, API error, rate limit, bad JSON
                release, error = None, e
            self._call_soon(self._on_update_checked, release, error, manual)

        threading.Thread(target=work, daemon=True, name="DroidMirror-UpdateCheck").start()

    def _on_update_checked(self, release, error, manual: bool):
        if self._update_busy:
            return
        if error is not None:
            log.info("update check failed: %s", error)
            if manual:
                text = f"更新を確認できませんでした（{error}）"
                self._set_update_notice(text)
                self._clear_update_notice_later(text, 15_000)
            return
        if release is None:
            log.info("no newer release than %s", __version__)
            if manual:
                text = f"最新版です（{version.label(__version__)}）"
                self._set_update_notice(text)
                self._clear_update_notice_later(text, 8_000)
            return
        log.info("update available: %s", release.version)
        self._update_release = release
        label = version.label(release.version)
        self._set_update_notice(f"新しいバージョン {label} があります", button=True)
        self._refresh_tray_menu()
        if release.version not in self._update_announced:
            self._update_announced.add(release.version)
            self._tray_notify(f"新しいバージョン {label} があります。トレイメニューの「{label} に更新」から入れ替えられます。")

    def _on_update_clicked(self):
        release = self._update_release
        if release is None or self._update_busy:
            return
        label = version.label(release.version)
        if self._connecting:
            self._show_window()
            if not messagebox.askokcancel(
                "DroidMirror",
                f"{label} に更新するため、ミラーリングを終了してアプリを再起動します。よろしいですか？",
                parent=self,
            ):
                return
        log.info("updating to %s", release.version)
        self._update_busy = True
        self.update_button.configure(state="disabled")
        self._set_update_notice(f"{label} をダウンロード中...", button=True)
        dest = updater.download_path()
        shown = [-1]

        def progress(done, total):
            if total <= 0:
                return
            percent = done * 100 // total
            if percent != shown[0]:  # at most ~100 UI updates
                shown[0] = percent
                self._call_soon(self.update_var.set, f"{label} をダウンロード中... {percent}%")

        def work():
            try:
                updater.download(release, dest, progress)
                error = None
            except updater.UpdateError as e:
                error = str(e)
            except Exception as e:
                log.exception("update download failed")
                error = f"ダウンロードに失敗しました: {e}"
            self._call_soon(self._on_update_downloaded, release, dest, error)

        threading.Thread(target=work, daemon=True, name="DroidMirror-UpdateDownload").start()

    def _on_update_downloaded(self, release, dest, error):
        old = None
        if error is None:
            try:
                old = updater.install(dest)
            except updater.UpdateError as e:
                error = str(e)
            except OSError as e:
                log.exception("update install failed")
                error = f"入れ替えに失敗しました: {e}"
        if error is None and not relaunch.spawn(self._relaunch_flags("--updated-from", __version__)):
            updater.rollback(old)
            error = "新しいバージョンを起動できませんでした"
        if error is not None:
            log.warning("update to %s failed: %s", release.version, error)
            self._update_busy = False
            self.update_button.configure(state="normal")
            self._set_update_notice(f"更新できませんでした: {error}", button=True)
            if self.state() == "withdrawn":
                self._tray_notify(f"更新できませんでした: {error}")
            return
        log.info("updated to %s; handing over to the new exe", release.version)
        self._quit_app()

    def _announce_update_done(self, previous: str):
        log.info("updated from %s to %s", previous, __version__)
        text = f"{version.label(__version__)} に更新しました（{version.label(previous)} から）"
        if version.major_minor(previous) != version.major_minor(__version__):
            # The phone app must match MAJOR.MINOR, so it needs updating too;
            # the QR dialog links the APK of exactly this release. Keep this
            # one up until the phone connects.
            text += "。スマホアプリも「スマホにアプリを入れる（QRコード）」から入れ直してください"
            self._set_update_notice(text)
            self._update_notice_until_connected = True
        else:
            self._set_update_notice(text)
            self._clear_update_notice_later(text, 20_000)
        if self.state() == "withdrawn":
            self._tray_notify(text)

    # ---------- Start menu shortcut ----------

    def _ensure_start_menu(self):
        # Background thread.
        recorded = self._settings.get("start_menu_shortcut")
        try:
            signature = startmenu.ensure(_make_tray_image(), recorded)
        except Exception:
            log.warning("could not create the Start menu shortcut", exc_info=True)
            return
        if signature != recorded:
            log.info("Start menu shortcut written: %s", startmenu.shortcut_path())
            try:
                self.after(0, self._remember_start_menu, signature)
            except RuntimeError:
                pass  # app already shutting down

    def _remember_start_menu(self, signature: str):
        self._settings["start_menu_shortcut"] = signature
        save_settings(self._settings)

    # ---------- UI ----------

    def _build_ui(self):
        frame = ttk.Frame(self, padding=20)
        frame.pack(fill="both", expand=True)

        # Packed first so it keeps its place when the window is small.
        ttk.Label(frame, text=version.label(__version__), foreground="#888").pack(
            side="bottom", anchor="e"
        )

        self.status_var = tk.StringVar(value="スマホの共有を待機中...")
        self.status_label = ttk.Label(frame, textvariable=self.status_var, foreground="#555")
        self.status_label.pack(anchor="w", pady=(0, 4))

        # Version mismatch with the phone; packed below the status only while
        # there is one.
        self.version_error_var = tk.StringVar(value="")
        self.version_error_label = ttk.Label(
            frame, textvariable=self.version_error_var, foreground="#c62828",
            wraplength=370, justify="left",
        )

        # Measured frame rate, shown only in unlimited mode. This control
        # window is deliberately the one NOT picked up by screen-share pickers,
        # so the overlay never appears in what others see.
        self.fps_var = tk.StringVar(value="")
        self.fps_label = ttk.Label(frame, textvariable=self.fps_var, foreground="#2a8a4a")
        self.fps_label.pack(anchor="w", pady=(0, 12))

        # Self-update notice ("new version" + 更新 button, progress, result);
        # packed above the fps line only while there is something to say.
        self.update_row = ttk.Frame(frame)
        self.update_var = tk.StringVar(value="")
        self.update_label = ttk.Label(
            self.update_row, textvariable=self.update_var, foreground="#1565c0",
            wraplength=370, justify="left",
        )
        self.update_label.pack(side="left", fill="x", expand=True)
        self.update_button = ttk.Button(
            self.update_row, text="更新", command=self._on_update_clicked
        )

        self.disconnect_button = ttk.Button(
            frame, text="切断", command=self._on_disconnect_clicked, state="disabled"
        )
        self.disconnect_button.pack(fill="x")

        ttk.Button(
            frame, text="スマホにアプリを入れる（QRコード）", command=self._open_phone_setup
        ).pack(fill="x", pady=(8, 0))

        self.topmost_var = tk.BooleanVar(value=bool(self._settings.get("topmost", True)))
        ttk.Checkbutton(
            frame,
            text="ミラー画面を最前面に表示",
            variable=self.topmost_var,
            command=self._on_topmost_toggle,
        ).pack(anchor="w", pady=(12, 0))

        self.autostart_var = tk.BooleanVar(value=autostart.is_installed())
        ttk.Checkbutton(
            frame,
            text="Windowsログイン時に自動起動",
            variable=self.autostart_var,
            command=self._on_autostart_toggle,
        ).pack(anchor="w", pady=(4, 0))

    def _open_phone_setup(self):
        dialog = self._phone_setup
        if dialog is not None and dialog.winfo_exists():
            dialog.show()
            return
        self._phone_setup = phone_setup.PhoneSetupDialog(self, __version__)
        self._phone_setup.show()

    def _on_autostart_toggle(self):
        try:
            if self.autostart_var.get():
                autostart.install()
            else:
                autostart.uninstall()
        except OSError as e:
            self.autostart_var.set(autostart.is_installed())
            self.status_var.set(f"自動起動の設定に失敗しました: {e}")

    # ---------- connect / disconnect ----------

    def _on_hello(self, ip: str, fps=None, phone_version=None):
        if self._connecting:
            return  # already connecting/connected; ignore repeat broadcasts
        if not version.compatible(__version__, phone_version):
            self._on_version_mismatch(ip, phone_version)
            return
        self._set_version_error(None)
        log.info("phone %s discovered at %s (fps=%s)", phone_version, ip, fps)
        self._phone_fps = fps
        self._set_connecting(True)
        self.status_var.set(f"{ip} を検出、接続中...")
        self.client.start(ip, PORT)

    def _on_version_mismatch(self, ip: str, phone_version):
        """Refuse a phone whose MAJOR.MINOR differs from ours (or that does not
        say, i.e. an older app). Show why here, and tell the phone so it shows
        the error too and stops sharing."""
        key = (ip, phone_version)
        now = time.monotonic()
        last = self._mismatch_notice
        # The phone repeats its hello every second until it hears from us.
        if last is not None and last[0] == key and now - last[1] < MISMATCH_RENOTIFY_S:
            return
        first_time = last is None or last[0] != key
        self._mismatch_notice = (key, now)
        log.warning(
            "phone at %s runs version %s, incompatible with ours (%s)",
            ip, phone_version, __version__,
        )
        self._set_version_error(
            "スマホアプリとバージョンが違うため接続できません"
            f"（PC: {version.label(__version__)} / スマホ: {version.label(phone_version)}）。"
            "両方のアプリを同じバージョンにしてください。"
        )
        if first_time and self.state() in ("withdrawn", "iconic"):
            # Waiting in the tray: the user just started sharing on the
            # phone and would otherwise see nothing happen.
            self.deiconify()
            self.lift()
        threading.Thread(
            target=send_version_notice, args=(ip, PORT), daemon=True,
            name="DroidMirror-VersionNotice",
        ).start()

    def _set_version_error(self, message):
        if not message:
            self.version_error_var.set("")
            self.version_error_label.pack_forget()
            return
        self.version_error_var.set(message)
        if not self.version_error_label.winfo_manager():
            self.version_error_label.pack(anchor="w", pady=(0, 8), after=self.status_label)
        self._fit_height()

    def _fit_height(self):
        """Grow the window if its content no longer fits (e.g. a saved size
        from before a line was added)."""
        self.update_idletasks()
        parsed = _parse_geometry(self.geometry())
        need = self.winfo_reqheight()
        if parsed is not None and parsed[1] < need:
            self.geometry(f"{parsed[0]}x{need}")

    def _on_disconnect_clicked(self):
        log.info("disconnect clicked")
        self._teardown_session()
        self.status_var.set("スマホの共有を待機中...")

    def _on_reconnect_clicked(self):
        # The mirror window stays up showing the last frame; the client
        # reports "connecting" then "connected" (or "error" if the phone has
        # stopped sharing, which closes the mirror as any session end does).
        if not self.client.reconnect():
            return
        log.info("reconnect clicked")
        self.status_var.set("再接続中...")
        self.fps_var.set("")
        self._shown_sample = None

    def _teardown_session(self):
        self.client.stop()
        self._destroy_mirror()
        self._set_connecting(False)
        self._aspect = None
        self._phone_fps = None
        self.fps_var.set("")

    def _set_connecting(self, connecting: bool):
        self._connecting = connecting
        self.disconnect_button.configure(state="normal" if connecting else "disabled")

    def _on_topmost_toggle(self):
        if self.mirror is not None:
            self.mirror.set_topmost(self.topmost_var.get())

    # ---------- mirror window lifecycle ----------

    def _ensure_mirror(self, src_w: int, src_h: int):
        if self.mirror is not None:
            return
        self.mirror = MirrorWindow(
            self,
            src_size=(src_w, src_h),
            initial_geometry=self._settings.get("mirror_geometry"),
            topmost=self.topmost_var.get(),
            on_draw_size=self.client.set_output_size,
            # Only brings the control window up (also out of the tray); the
            # mirror stays open and keeps streaming.
            on_show_main=self._show_window,
            on_reconnect=self._on_reconnect_clicked,
            on_disconnect=self._on_disconnect_clicked,
            can_reconnect=lambda: self.client.is_streaming,
            # Only a crop saved for this same stream size applies.
            initial_crop=mirror_crop.crop_from_setting(
                self._settings.get("mirror_crop"), (src_w, src_h)
            ),
        )
        self._presenter = self.mirror.presenter
        self._shown_sample = None

    def _destroy_mirror(self):
        self._presenter = None
        self._shown_sample = None
        if self.mirror is not None:
            # Capture geometry and crop for next time before destroying.
            self._remember_mirror()
            self.mirror.destroy()
            self.mirror = None
        self._drain_frame_queue()

    def _remember_mirror(self):
        """Copy the mirror window's geometry and crop into the settings (not
        saved to disk here). Call only while self.mirror exists."""
        mirror = self.mirror
        self._settings["mirror_geometry"] = mirror.current_geometry()
        # A crop saved for another stream size (other phone/orientation) is
        # kept when this session ended uncropped.
        value = mirror_crop.updated_crop_setting(
            self._settings.get("mirror_crop"), mirror.crop, (mirror.src_w, mirror.src_h)
        )
        if value is None:
            self._settings.pop("mirror_crop", None)
        else:
            self._settings["mirror_crop"] = value

    def _drain_frame_queue(self):
        try:
            while True:
                self._frame_q.get_nowait()
        except queue.Empty:
            pass

    # ---------- background -> UI bridges ----------

    def _on_frame(self, frame_bgra, src_w: int, src_h: int):
        # Decode thread. Once the mirror exists, draw right here: no queue,
        # no wait for the Tk timer, nothing on the Tk thread per frame.
        presenter = self._presenter
        if presenter is not None and presenter.present(frame_bgra):
            return
        self._queue_frame((frame_bgra, src_w, src_h))

    def _queue_frame(self, item):
        try:
            self._frame_q.get_nowait()  # drop older frame, keep only the latest
        except queue.Empty:
            pass
        try:
            self._frame_q.put_nowait(item)
        except queue.Full:
            pass

    def _queue_status(self, kind: str, message: str):
        self._status_q.put((kind, message))

    def _queue_hello(self, ip: str, fps=None, phone_version=None):
        self._hello_q.put((ip, fps, phone_version))

    def _queue_fps(self, fps: float):
        self._fps_q.put(fps)

    def _poll(self):
        try:
            ip, fps, phone_version = self._hello_q.get_nowait()
        except queue.Empty:
            pass
        else:
            self._on_hello(ip, fps, phone_version)

        while True:
            try:
                kind, message = self._status_q.get_nowait()
            except queue.Empty:
                break
            self._handle_status(kind, message)

        # Keep only the most recent fps sample, then show it.
        latest_fps = None
        while True:
            try:
                latest_fps = self._fps_q.get_nowait()
            except queue.Empty:
                break
        if latest_fps is not None:
            self._update_fps(latest_fps)

        try:
            item = self._frame_q.get_nowait()
        except queue.Empty:
            item = None
        if item is not None:
            self._render_frame(*item)

        self.after(POLL_INTERVAL_MS, self._poll)

    def _handle_status(self, kind: str, message: str):
        if kind == "connecting":
            self.status_var.set(message)
        elif kind == "connected":
            self.status_var.set("ミラーリング中")
            if self._update_notice_until_connected:
                # The phone app was updated to match: the reminder is done.
                self._update_notice_until_connected = False
                self._set_update_notice(None)
        elif kind in ("error", "stopped"):
            log.info("session ended (%s): %s", kind, message)
            self._destroy_mirror()
            self._set_connecting(False)
            self._aspect = None
            self._phone_fps = None
            self.fps_var.set("")
            self.status_var.set(message)

    def _update_fps(self, decode_fps: float):
        # Only in unlimited mode (phone fps == 0): at 30/60 the rate is fixed
        # and already known, so the measured number adds nothing.
        if not (self._connecting and self._phone_fps == 0):
            self.fps_var.set("")
            return
        # Show what actually reaches the screen next to what arrives from the
        # phone: a gap between the two means the PC side is the bottleneck.
        now = time.monotonic()
        shown = self.mirror.frames_shown if self.mirror is not None else 0
        prev, self._shown_sample = self._shown_sample, (now, shown)
        if prev is None or now <= prev[0] or shown < prev[1]:
            self.fps_var.set(f"実測: 受信 {decode_fps:.1f} fps")
            return
        shown_fps = (shown - prev[1]) / (now - prev[0])
        self.fps_var.set(f"実測: 表示 {shown_fps:.1f} fps / 受信 {decode_fps:.1f} fps")

    def _render_frame(self, frame_bgra, src_w: int, src_h: int):
        # Ignore stray frames left in the queue after a disconnect; otherwise the
        # leftover frame would recreate the mirror window we just destroyed.
        if not self._connecting:
            return
        if self._aspect is None:
            self._aspect = src_w / src_h
            log.info("first frame %dx%d", src_w, src_h)
            self.status_var.set(f"ミラーリング中: {src_w}x{src_h}")
            self._ensure_mirror(src_w, src_h)
        if self.mirror is not None:
            self.mirror.render(frame_bgra)

    # ---------- shutdown ----------

    def _on_close(self):
        # X / Alt+F4: hide to the tray and keep waiting in the background. With
        # no tray available, fall back to a real quit so the app is still
        # closable.
        if self._tray_icon is not None:
            self._persist_settings()
            self.withdraw()
        else:
            self._quit_app()

    def _restart_app(self):
        """Start a fresh receiver and quit this one (tray menu 再起動).

        The new process waits for this one to exit before it claims the
        single-instance lock; otherwise it would find this one still running
        and just exit. It keeps the current visibility: hidden in the tray
        stays hidden, an open window opens again."""
        log.info("restarting")
        if not relaunch.spawn(self._relaunch_flags()):
            return  # keep this one running rather than leave nothing
        self._quit_app()

    def _relaunch_flags(self, *extra: str) -> list[str]:
        flags = ["--wait-for-pid", str(os.getpid()), *extra]
        if self.state() == "withdrawn":
            flags.append("--background")
        return flags

    def _quit_app(self):
        if self._tray_icon is not None:
            self._tray_icon.stop()
            self._tray_icon = None
        self.discovery.stop()
        self.client.stop()
        self._persist_settings()
        self._destroy_mirror_silent()
        self.destroy()

    def _destroy_mirror_silent(self):
        self._presenter = None
        if self.mirror is not None:
            self.mirror.destroy()
            self.mirror = None

    def _persist_settings(self):
        self._settings["main_geometry"] = self.geometry()
        if self.mirror is not None:
            self._remember_mirror()
        self._settings["topmost"] = self.topmost_var.get()
        save_settings(self._settings)


def _arg_value(args: list[str], name: str):
    try:
        return args[args.index(name) + 1]
    except (ValueError, IndexError):
        return None


def main():
    setup_logging()
    args = sys.argv[1:]
    start_hidden = "--background" in args
    # Restart (tray menu 再起動 or after a self-update): let the old receiver
    # finish shutting down first, so its single-instance lock is free when we
    # claim it below.
    old_pid = _arg_value(args, "--wait-for-pid")
    if old_pid is not None and old_pid.isdigit():
        if not single_instance.wait_for_process_exit(int(old_pid), timeout_s=15):
            log.warning("restart: previous receiver (pid %s) still running after 15s", old_pid)
    instance = single_instance.claim()
    if instance is None:
        # Already running (typically in the tray after login autostart). A
        # second receiver would race it for the phone's single connection.
        if start_hidden:
            log.info("receiver already running; background launch exits")
        else:
            log.info("receiver already running; asking it to show its window")
            single_instance.request_show()
        return
    log.info("receiver starting (background=%s)", start_hidden)
    if updater.supported():
        # The previous exe after a self-update, or a download that never
        # finished. Only now that we own the lock: another launch must not
        # delete the download of the running receiver.
        threading.Thread(
            target=updater.cleanup_leftovers, daemon=True, name="DroidMirror-UpdateCleanup"
        ).start()
    app = App(start_hidden=start_hidden, updated_from=_arg_value(args, "--updated-from"))
    instance.watch(app.request_show)
    app.mainloop()


if __name__ == "__main__":
    main()
