import os
import sys

import pytest

from ulanzi_niri import ai_usage, host

if sys.platform == "darwin":
    # Unix socket paths are limited to 104 bytes; the default temp root uses half of that.
    os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", "/tmp")


@pytest.fixture(autouse=True)
def linux_host(monkeypatch):
    monkeypatch.setattr(host, "is_macos", lambda: False)


@pytest.fixture
def macos_host(linux_host, monkeypatch):
    monkeypatch.setattr(host, "is_macos", lambda: True)


@pytest.fixture(autouse=True)
def cli_calls(monkeypatch):
    """Keep tests away from the real agent CLIs; map argv prefixes to stdout to fake one."""
    outputs: dict[tuple[str, ...], str] = {}

    def run(argv, _timeout):
        for prefix, output in outputs.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return output
        raise RuntimeError(f"{argv[0]} token not found")

    monkeypatch.setattr(ai_usage, "_run_cli", run)
    return outputs
