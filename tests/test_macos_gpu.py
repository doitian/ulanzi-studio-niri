import sys

import pytest

from ulanzi_niri import macos_gpu, stats


@pytest.fixture
def readings(macos_host, monkeypatch):
    """Feed one list of per-GPU utilizations to each read."""
    values: list[list[int]] = []
    monkeypatch.setattr(macos_gpu, "_utilizations", lambda: iter(values.pop(0)))
    monkeypatch.setattr(stats, "_macos_gpu", macos_gpu.UtilizationReader())
    return values


def test_reports_the_busiest_gpu(readings):
    readings.append([12, 37])
    assert stats.gpu_percent() == 37


def test_no_reporting_gpu_reads_zero(readings):
    readings.append([])
    assert stats.gpu_percent() == 0


def test_only_a_repeated_zero_is_shown(readings):
    readings.extend([[12], [0], [9], [0], [0]])
    assert [stats.gpu_percent() for _ in range(5)] == [12, 12, 9, 9, 0]


def test_driver_failure_reads_zero(macos_host, monkeypatch):
    def fail():
        raise OSError("IOServiceGetMatchingServices failed: 1")

    monkeypatch.setattr(macos_gpu, "_utilizations", fail)
    assert stats.gpu_percent() == 0


@pytest.mark.skipif(sys.platform != "darwin", reason="reads the macOS I/O registry")
def test_real_registry_is_readable():
    assert all(0 <= value <= 100 for value in macos_gpu._utilizations())
