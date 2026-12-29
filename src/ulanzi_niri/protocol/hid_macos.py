"""HID access on macOS, through hidapi's IOKit backend."""

from __future__ import annotations

import ctypes
import functools
from concurrent.futures import ThreadPoolExecutor
from typing import Any

# hidapi is not thread-safe, and its IOHIDManager is bound to the run loop of the
# thread that initialized it, so every enumerate/open goes through one thread.
_hid_thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hidapi")


@functools.cache
def _hid() -> Any:
    import hid

    # hidapi seizes devices by default, which would stop the AU05's native keys
    # from reaching macOS. hid_init() resets the flag, so it has to run first.
    lib = ctypes.CDLL(hid.__file__)
    lib.hid_init()
    lib.hid_darwin_set_open_exclusive(0)
    return hid


def shutdown() -> None:
    """Release hidapi on its own thread.

    Otherwise hidapi's atexit hook does it on the main thread, and IOKit aborts
    the process because the manager's run loop is gone.
    """
    if _hid.cache_info().currsize:
        _hid_thread.submit(lambda: ctypes.CDLL(_hid().__file__).hid_exit()).result()
        _hid.cache_clear()


class HidapiHandle:
    """Same read/write contract as HidrawHandle; I/O failures raise OSError."""

    def __init__(self, path: bytes) -> None:
        self._dev = _hid_thread.submit(self._open, path).result()

    @staticmethod
    def _open(path: bytes) -> Any:
        dev = _hid().device()
        try:
            dev.open_path(path)
        except OSError as exc:
            raise OSError(dev.error() or str(exc)) from exc
        return dev

    def set_nonblocking(self, on: bool) -> None:
        self._dev.set_nonblocking(on)

    def read(self, size: int) -> bytes:
        return bytes(self._dev.read(size))

    def write(self, data: bytes) -> int:
        # hidapi always consumes the first byte as the report ID; 0 = unnumbered.
        written = self._dev.write(b"\x00" + data)
        if written < 0:
            raise OSError(self._dev.error() or "HID write failed")
        return written - 1

    def close(self) -> None:
        self._dev.close()


def enumerate_interfaces(vid: int, pid: int) -> list[tuple[int, bytes]]:
    """Return unique ``(interface number, path)`` pairs for matching devices."""
    # hidapi lists an interface once per top-level usage, repeating its path.
    infos = _hid_thread.submit(lambda: _hid().enumerate(vid, pid)).result()
    return sorted({(info["interface_number"], info["path"]) for info in infos})
