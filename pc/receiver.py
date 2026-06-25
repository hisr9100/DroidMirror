"""DroidMirror PC receiver - Tkinter GUI (two-window layout).

- Window 1 (App, tk.Tk): always-visible control window. Enter the IP, connect/
  disconnect, see status, toggle the mirror window's always-on-top.
- Window 2 (MirrorWindow, tk.Toplevel): borderless video window. Shows the live
  frames, aspect-locked. Wheel = zoom, drag = move. Created on the first frame,
  destroyed on disconnect.
"""

import ctypes
import json
import queue
import sys
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from PIL import Image, ImageTk

from stream_client import StreamClient

PORT = 5000
MIN_MIRROR_WIDTH = 160

# Render-loop tick. Kept well below a frame interval (8ms ~= 125Hz ceiling) so
# the display never caps the mirror's frame rate; the phone's chosen fps (up to
# 60) is the real limit. Polling is cheap: it just drains two small queues.
POLL_INTERVAL_MS = 8

# Win32 window-style constants, used to make the borderless mirror window
# enumerable by Alt+Tab and screen-share pickers (Discord/Zoom).
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000

# Persist the last-used IP, window geometries and options between runs. Stored
# in the user's home dir so it does not pollute the repository.
SETTINGS_PATH = Path.home() / ".droidmirror.json"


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
    def __init__(self):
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
        self._connecting = False
        self._aspect = None              # phone width / height, from first frame
        self.mirror: MirrorWindow | None = None

        self.client = StreamClient(on_frame=self._queue_frame, on_status=self._queue_status)

        self._build_ui()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(POLL_INTERVAL_MS, self._poll)

    # ---------- UI ----------

    def _build_ui(self):
        frame = ttk.Frame(self, padding=20)
        frame.pack(fill="both", expand=True)

        ttk.Label(frame, text="Android端末のIPアドレス").pack(anchor="w")

        octets_row = ttk.Frame(frame)
        octets_row.pack(pady=(4, 12))

        saved_ip = self._settings.get("ip")
        if isinstance(saved_ip, list) and len(saved_ip) == 4:
            defaults = tuple(str(o) for o in saved_ip)
        else:
            defaults = ("192", "168", "", "")
        validate_cmd = self.register(self._validate_octet)
        self.octet_vars = []
        self.octet_entries = []
        for i, default in enumerate(defaults):
            var = tk.StringVar(value=default)
            entry = ttk.Entry(
                octets_row,
                textvariable=var,
                width=4,
                justify="center",
                validate="key",
                validatecommand=(validate_cmd, "%P"),
            )
            entry.grid(row=0, column=i * 2)
            entry.bind("<KeyRelease>", lambda e, idx=i: self._on_octet_key(e, idx))
            entry.bind("<Return>", lambda _e: self._on_connect_clicked())
            self.octet_vars.append(var)
            self.octet_entries.append(entry)
            if i < 3:
                ttk.Label(octets_row, text=".").grid(row=0, column=i * 2 + 1, padx=4)

        self.connect_button = ttk.Button(frame, text="接続", command=self._on_connect_clicked)
        self.connect_button.pack(fill="x")

        self.topmost_var = tk.BooleanVar(value=bool(self._settings.get("topmost", True)))
        ttk.Checkbutton(
            frame,
            text="ミラー画面を最前面に表示",
            variable=self.topmost_var,
            command=self._on_topmost_toggle,
        ).pack(anchor="w", pady=(12, 0))

        self.status_var = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.status_var, foreground="#555").pack(
            anchor="w", pady=(12, 0)
        )

    @staticmethod
    def _validate_octet(proposed: str) -> bool:
        if proposed == "":
            return True
        if not proposed.isdigit() or len(proposed) > 3:
            return False
        return int(proposed) <= 255

    def _on_octet_key(self, event, idx: int):
        # Auto-advance to the next box once this one looks "full".
        if event.keysym == "period":
            if idx < 3:
                self.octet_entries[idx + 1].focus_set()
            return
        value = self.octet_vars[idx].get()
        if len(value) >= 3 and idx < 3:
            self.octet_entries[idx + 1].focus_set()

    # ---------- connect / disconnect ----------

    def _on_connect_clicked(self):
        if self._connecting:
            self._teardown_session()
            self.status_var.set("切断しました")
            return

        octets = [v.get().strip() for v in self.octet_vars]
        if any(o == "" for o in octets):
            self.status_var.set("IPアドレスを入力してください")
            return
        ip = ".".join(octets)

        self._set_connecting(True)
        self.status_var.set("接続待機中...")
        self.client.start(ip, PORT)

    def _teardown_session(self):
        self.client.stop()
        self._destroy_mirror()
        self._set_connecting(False)
        self._aspect = None

    def _set_connecting(self, connecting: bool):
        self._connecting = connecting
        state = "disabled" if connecting else "normal"
        for entry in self.octet_entries:
            entry.configure(state=state)
        self.connect_button.configure(text="切断" if connecting else "接続")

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

    def _poll(self):
        while True:
            try:
                kind, message = self._status_q.get_nowait()
            except queue.Empty:
                break
            self._handle_status(kind, message)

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
            self._destroy_mirror()
            self._set_connecting(False)
            self._aspect = None
            self.status_var.set(message)

    def _render_frame(self, frame_bgr):
        # Ignore stray frames left in the queue after a disconnect; otherwise the
        # leftover frame would recreate the mirror window we just destroyed.
        if not self._connecting:
            return
        if self._aspect is None:
            h, w = frame_bgr.shape[:2]
            self._aspect = w / h
            self.status_var.set(f"ミラーリング中: {w}x{h}")
            self._ensure_mirror(self._aspect)
        if self.mirror is not None:
            self.mirror.render(frame_bgr)

    # ---------- shutdown ----------

    def _on_close(self):
        self.client.stop()
        self._persist_settings()
        self._destroy_mirror_silent()
        self.destroy()

    def _destroy_mirror_silent(self):
        if self.mirror is not None:
            self.mirror.destroy()
            self.mirror = None

    def _persist_settings(self):
        self._settings["ip"] = [v.get().strip() for v in self.octet_vars]
        self._settings["main_geometry"] = self.geometry()
        if self.mirror is not None:
            self._settings["mirror_geometry"] = self.mirror.current_geometry()
        self._settings["topmost"] = self.topmost_var.get()
        save_settings(self._settings)


if __name__ == "__main__":
    App().mainloop()
