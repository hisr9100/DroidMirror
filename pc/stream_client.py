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

log = logging.getLogger(__name__)

# Treat the link as dead after this long with no bytes at all. The phone
# re-sends its last frame every 0.5s even on a static screen, so silence this
# long means the WiFi link stalled without a FIN/RST ever reaching us.
STALL_TIMEOUT_S = 5.0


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

    def set_output_size(self, size: tuple[int, int] | None) -> None:
        """Scale frames to (width, height) before on_frame, or None for full
        resolution. Safe to call from any thread; applies from the next frame.

        Scaling here, on the decode thread with a reused multi-threaded
        swscale context (~1 ms at phone resolution), keeps the per-frame
        resize off the UI thread, where it used to cap the mirror's frame
        rate."""
        self._output_size = size

    def start(self, ip: str, port: int = 5000) -> None:
        self._stop_event.clear()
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
            while not self._stop_event.is_set():
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    if time.monotonic() - last_data > STALL_TIMEOUT_S:
                        log.warning(
                            "no data for %.0fs, treating link as dead (%d bytes total)",
                            STALL_TIMEOUT_S, total_bytes,
                        )
                        self.on_status("error", "ストリームが途絶えました（通信が止まっています）")
                        return
                    continue
                if not chunk:
                    log.info("Android closed the stream (%d bytes total)", total_bytes)
                    self.on_status("stopped", "Android側がストリームを終了しました")
                    return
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
                log.warning("socket error: %s", e)
                self.on_status("error", f"通信エラー: {e}")
                return
        except Exception as e:
            # Anything else (e.g. a PyAV parse/convert error) would otherwise
            # end this thread silently, leaving the UI "connected" with a
            # frozen last frame and ignoring the phone's reconnect broadcasts.
            log.exception("decode loop crashed")
            self.on_status("error", f"デコードエラー: {e}")
            return
        finally:
            try:
                sock.close()
            except OSError:
                pass
            self._sock = None

        if self._stop_event.is_set():
            self.on_status("stopped", "切断しました")

    def _connect_with_retry(self, ip: str, port: int) -> socket.socket | None:
        while not self._stop_event.is_set():
            try:
                return socket.create_connection((ip, port), timeout=5)
            except OSError:
                if self._stop_event.wait(1):
                    return None
        return None
