"""GPU utilization from the ``PerformanceStatistics`` of macOS graphics drivers."""

from __future__ import annotations

import ctypes
import functools
from collections.abc import Iterator

_UTF8 = 0x08000100
_CF_NUMBER_SINT64 = 4


@functools.cache
def _frameworks() -> tuple[ctypes.CDLL, ctypes.CDLL]:
    iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    ref, port = ctypes.c_void_p, ctypes.c_uint32

    iokit.IOServiceMatching.argtypes = [ctypes.c_char_p]
    iokit.IOServiceMatching.restype = ref
    iokit.IOServiceGetMatchingServices.argtypes = [port, ref, ctypes.POINTER(port)]
    iokit.IOIteratorNext.argtypes = [port]
    iokit.IOIteratorNext.restype = port
    iokit.IOObjectRelease.argtypes = [port]
    iokit.IORegistryEntryCreateCFProperty.argtypes = [port, ref, ref, port]
    iokit.IORegistryEntryCreateCFProperty.restype = ref

    cf.CFStringCreateWithCString.argtypes = [ref, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFStringCreateWithCString.restype = ref
    cf.CFDictionaryGetValue.argtypes = [ref, ref]
    cf.CFDictionaryGetValue.restype = ref
    cf.CFNumberGetValue.argtypes = [ref, ctypes.c_long, ref]
    cf.CFNumberGetValue.restype = ctypes.c_bool
    cf.CFRelease.argtypes = [ref]
    return iokit, cf


@functools.cache
def _cf_string(value: str) -> int:
    _, cf = _frameworks()
    return cf.CFStringCreateWithCString(None, value.encode(), _UTF8)


def _utilizations() -> Iterator[int]:
    iokit, cf = _frameworks()
    services = ctypes.c_uint32()
    # The matching dictionary is consumed by this call.
    result = iokit.IOServiceGetMatchingServices(
        0, iokit.IOServiceMatching(b"IOAccelerator"), ctypes.byref(services)
    )
    if result != 0:
        raise OSError(f"IOServiceGetMatchingServices failed: {result}")
    try:
        while service := iokit.IOIteratorNext(services):
            statistics = iokit.IORegistryEntryCreateCFProperty(
                service, _cf_string("PerformanceStatistics"), None, 0
            )
            iokit.IOObjectRelease(service)
            if not statistics:
                continue
            try:
                number = cf.CFDictionaryGetValue(statistics, _cf_string("Device Utilization %"))
                value = ctypes.c_int64()
                if number and cf.CFNumberGetValue(number, _CF_NUMBER_SINT64, ctypes.byref(value)):
                    yield value.value
            finally:
                cf.CFRelease(statistics)
    finally:
        iokit.IOObjectRelease(services)


class UtilizationReader:
    """Read the busiest GPU's utilization (0..100), or 0 when none reports it.

    The driver measures since the last read by any process, so reading just after
    another monitor returns 0. A single zero therefore repeats the previous reading.
    """

    def __init__(self) -> None:
        self._previous = 0

    def percent(self) -> int:
        current = max(0, min(100, max(_utilizations(), default=0)))
        shown = current or self._previous
        self._previous = current
        return shown
