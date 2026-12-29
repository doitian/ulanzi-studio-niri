import pytest

from ulanzi_niri import macos_gpu, stats


@pytest.fixture
def residency(macos_host, monkeypatch):
    """Feed cumulative (active, total) times to each read."""
    values: list[tuple[int, int]] = []
    reader = macos_gpu.UtilizationReader()
    monkeypatch.setattr(reader, "_subscribe", lambda: None)
    monkeypatch.setattr(reader, "_residency", lambda: values.pop(0))
    monkeypatch.setattr(stats, "_macos_gpu", reader)
    return values


def test_reports_active_share_between_reads(residency):
    residency.extend([(100, 1000), (110, 1100), (185, 1200), (185, 1300)])
    assert [stats.gpu_percent() for _ in range(4)] == [0, 10, 75, 0]


def test_unchanged_counters_read_zero(residency):
    residency.extend([(100, 1000), (100, 1000)])
    assert [stats.gpu_percent() for _ in range(2)] == [0, 0]


def test_unavailable_counters_read_zero(macos_host, monkeypatch):
    reader = macos_gpu.UtilizationReader()

    def fail():
        raise OSError("this Mac reports no GPU performance states")

    monkeypatch.setattr(reader, "_subscribe", fail)
    monkeypatch.setattr(stats, "_macos_gpu", reader)
    assert stats.gpu_percent() == 0
