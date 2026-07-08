"""Listens for the phone's UDP discovery broadcast so the PC can auto-connect
without the user typing an IP address.

Runs on a daemon thread, decoupled from any UI, mirroring StreamClient's shape.
"""

import socket
import threading

PORT = 5001
HELLO_MESSAGE = b"DROIDMIRROR_HELLO_V1"


class DiscoveryListener:
    def __init__(self, on_hello):
        """on_hello(ip: str) is called from the background thread whenever a
        phone announces itself."""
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
                if data == HELLO_MESSAGE:
                    self.on_hello(addr[0])
        finally:
            sock.close()
