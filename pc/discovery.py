"""Listens for the phone's UDP discovery broadcast so the PC can auto-connect
without the user typing an IP address.

Runs on a daemon thread, decoupled from any UI, mirroring StreamClient's shape.
"""

import socket
import threading

PORT = 5001
HELLO_PREFIX = b"DROIDMIRROR_HELLO_V1"


def _parse_hello(data: bytes):
    """Validate a discovery datagram and extract the phone's settings.

    Returns (is_hello, fps, version). fps is the phone's chosen frame rate
    (0 means unlimited) from an optional ``|fps=<n>`` field; version is its
    app version from ``|ver=<x.y.z>``. Each is None when absent (older
    phones).
    """
    if not data.startswith(HELLO_PREFIX):
        return False, None, None
    fps = version = None
    for part in data.decode("ascii", "ignore").split("|")[1:]:
        key, _, val = part.partition("=")
        if key == "fps":
            try:
                fps = int(val)
            except ValueError:
                fps = None
        elif key == "ver":
            version = val.strip() or None
    return True, fps, version


class DiscoveryListener:
    def __init__(self, on_hello):
        """on_hello(ip: str, fps, version) is called from the background thread
        whenever a phone announces itself. fps is the phone's frame rate
        (0 = unlimited) and version its app version; either is None when
        unknown."""
        self.on_hello = on_hello
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def start(self) -> None:
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _run(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(1.0)
        try:
            sock.bind(("0.0.0.0", PORT))
        except OSError:
            return
        try:
            while not self._stop_event.is_set():
                try:
                    data, addr = sock.recvfrom(1024)
                except socket.timeout:
                    continue
                is_hello, fps, version = _parse_hello(data)
                if is_hello:
                    self.on_hello(addr[0], fps, version)
        finally:
            sock.close()
