"""DroidMirror PC receiver - Tkinter GUI (two-window layout).

- Window 1 (App, tk.Tk): always-visible control window. Listens for the
  phone's discovery broadcast and auto-connects; shows status, a manual
  disconnect button, and toggles the mirror window's always-on-top. Closing it
  (X / Alt+F4) hides it to the system tray instead of quitting, so it keeps
  waiting for the phone in the background. Quit from the tray menu.
- Window 2 (MirrorWindow, tk.Toplevel): borderless video window. Shows the live
  frames, aspect-locked. Wheel = zoom, drag = move. Created on the first frame,
  destroyed on disconnect.
"""

import ctypes
import json
import logging
import logging.handlers
import queue
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from PIL import Image, ImageDraw, ImageTk

import autostart
from discovery import DiscoveryListener
from stream_client import StreamClient

try:
    import pystray
    _HAS_TRAY = True
except ImportError:
    pystray = None
    _HAS_TRAY = False

PORT = 5000
MIN_MIRROR_WIDTH = 160

# Render-loop tick. Kept well below a frame interval (4ms ~= 250Hz ceiling) so
# the display never caps the mirror's frame rate; the phone's chosen fps is the
# real limit, including "unlimited" mode (the phone's display refresh rate, e.g.
# 120Hz). Polling is cheap: it just drains two small queues.
POLL_INTERVAL_MS = 4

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


class MirrorWindow(tk.Toplevel):
    """Borderless, aspect-locked video window."""

    def __init__(self, master, aspect: float, initial_geometry, topmost: bool):
        super().__init__(master)
        self.aspect = aspect
        self._topmost = bool(topmost)
        # Title is invisible (no title bar) but is read by screen-share pickers
        # as the window's display name. Kept distinct from the control window's
        # "DroidMirror" title so the two are easy to tell apart in the picker.
        self.title("DroidMirror - ミラー画面")
        self.overrideredirect(True)
        self.configure(bg="black")
        self.attributes("-topmost", self._topmost)

        self.canvas = tk.Canvas(self, bg="black", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)

        self._photo = None      # keep a reference or Tk garbage-collects it
        self._image_id = None
        self._move_off = (0, 0)

        self._apply_initial_geometry(initial_geometry)
        self._force_app_window()

        # Drag to move (title-bar-like), wheel to resize. Bound on both the
        # window and the canvas so the whole surface is interactive.
        for w in (self, self.canvas):
            w.bind("<ButtonPress-1>", self._start_move)
            w.bind("<B1-Motion>", self._on_move)
            w.bind("<MouseWheel>", self._on_wheel)        # Windows / macOS
            w.bind("<Button-4>", self._on_wheel_linux_up)  # X11 scroll up
            w.bind("<Button-5>", self._on_wheel_linux_dn)  # X11 scroll down

    # ---------- geometry ----------

    def _apply_initial_geometry(self, initial_geometry):
        w = h = x = y = None
        parsed = _parse_geometry(initial_geometry) if initial_geometry else None
        if parsed is not None:
            w, _saved_h, x, y = parsed
        if not w or w < MIN_MIRROR_WIDTH:
            # Default: fit a tall phone within ~900px height.
            w = max(MIN_MIRROR_WIDTH, round(900 * self.aspect))
        h = max(1, round(w / self.aspect))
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
        new_h = max(1, round(new_w / self.aspect))
        self.geometry(f"{new_w}x{new_h}+{self.winfo_x()}+{self.winfo_y()}")

    # ---------- rendering ----------

    def render(self, frame_bgr):
        canvas_w = self.canvas.winfo_width()
        canvas_h = self.canvas.winfo_height()
        if canvas_w <= 1 or canvas_h <= 1:
            return
        h, w = frame_bgr.shape[:2]
        # Scale to fit the canvas while preserving aspect (canvas already matches
        # the aspect, so this fills it with negligible letterboxing).
        scale = min(canvas_w / w, canvas_h / h)
        draw_w = max(1, round(w * scale))
        draw_h = max(1, round(h * scale))

        image = Image.fromarray(frame_bgr[:, :, ::-1])  # BGR -> RGB
        image = image.resize((draw_w, draw_h), Image.Resampling.BILINEAR)
        photo = ImageTk.PhotoImage(image)
        self._photo = photo

        cx, cy = canvas_w // 2, canvas_h // 2
        if self._image_id is None:
            self._image_id = self.canvas.create_image(cx, cy, image=photo, anchor="center")
        else:
            self.canvas.coords(self._image_id, cx, cy)
            self.canvas.itemconfig(self._image_id, image=photo)


class App(tk.Tk):
    def __init__(self, start_hidden: bool = False):
        super().__init__()
        self.title("DroidMirror")
        self.minsize(320, 200)

        self._settings = load_settings()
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

        self.client = StreamClient(
            on_frame=self._queue_frame,
            on_status=self._queue_status,
            on_fps=self._queue_fps,
        )
        self.discovery = DiscoveryListener(on_hello=self._queue_hello)
        self._tray_icon = None

        self._build_ui()

        # Migrate a stale autostart script (e.g. one without --background)
        # written by an older build to the current format.
        autostart.refresh_if_installed()

        self.discovery.start()
        self._create_tray_icon()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(POLL_INTERVAL_MS, self._poll)

        # Login autostart (--background): stay hidden in the tray and keep
        # waiting for the phone, without popping the control window. Only hide
        # when there's a tray to reopen from; otherwise the app would be
        # unreachable, so fall back to showing the window.
        if start_hidden and self._tray_icon is not None:
            self.withdraw()

    def report_callback_exception(self, exc, val, tb):
        # Tk callback errors (e.g. inside _poll) would otherwise vanish.
        log.error("exception in Tk callback", exc_info=(exc, val, tb))

    # ---------- system tray ----------

    def _create_tray_icon(self):
        if not _HAS_TRAY:
            return
        menu = pystray.Menu(
            pystray.MenuItem("開く", self._on_tray_open, default=True),
            pystray.MenuItem("終了", self._on_tray_quit),
        )
        self._tray_icon = pystray.Icon(
            "DroidMirror", _make_tray_image(), "DroidMirror", menu
        )
        # pystray's run() blocks on its own message loop; keep it off the Tk
        # thread. Menu callbacks fire here, so they marshal back via after().
        threading.Thread(target=self._tray_icon.run, daemon=True).start()

    def _on_tray_open(self, _icon=None, _item=None):
        self.after(0, self._show_window)

    def _on_tray_quit(self, _icon=None, _item=None):
        self.after(0, self._quit_app)

    def _show_window(self):
        self.deiconify()
        self.lift()
        self.focus_force()

    # ---------- UI ----------

    def _build_ui(self):
        frame = ttk.Frame(self, padding=20)
        frame.pack(fill="both", expand=True)

        self.status_var = tk.StringVar(value="スマホの共有を待機中...")
        ttk.Label(frame, textvariable=self.status_var, foreground="#555").pack(
            anchor="w", pady=(0, 4)
        )

        # Measured frame rate, shown only in unlimited mode. This control
        # window is deliberately the one NOT picked up by screen-share pickers,
        # so the overlay never appears in what others see.
        self.fps_var = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.fps_var, foreground="#2a8a4a").pack(
            anchor="w", pady=(0, 12)
        )

        self.disconnect_button = ttk.Button(
            frame, text="切断", command=self._on_disconnect_clicked, state="disabled"
        )
        self.disconnect_button.pack(fill="x")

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

    def _on_hello(self, ip: str, fps=None):
        if self._connecting:
            return  # already connecting/connected; ignore repeat broadcasts
        log.info("phone discovered at %s (fps=%s)", ip, fps)
        self._phone_fps = fps
        self._set_connecting(True)
        self.status_var.set(f"{ip} を検出、接続中...")
        self.client.start(ip, PORT)

    def _on_disconnect_clicked(self):
        log.info("disconnect clicked")
        self._teardown_session()
        self.status_var.set("スマホの共有を待機中...")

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

    def _ensure_mirror(self, aspect: float):
        if self.mirror is not None:
            return
        self.mirror = MirrorWindow(
            self,
            aspect=aspect,
            initial_geometry=self._settings.get("mirror_geometry"),
            topmost=self.topmost_var.get(),
        )

    def _destroy_mirror(self):
        if self.mirror is not None:
            # Capture geometry for next time before destroying.
            self._settings["mirror_geometry"] = self.mirror.current_geometry()
            self.mirror.destroy()
            self.mirror = None
        self._drain_frame_queue()

    def _drain_frame_queue(self):
        try:
            while True:
                self._frame_q.get_nowait()
        except queue.Empty:
            pass

    # ---------- background -> UI bridges ----------

    def _queue_frame(self, frame_bgr):
        try:
            self._frame_q.get_nowait()  # drop older frame, keep only the latest
        except queue.Empty:
            pass
        try:
            self._frame_q.put_nowait(frame_bgr)
        except queue.Full:
            pass

    def _queue_status(self, kind: str, message: str):
        self._status_q.put((kind, message))

    def _queue_hello(self, ip: str, fps=None):
        self._hello_q.put((ip, fps))

    def _queue_fps(self, fps: float):
        self._fps_q.put(fps)

    def _poll(self):
        try:
            ip, fps = self._hello_q.get_nowait()
        except queue.Empty:
            pass
        else:
            self._on_hello(ip, fps)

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
            frame_bgr = self._frame_q.get_nowait()
        except queue.Empty:
            frame_bgr = None
        if frame_bgr is not None:
            self._render_frame(frame_bgr)

        self.after(POLL_INTERVAL_MS, self._poll)

    def _handle_status(self, kind: str, message: str):
        if kind == "connecting":
            self.status_var.set(message)
        elif kind == "connected":
            self.status_var.set("ミラーリング中")
        elif kind in ("error", "stopped"):
            log.info("session ended (%s): %s", kind, message)
            self._destroy_mirror()
            self._set_connecting(False)
            self._aspect = None
            self._phone_fps = None
            self.fps_var.set("")
            self.status_var.set(message)

    def _update_fps(self, fps: float):
        # Only in unlimited mode (phone fps == 0): at 30/60 the rate is fixed
        # and already known, so the measured number adds nothing.
        if self._connecting and self._phone_fps == 0:
            self.fps_var.set(f"実測: {fps:.1f} fps")
        else:
            self.fps_var.set("")

    def _render_frame(self, frame_bgr):
        # Ignore stray frames left in the queue after a disconnect; otherwise the
        # leftover frame would recreate the mirror window we just destroyed.
        if not self._connecting:
            return
        if self._aspect is None:
            h, w = frame_bgr.shape[:2]
            self._aspect = w / h
            log.info("first frame %dx%d", w, h)
            self.status_var.set(f"ミラーリング中: {w}x{h}")
            self._ensure_mirror(self._aspect)
        if self.mirror is not None:
            self.mirror.render(frame_bgr)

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
        if self.mirror is not None:
            self.mirror.destroy()
            self.mirror = None

    def _persist_settings(self):
        self._settings["main_geometry"] = self.geometry()
        if self.mirror is not None:
            self._settings["mirror_geometry"] = self.mirror.current_geometry()
        self._settings["topmost"] = self.topmost_var.get()
        save_settings(self._settings)


if __name__ == "__main__":
    setup_logging()
    start_hidden = "--background" in sys.argv[1:]
    log.info("receiver starting (background=%s)", start_hidden)
    App(start_hidden=start_hidden).mainloop()
