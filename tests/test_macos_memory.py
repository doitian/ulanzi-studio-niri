import sys
from types import SimpleNamespace

import pytest

from ulanzi_niri import macos_memory, stats


@pytest.fixture(autouse=True)
def psutil_memory(monkeypatch):
    memory = SimpleNamespace(total=1000, percent=49.4)
    monkeypatch.setattr(stats.psutil, "virtual_memory", lambda: memory)


def test_linux_uses_psutil(monkeypatch):
    monkeypatch.setattr(macos_memory, "used_bytes", lambda: 665)
    assert stats.memory_percent() == 49


def test_macos_uses_activity_monitor_formula(macos_host, monkeypatch):
    monkeypatch.setattr(macos_memory, "used_bytes", lambda: 664)
    assert stats.memory_percent() == 66


def test_macos_falls_back_to_psutil(macos_host, monkeypatch):
    def fail():
        raise OSError("host_statistics64 failed: 4")

    monkeypatch.setattr(macos_memory, "used_bytes", fail)
    assert stats.memory_percent() == 49


@pytest.mark.skipif(sys.platform != "darwin", reason="reads the macOS kernel counters")
def test_used_bytes_reads_kernel_counters():
    assert macos_memory.used_bytes() > 100 * 1024 * 1024
