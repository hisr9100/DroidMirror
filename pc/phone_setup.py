"""「スマホにアプリを入れる」画面: the phone app's download link as a QR code.

The person scans it with the phone's camera, which opens the APK's download
on GitHub Releases, so the APK never has to be copied from the PC by hand.

The link points at the APK of this receiver's own release, not the latest one:
PC and phone only work together when MAJOR.MINOR match.
"""

import io
import tkinter as tk
from tkinter import ttk

import segno
from PIL import Image, ImageTk

import version

REPO = "hisr9100/DroidMirror"
APK_NAME = "DroidMirror.apk"

# No spaces inside the steps: Tk wraps at the first space it finds, which in
# Japanese text breaks lines in odd places.
STEPS = (
    "スマホのカメラでこのQRコードを読み取り、出てきたリンクを開きます。",
    "「DroidMirror.apk」のダウンロードが始まります。"
    "「有害な可能性があります」と出たら「ダウンロード」を押します。",
    "ダウンロードしたファイルを開いて「インストール」を押します。"
    "「不明なアプリ」の許可を求められたら、設定で許可してから戻ります。",
    "DroidMirrorアプリを開いて「Start」を押し、画面共有の確認で「開始」を押すと、"
    "このPCに自動で表示されます（スマホとPCは同じネットワークにつないでください）。",
)

TEXT_WIDTH = 340


def apk_url(app_version: str | None) -> str:
    """Download link of the APK released together with ``app_version``; the
    latest release's when the version is unknown."""
    if version.major_minor(app_version) is not None:
        return f"https://github.com/{REPO}/releases/download/v{app_version}/{APK_NAME}"
    return f"https://github.com/{REPO}/releases/latest/download/{APK_NAME}"


def qr_image(text: str, scale: int = 6) -> Image.Image:
    """A black-on-white QR code for ``text``, with the standard quiet zone."""
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="png", scale=scale, border=4)
    buf.seek(0)
    img = Image.open(buf)
    img.load()
    return img.convert("RGB")


class PhoneSetupDialog(tk.Toplevel):
    def __init__(self, master, app_version: str | None):
        super().__init__(master)
        self.title("スマホにアプリを入れる")
        self.resizable(False, False)

        url = apk_url(app_version)
        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)

        ttk.Label(
            frame,
            text="スマホにDroidMirrorアプリを入れる",
            font=("", 12, "bold"),
        ).pack(anchor="w", pady=(0, 8))

        # Keep a reference: Tk drops the image once the Python object is gone.
        self._photo = ImageTk.PhotoImage(qr_image(url))
        tk.Label(frame, image=self._photo, borderwidth=0).pack(pady=(0, 10))

        steps = ttk.Frame(frame)
        steps.pack(fill="x")
        for row, step in enumerate(STEPS):
            ttk.Label(steps, text=f"{row + 1}.").grid(row=row, column=0, sticky="nw", padx=(0, 6))
            ttk.Label(steps, text=step, wraplength=TEXT_WIDTH, justify="left").grid(
                row=row, column=1, sticky="w", pady=(0, 4)
            )

        ttk.Label(
            frame,
            text="QRコードが読めないときは、このアドレスをスマホのブラウザで開いてください:",
            wraplength=TEXT_WIDTH + 20, justify="left", foreground="#555",
        ).pack(anchor="w", pady=(8, 2))
        # A label rather than an entry so the whole address stays visible
        # (Tk breaks the long word across lines); 「アドレスをコピー」 copies it.
        ttk.Label(frame, text=url, wraplength=TEXT_WIDTH + 20, justify="left").pack(anchor="w")

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(12, 0))
        ttk.Button(buttons, text="アドレスをコピー", command=lambda: self._copy(url)).pack(
            side="left"
        )
        ttk.Button(buttons, text="閉じる", command=self.destroy).pack(side="right")

        self.bind("<Escape>", lambda _e: self.destroy())

    def _copy(self, url: str):
        self.clipboard_clear()
        self.clipboard_append(url)

    def show(self):
        self.deiconify()
        self.lift()
        self.focus_force()
