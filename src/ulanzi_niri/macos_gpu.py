"""GPU load from Apple's private IOReport library, which needs no privileges.

The public ``Device Utilization %`` in the I/O registry covers the time since any
process last read it, so it reads 0 while another monitor is running. IOReport
counters only ever grow, which makes them safe to share.
"""

from __future__ import annotations

import ctypes

_UTF8 = 0x08000100
_IDLE_STATES = {"OFF", "IDLE", "DOWN"}


class UtilizationReader:
    """Percent of time the GPU was powered up since the previous call."""

    def __init__(self) -> None:
        self._subscription: int | None = None
        self._channels = ctypes.c_void_p()
        self._previous: tuple[int, int] | None = None

    def percent(self) -> int:
        """Return 0..100; the first call has nothing to compare with and returns 0."""
        if self._subscription is None:
            self._subscribe()
        current = self._residency()
        previous, self._previous = self._previous, current
        if previous is None or current[1] <= previous[1]:
            return 0
        share = (current[0] - previous[0]) / (current[1] - previous[1])
        return max(0, min(100, round(100 * share)))

    def _subscribe(self) -> None:
        ref = ctypes.c_void_p
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cf.CFStringCreateWithCString.argtypes = [ref, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ref
        cf.CFStringGetCString.argtypes = [ref, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFDictionaryGetValue.argtypes = [ref, ref]
        cf.CFDictionaryGetValue.restype = ref
        cf.CFArrayGetCount.argtypes = [ref]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetValueAtIndex.argtypes = [ref, ctypes.c_long]
        cf.CFArrayGetValueAtIndex.restype = ref
        cf.CFRelease.argtypes = [ref]

        report = ctypes.CDLL("/usr/lib/libIOReport.dylib")
        report.IOReportCopyChannelsInGroup.argtypes = [ref, ref] + [ctypes.c_uint64] * 3
        report.IOReportCopyChannelsInGroup.restype = ref
        report.IOReportCreateSubscription.argtypes = [
            ref,
            ref,
            ctypes.POINTER(ref),
            ctypes.c_uint64,
            ref,
        ]
        report.IOReportCreateSubscription.restype = ref
        report.IOReportCreateSamples.argtypes = [ref, ref, ref]
        report.IOReportCreateSamples.restype = ref
        report.IOReportStateGetCount.argtypes = [ref]
        report.IOReportStateGetCount.restype = ctypes.c_int
        report.IOReportStateGetNameForIndex.argtypes = [ref, ctypes.c_int]
        report.IOReportStateGetNameForIndex.restype = ref
        report.IOReportStateGetResidency.argtypes = [ref, ctypes.c_int]
        report.IOReportStateGetResidency.restype = ctypes.c_int64

        def string(value: bytes) -> int:
            return cf.CFStringCreateWithCString(None, value, _UTF8)

        self._cf, self._report = cf, report
        self._channels_key = string(b"IOReportChannels")
        group, subgroup = string(b"GPU Stats"), string(b"GPU Performance States")
        wanted = report.IOReportCopyChannelsInGroup(group, subgroup, 0, 0, 0)
        cf.CFRelease(group)
        cf.CFRelease(subgroup)
        if not wanted:
            raise OSError("this Mac reports no GPU performance states")
        self._subscription = report.IOReportCreateSubscription(
            None, wanted, ctypes.byref(self._channels), 0, None
        )
        cf.CFRelease(wanted)
        if not self._subscription:
            raise OSError("IOReportCreateSubscription failed")

    def _residency(self) -> tuple[int, int]:
        """Return cumulative (active, total) time over all GPU performance states."""
        cf, report = self._cf, self._report
        sample = report.IOReportCreateSamples(self._subscription, self._channels, None)
        if not sample:
            raise OSError("IOReportCreateSamples failed")
        active = total = 0
        try:
            channels = cf.CFDictionaryGetValue(sample, self._channels_key)
            for index in range(cf.CFArrayGetCount(channels) if channels else 0):
                channel = cf.CFArrayGetValueAtIndex(channels, index)
                for state in range(report.IOReportStateGetCount(channel)):
                    time = report.IOReportStateGetResidency(channel, state)
                    total += time
                    if self._state_name(channel, state) not in _IDLE_STATES:
                        active += time
        finally:
            cf.CFRelease(sample)
        return active, total

    def _state_name(self, channel: int, state: int) -> str:
        buffer = ctypes.create_string_buffer(64)
        name = self._report.IOReportStateGetNameForIndex(channel, state)
        if name:
            self._cf.CFStringGetCString(name, buffer, len(buffer), _UTF8)
        return buffer.value.decode()
