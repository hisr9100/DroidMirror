"""One receiver per Windows session.

A second launch (e.g. from the Start menu while the first sits in the tray
after login autostart) would also answer the phone's discovery broadcast and
race the first one for the single connection the phone accepts. Instead it
asks the running receiver to show its window, and exits.

Uses a named mutex as the lock and a named event as the "show yourself"
signal: no ports, so nothing else on the machine can collide with it.
"""

import ctypes
import sys
import threading

MUTEX_NAME = "Local\\DroidMirror.Receiver"
SHOW_EVENT_NAME = "Local\\DroidMirror.ShowWindow"

_ERROR_ALREADY_EXISTS = 183
_EVENT_MODIFY_STATE = 0x0002
_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0
_ASFW_ANY = -1


def _kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    vp, b, u, w = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32, ctypes.c_wchar_p
    k32.CreateMutexW.restype = vp
    k32.CreateMutexW.argtypes = [vp, b, w]
    k32.CreateEventW.restype = vp
    k32.CreateEventW.argtypes = [vp, b, b, w]
    k32.OpenEventW.restype = vp
    k32.OpenEventW.argtypes = [u, b, w]
    k32.SetEvent.restype = b
    k32.SetEvent.argtypes = [vp]
    k32.WaitForSingleObject.restype = u
    k32.WaitForSingleObject.argtypes = [vp, u]
    k32.CloseHandle.restype = b
    k32.CloseHandle.argtypes = [vp]
    return k32


class Instance:
    """Held by the running receiver for its whole lifetime (keeps the mutex)."""

    def __init__(self, k32=None, mutex=None, event=None):
        self._k32 = k32
        self._mutex = mutex
        self._event = event

    def watch(self, on_show) -> None:
        """Call on_show() (from a background thread) whenever another launch
        asks this receiver to show its window."""
        if self._event is None:
            return

        def run():
            while True:
                if self._k32.WaitForSingleObject(self._event, 1000) == _WAIT_OBJECT_0:
                    try:
                        on_show()
                    except Exception:
                        # e.g. Tk not in its main loop yet / any more: drop
                        # this request, keep listening (daemon thread dies
                        # with the process).
                        pass

        threading.Thread(target=run, daemon=True, name="DroidMirror-ShowRequests").start()


def claim(mutex_name: str | None = None, event_name: str | None = None) -> Instance | None:
    """Become the receiver for this session, or return None if one is
    already running."""
    if sys.platform != "win32":
        return Instance()
    mutex_name = mutex_name or MUTEX_NAME
    event_name = event_name or SHOW_EVENT_NAME
    k32 = _kernel32()
    ctypes.set_last_error(0)
    mutex = k32.CreateMutexW(None, False, mutex_name)
    if not mutex:
        return Instance()  # cannot tell; better to run than to refuse
    if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
        k32.CloseHandle(mutex)
        return None
    # Auto-reset: one wake-up per request.
    event = k32.CreateEventW(None, False, False, event_name)
    return Instance(k32, mutex, event or None)


def wait_for_process_exit(pid: int, timeout_s: float) -> bool:
    """Block until process pid has exited (True) or timeout_s passes (False).

    Used on restart: the new receiver must not try to claim() until the old
    one is gone, or it would see the old one's mutex and just exit."""
    if sys.platform != "win32":
        return False
    k32 = _kernel32()
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    handle = k32.OpenProcess(_SYNCHRONIZE, False, pid)
    if not handle:
        return True  # already gone (or never existed)
    try:
        return k32.WaitForSingleObject(handle, int(timeout_s * 1000)) == _WAIT_OBJECT_0
    finally:
        k32.CloseHandle(handle)


def request_show(event_name: str | None = None) -> bool:
    """Ask the running receiver to bring its window up."""
    if sys.platform != "win32":
        return False
    event_name = event_name or SHOW_EVENT_NAME
    # This process was just launched by the user, so it may hand its right to
    # take the foreground over to the receiver that will show its window.
    try:
        ctypes.WinDLL("user32").AllowSetForegroundWindow(_ASFW_ANY)
    except (OSError, AttributeError):
        pass
    k32 = _kernel32()
    event = k32.OpenEventW(_EVENT_MODIFY_STATE, False, event_name)
    if not event:
        return False
    try:
        return bool(k32.SetEvent(event))
    finally:
        k32.CloseHandle(event)
