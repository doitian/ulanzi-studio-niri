import subprocess

import pytest

from ulanzi_niri import app_icons


@pytest.fixture
def apps(tmp_path, monkeypatch):
    root = tmp_path / "Applications"
    (root / "Claude.app").mkdir(parents=True)
    monkeypatch.setattr(app_icons, "_app_roots", lambda: (root,))
    return root


def test_find_app(apps):
    claude = apps / "Claude.app"
    assert app_icons.find_app("Claude.app") == claude
    assert app_icons.find_app("claude-desktop") == claude
    assert app_icons.find_app(str(claude)) == claude
    assert app_icons.find_app("Claude") is None
    assert app_icons.find_app("chatgpt") is None


def test_icon_is_extracted_once(apps, tmp_path, monkeypatch):
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        (tmp_path / argv[-1]).write_bytes(b"png")

    monkeypatch.setattr(subprocess, "run", run)
    first = app_icons.app_icon("Claude.app", tmp_path)
    assert first is not None and first.read_bytes() == b"png"
    assert app_icons.app_icon("Claude.app", tmp_path) == first
    assert len(calls) == 1


def test_sf_symbol(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **_kwargs: calls.append(argv))
    icon = app_icons.app_icon("sf:doc.on.doc", tmp_path)
    assert calls[0][-3:] == ["symbol", "doc.on.doc", str(icon)]


def test_failed_extraction_returns_none(apps, tmp_path, monkeypatch):
    def run(argv, **_kwargs):
        raise subprocess.CalledProcessError(1, argv, stderr="boom")

    monkeypatch.setattr(subprocess, "run", run)
    assert app_icons.app_icon("Claude.app", tmp_path) is None
