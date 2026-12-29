"""Memory usage as Activity Monitor reports it: app, wired, and compressed memory.

psutil's macOS percentage counts anonymous inactive pages as available and leaves
out the compressor, so it reads much lower.
"""

from __future__ import annotations

import ctypes
import functools

_HOST_VM_INFO64 = 4


class VMStatistics64(ctypes.Structure):
    """``struct vm_statistics64`` from <mach/vm_statistics.h>."""

    _fields_ = [
        *((name, ctypes.c_uint32) for name in ("free", "active", "inactive", "wired")),
        *(
            (name, ctypes.c_uint64)
            for name in (
                "zero_filled",
                "reactivations",
                "pageins",
                "pageouts",
                "faults",
                "cow_faults",
                "lookups",
                "hits",
                "purges",
            )
        ),
        *((name, ctypes.c_uint32) for name in ("purgeable", "speculative")),
        *(
            (name, ctypes.c_uint64)
            for name in ("decompressions", "compressions", "swapins", "swapouts")
        ),
        *((name, ctypes.c_uint32) for name in ("compressor", "throttled", "external", "internal")),
        ("uncompressed_in_compressor", ctypes.c_uint64),
    ]


@functools.cache
def _host() -> tuple[ctypes.CDLL, int, int]:
    """Return libSystem, the host port, and the page size; each port lookup adds a reference."""
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.mach_host_self.restype = ctypes.c_uint32
    lib.host_statistics64.argtypes = [
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    page_size = ctypes.c_size_t.in_dll(lib, "vm_kernel_page_size").value
    return lib, lib.mach_host_self(), page_size


def used_bytes() -> int:
    lib, port, page_size = _host()
    stats = VMStatistics64()
    count = ctypes.c_uint32(ctypes.sizeof(stats) // ctypes.sizeof(ctypes.c_uint32))
    result = lib.host_statistics64(port, _HOST_VM_INFO64, ctypes.byref(stats), ctypes.byref(count))
    if result != 0:
        raise OSError(f"host_statistics64 failed: {result}")
    app = stats.internal - stats.purgeable
    return (app + stats.wired + stats.compressor) * page_size
