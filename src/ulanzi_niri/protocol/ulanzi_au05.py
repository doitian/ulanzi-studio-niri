"""Descriptor-based AU05 USB keepalive, without changing native input.

https://github.com/kubja/ulanzi-vibekey documents holding both HID interfaces
open to avoid the firmware's ~4-second idle reboot. No USB writes are needed.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from .. import host
from .hid_macos import HidapiHandle, enumerate_interfaces
from .manager import _enumerate_hidraw

log = logging.getLogger(__name__)

USB_VENDOR_ID = 0xFFF1
USB_PRODUCT_ID = 0x00DD
INPUT_INTERFACE = 2
VENDOR_INTERFACE = 3


class UlanziAU05Device:
    def __init__(self, input_fd: int, vendor_fd: int) -> None:
        self._fds = [input_fd, vendor_fd]

    def close(self) -> None:
        fds, self._fds = self._fds, []
        for fd in reversed(fds):
            try:
                os.close(fd)
            except OSError:
                pass

    async def keep_alive(self) -> None:
        while self._fds:
            for fd in self._fds:
                # Drain raw copies to detect unplugging; kernel input is unaffected.
                for _ in range(32):
                    try:
                        data = os.read(fd, 128)
                    except BlockingIOError:
                        break
                    if not data:
                        raise OSError("AU05 HID endpoint closed")
            await asyncio.sleep(0.1)


class MacAU05Device:
    def __init__(self, handles: list[HidapiHandle]) -> None:
        self._handles = handles

    def close(self) -> None:
        handles, self._handles = self._handles, []
        for handle in reversed(handles):
            handle.close()

    async def keep_alive(self) -> None:
        while self._handles:
            for handle in self._handles:
                for _ in range(32):
                    if not handle.read(128):
                        break
            await asyncio.sleep(0.1)


def _open_au05_macos() -> MacAU05Device | None:
    interfaces = [
        (number, path)
        for number, path in enumerate_interfaces(USB_VENDOR_ID, USB_PRODUCT_ID)
        if number in (INPUT_INTERFACE, VENDOR_INTERFACE)
    ]
    if {number for number, _ in interfaces} != {INPUT_INTERFACE, VENDOR_INTERFACE}:
        return None
    handles: list[HidapiHandle] = []
    try:
        for _, path in interfaces:
            handle = HidapiHandle(path)
            handles.append(handle)
            handle.set_nonblocking(True)
    except OSError as exc:
        log.warning(
            "cannot open AU05 (allow Input Monitoring for this program in "
            "System Settings > Privacy & Security): %s",
            exc,
        )
        MacAU05Device(handles).close()
        return None
    return MacAU05Device(handles)


def open_au05() -> UlanziAU05Device | MacAU05Device | None:
    """Open both interfaces of one AU05, never grabbing its input event devices."""
    if host.is_macos():
        return _open_au05_macos()
    devices: dict[Path, dict[int, Path]] = {}
    for info in _enumerate_hidraw(USB_VENDOR_ID, USB_PRODUCT_ID):
        hid = (info.sysfs / "device").resolve()
        devices.setdefault(hid.parent.parent, {})[info.interface_number] = info.dev_path
    for interfaces in devices.values():
        if INPUT_INTERFACE not in interfaces or VENDOR_INTERFACE not in interfaces:
            continue
        fds: list[int] = []
        try:
            for interface in (INPUT_INTERFACE, VENDOR_INTERFACE):
                fds.append(os.open(interfaces[interface], os.O_RDONLY | os.O_NONBLOCK))
            return UlanziAU05Device(fds[0], fds[1])
        except OSError as exc:
            log.warning("cannot open AU05 (check hidraw udev permissions): %s", exc)
            for fd in reversed(fds):
                os.close(fd)
    return None
