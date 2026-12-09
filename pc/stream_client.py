"""Background networking + H.264 decode, decoupled from any UI.

Runs the TCP connect/retry loop and decode loop on a daemon thread and
reports frames/status back via callbacks. Callbacks fire on the background
thread, so callers must not touch UI widgets directly inside them.
"""

import logging
import socket
import threading
import time

import av
from av.video.reformatter import VideoReformatter

from version import __version__

log = logging.getLogger(__name__)

# Treat the link as dead after this long with no bytes at all. The phone
# re-sends its last frame every 0.5s even on a static screen, so silence this
# long means the WiFi link stalled without a FIN/RST ever reaching us.
STALL_TIMEOUT_S = 5.0

# First line sent to the phone on every connection: our version. The phone
# refuses (and stops sharing) when MAJOR.MINOR differ from its own.
PC_HELLO = f"DROIDMIRROR_PC|ver={__version__}\n".encode("ascii", "replace")
# Sent to the phone right before closing to reconnect. The phone then keeps
# sharing and waits for us, instead of ending the session as it does when we
# simply close. Phones without this support just see a close.
RECONNECT_REQUEST = b"RECONNECT\n"
# After asking to reconnect, wait this long for the phone to close its side
# before dropping the old connection ourselves (e.g. the link is stalled).
RECONNECT_CLOSE_WAIT_S = 2.0
# Keep trying to connect again for this long. The phone waits 15 s for us.
RECONNECT_TIMEOUT_S = 10.0


def _low_delay_flag():
    """AV_CODEC_FLAG_LOW_DELAY. PyAV 17 renamed the enum member from LOW_DELAY
    to low_delay, so look up both rather than silently losing the flag."""
    flags = av.codec.context.Flags
    for name in ("low_delay", "LOW_DELAY"):
        value = getattr(flags, name, None)
        if value is not None:
            return int(value)
    return None


class StreamClient:
    def __init__(self, on_frame, on_status, on_fps=None):
        """on_frame(ndarray BGRA, src_w, src_h) and on_status(str, str) are
        called from the background thread. The frame is a (h, w, 4) uint8 BGRA
        array, already scaled to the size given to set_output_size() (full
        resolution until then); src_w/src_h are the stream's own resolution.
        status kinds: 'connecting', 'connected', 'error', 'stopped'.
        on_fps(float), if given, is called about once a second with the
        measured decode (receive) frame rate."""
        self.on_frame = on_frame
        self.on_status = on_status
        self.on_fps = on_fps
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._sock: socket.socket | None = None
        self._output_size: tuple[int, int] | None = None
        self._reconnect_event = threading.Event()
        self._reconnect_at = 0.0

    def set_output_size(self, size: tuple[int, int] | None) -> None:
        """Scale frames to (width, height) before on_frame, or None for full
        resolution. Safe to call from any thread; applies from the next frame.

        Scaling here, on the decode thread with a reused multi-threaded
        swscale context (~1 ms at phone resolution), keeps the per-frame
        resize off the UI thread, where it used to cap the mirror's frame
        rate."""
        self._output_size = size

    @property
    def is_streaming(self) -> bool:
        """True while connected and not already reconnecting."""
        return self._sock is not None and not self._reconnect_event.is_set()

    def reconnect(self) -> bool:
        """Drop the connection and connect to the same phone again, without
        ending its screen sharing. Safe from any thread. False when there is
        no live connection to reconnect.

        Sends RECONNECT_REQUEST and half-closes. The phone sees the byte, then
        EOF, closes its side and waits for us; frames keep arriving (and
        showing) until that close reaches the decode thread, which then
        connects again on its own."""
        sock = self._sock
        if sock is None or self._stop_event.is_set() or self._reconnect_event.is_set():
            return False
        log.info("reconnect requested")
        self._reconnect_at = time.monotonic()
        self._reconnect_event.set()
        try:
            sock.sendall(RECONNECT_REQUEST)
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            # Already broken: drop it now and let the decode thread reconnect.
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        return True

    def start(self, ip: str, port: int = 5000) -> None:
        self._stop_event.clear()
        self._reconnect_event.clear()
        # A new session may have a different resolution: emit full-resolution
        # frames until the UI picks the size for this stream.
        self._output_size = None
        self._thread = threading.Thread(target=self._run, args=(ip, port), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _run(self, ip: str, port: int) -> None:
        self.on_status("connecting", f"{ip}:{port} に接続待機中...")
        sock = self._connect_with_retry(ip, port)
        if sock is None:
            self.on_status("stopped", "接続待機を中止しました")
            return
        while self._stream(sock, ip, port):
            # reconnect(): the phone kept sharing and is waiting for us.
            self._reconnect_event.clear()
            log.info("reconnecting to %s:%d", ip, port)
            self.on_status("connecting", "再接続中...")
            sock = self._connect_with_retry(ip, port, timeout_s=RECONNECT_TIMEOUT_S)
            if sock is None:
                if self._stop_event.is_set():
                    self.on_status("stopped", "切断しました")
                else:
                    log.warning("reconnect to %s:%d failed", ip, port)
                    self.on_status(
                        "error", "再接続できませんでした（スマホ側の共有が終了しています）"
                    )
                return

    def _stream(self, sock: socket.socket, ip: str, port: int) -> bool:
        """Decode one connection until it ends. Returns True when it ended
        because reconnect() asked for it, so the caller connects again;
        otherwise the session is over and its final status is reported."""
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        # A read timeout lets the recv loop wake up periodically to check
        # _stop_event even if Android never sends another byte.
        sock.settimeout(1.0)
        self._sock = sock
        log.info("connected to %s:%d", ip, port)
        self.on_status("connected", "接続しました。デコード開始...")

        # Decode the raw Annex-B stream directly via a CodecContext + parser.
        # This avoids av.open()'s format probing (which buffers ~5 MB before
        # it yields the first frame -> tens of seconds of startup latency).
        codec = av.CodecContext.create("h264", "r")
        # Single-threaded decode keeps end-to-end latency minimal (frame
        # threading would buffer several frames before emitting the first).
        try:
            codec.thread_type = "NONE"
            codec.thread_count = 1
        except Exception:
            pass
        try:
            low_delay = _low_delay_flag()
            if low_delay is not None:
                codec.flags |= low_delay
        except Exception:
            log.warning("could not enable low-delay decoding", exc_info=True)
        # Reused across frames so swscale keeps its context (and threads)
        # instead of rebuilding them every frame (~5 ms -> ~1 ms).
        reformatter = VideoReformatter()

        total_bytes = 0
        # Measure the real decode frame rate: count every decoded frame (not
        # just the ones we display) and report it ~once a second.
        fps_count = 0
        fps_t0 = time.monotonic()
        last_data = time.monotonic()
        try:
            # Our version first: the phone waits for it before it streams.
            sock.sendall(PC_HELLO)
            while not self._stop_event.is_set():
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    now = time.monotonic()
                    if (
                        self._reconnect_event.is_set()
                        and now - self._reconnect_at > RECONNECT_CLOSE_WAIT_S
                    ):
                        log.warning("phone did not close for the reconnect; dropping the link")
                        return True
                    if now - last_data > STALL_TIMEOUT_S:
                        log.warning(
                            "no data for %.0fs, treating link as dead (%d bytes total)",
                            STALL_TIMEOUT_S, total_bytes,
                        )
                        self.on_status("error", "ストリームが途絶えました（通信が止まっています）")
                        return False
                    continue
                if not chunk:
                    if self._reconnect_event.is_set():
                        log.info("phone closed for the reconnect (%d bytes total)", total_bytes)
                        return True
                    log.info("Android closed the stream (%d bytes total)", total_bytes)
                    self.on_status("stopped", "Android側がストリームを終了しました")
                    return False
                last_data = time.monotonic()
                total_bytes += len(chunk)

                # Split the byte stream into H.264 packets at NAL boundaries.
                packets = codec.parse(chunk)

                # Decode everything that arrived, but only emit the newest
                # frame in this batch. If we fall behind, this drops stale
                # frames instead of letting display latency grow unbounded.
                latest = None
                for packet in packets:
                    try:
                        for frame in codec.decode(packet):
                            latest = frame
                            fps_count += 1
                    except av.FFmpegError:
                        continue

                if latest is not None:
                    src_w, src_h = latest.width, latest.height
                    out_w, out_h = self._output_size or (src_w, src_h)
                    # BGRA (32bpp) is what Windows GDI blits natively.
                    bgra = reformatter.reformat(
                        latest, width=out_w, height=out_h, format="bgra",
                        interpolation="AREA", threads=0,
                    ).to_ndarray()
                    self.on_frame(bgra, src_w, src_h)

                if self.on_fps is not None:
                    now = time.monotonic()
                    elapsed = now - fps_t0
                    if elapsed >= 1.0:
                        self.on_fps(fps_count / elapsed)
                        fps_count = 0
                        fps_t0 = now
        except OSError as e:
            if not self._stop_event.is_set():
                if self._reconnect_event.is_set():
                    log.info("link dropped for the reconnect: %s", e)
                    return True
                log.warning("socket error: %s", e)
                self.on_status("error", f"通信エラー: {e}")
                return False
        except Exception as e:
            # Anything else (e.g. a PyAV parse/convert error) would otherwise
            # end this thread silently, leaving the UI "connected" with a
            # frozen last frame and ignoring the phone's reconnect broadcasts.
            log.exception("decode loop crashed")
            self.on_status("error", f"デコードエラー: {e}")
            return False
        finally:
            try:
                sock.close()
            except OSError:
                pass
            self._sock = None

        self.on_status("stopped", "切断しました")
        return False

    def _connect_with_retry(
        self, ip: str, port: int, timeout_s: float | None = None
    ) -> socket.socket | None:
        """Connect, retrying every second until stop() (or, with timeout_s,
        until that long has passed). None when it gave up."""
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        while not self._stop_event.is_set():
            try:
                return socket.create_connection((ip, port), timeout=5)
            except OSError:
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                if self._stop_event.wait(1):
                    return None
        return None


def send_version_notice(ip: str, port: int = 5000, timeout_s: float = 3.0) -> bool:
    """Tell a phone with an incompatible version why we will not stream from
    it: connect, send our version line, and hang up. A current phone app then
    shows the mismatch and stops sharing; an older one just sees the PC hang
    up and stops sharing too. Blocks up to ~2 * timeout_s, so call it off the
    UI thread. False if the phone could not be reached."""
    try:
        with socket.create_connection((ip, port), timeout=timeout_s) as sock:
            sock.sendall(PC_HELLO)
            sock.shutdown(socket.SHUT_WR)
            # Wait for the phone to hang up first, so it surely reads our line
            # before we close. An older phone streams video meanwhile: drop it.
            deadline = time.monotonic() + timeout_s
            try:
                while time.monotonic() < deadline and sock.recv(65536):
                    pass
            except socket.timeout:
                pass
    except OSError as e:
        log.info("could not tell %s:%d about the version mismatch: %s", ip, port, e)
        return False
    return True
