"""Smoke tests for icon resolution and render-cache keying."""

from __future__ import annotations

import os
import tomllib
from importlib import resources
from pathlib import Path
from unittest.mock import patch

import pytest

from ulanzi_niri.agent_status import _DEFAULT_ICONS
from ulanzi_niri.config import LabelConfig
from ulanzi_niri.icons import (
    RenderRequest,
    _homebrew_libraries,
    request_from_button,
    resolve_icon_path,
)


def _make_icon(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n")


@pytest.fixture
def isolated_icon_search(tmp_path: Path):
    """Confine resolve_icon_path to a fake set of roots, with cache cleared."""
    empty = tmp_path / "_empty"
    empty.mkdir()
    resolve_icon_path.cache_clear()
    with patch("ulanzi_niri.icons._user_icons_dir", return_value=empty):
        yield
    resolve_icon_path.cache_clear()


def test_resolve_bare_name_prefers_largest_size(tmp_path: Path, isolated_icon_search) -> None:
    root = tmp_path / "icons"
    _make_icon(root / "hicolor" / "16x16" / "apps" / "firefox.png")
    _make_icon(root / "hicolor" / "256x256" / "apps" / "firefox.png")
    _make_icon(root / "hicolor" / "48x48" / "apps" / "firefox.png")

    with patch("ulanzi_niri.icons._system_icon_roots", return_value=(root,)):
        hit = resolve_icon_path("firefox")
    assert hit is not None
    assert hit.parent.name == "apps"
    assert "256x256" in hit.parts


def test_resolve_filename_walks_recursively(tmp_path: Path, isolated_icon_search) -> None:
    root = tmp_path / "icons"
    _make_icon(root / "deep" / "nested" / "thing" / "logo.png")

    with patch("ulanzi_niri.icons._system_icon_roots", return_value=(root,)):
        hit = resolve_icon_path("logo.png")
    assert hit is not None
    assert hit.name == "logo.png"


def test_resolve_returns_none_when_missing(tmp_path: Path, isolated_icon_search) -> None:
    with patch("ulanzi_niri.icons._system_icon_roots", return_value=(tmp_path,)):
        assert resolve_icon_path("nope") is None


def test_resolve_finds_svg(tmp_path: Path, isolated_icon_search) -> None:
    root = tmp_path / "icons"
    _make_icon(root / "breeze" / "actions" / "16" / "arrow-left.svg")

    with patch("ulanzi_niri.icons._system_icon_roots", return_value=(root,)):
        hit = resolve_icon_path("arrow-left")
    assert hit is not None
    assert hit.suffix == ".svg"


def test_svg_outranks_raster_regardless_of_size(tmp_path: Path, isolated_icon_search) -> None:
    """SVGs scale arbitrarily so they should win even against large PNGs."""
    root = tmp_path / "icons"
    _make_icon(root / "hicolor" / "512x512" / "apps" / "thing.png")
    _make_icon(root / "breeze" / "actions" / "16" / "thing.svg")

    with patch("ulanzi_niri.icons._system_icon_roots", return_value=(root,)):
        hit = resolve_icon_path("thing")
    assert hit is not None
    assert hit.suffix == ".svg"


def test_render_request_key_changes_with_mtime() -> None:
    a = RenderRequest(label="x", icon="i", width=10, height=10, icon_path="/p", icon_mtime=1.0)
    b = RenderRequest(label="x", icon="i", width=10, height=10, icon_path="/p", icon_mtime=2.0)
    assert repr(a) != repr(b)


def test_request_from_button_resolves_and_stats(tmp_path: Path, isolated_icon_search) -> None:
    icon = tmp_path / "ok.png"
    _make_icon(icon)
    label_cfg = LabelConfig()

    with patch("ulanzi_niri.icons._system_icon_roots", return_value=(tmp_path,)):
        req = request_from_button("Ok", "ok.png", 196, 196, label_cfg)
    assert req.icon_path == str(icon)
    assert req.icon_mtime is not None and req.icon_mtime > 0


def test_request_from_button_missing_icon_is_none(tmp_path: Path, isolated_icon_search) -> None:
    label_cfg = LabelConfig()
    with patch("ulanzi_niri.icons._system_icon_roots", return_value=(tmp_path,)):
        req = request_from_button("Ok", "missing.png", 196, 196, label_cfg)
    assert req.icon_path is None
    assert req.icon_mtime is None


def test_macos_example_icons_are_bundled(tmp_path: Path, isolated_icon_search) -> None:
    config = tomllib.loads(
        (resources.files("ulanzi_niri.data") / "config.macos.toml").read_text(encoding="utf-8")
    )
    names = set(_DEFAULT_ICONS.values())
    names |= {widget["icon"] for page in config["page"] for widget in page.get("ai_usage", [])}
    with patch("ulanzi_niri.icons._system_icon_roots", return_value=(tmp_path,)):
        assert [name for name in sorted(names) if resolve_icon_path(name) is None] == []


def test_system_icon_wins_over_bundled(tmp_path: Path, isolated_icon_search) -> None:
    _make_icon(tmp_path / "claude-desktop.png")
    with patch("ulanzi_niri.icons._system_icon_roots", return_value=(tmp_path,)):
        assert resolve_icon_path("claude-desktop") == tmp_path / "claude-desktop.png"


def test_homebrew_library_path_is_temporary(macos_host, monkeypatch) -> None:
    monkeypatch.delenv("DYLD_FALLBACK_LIBRARY_PATH", raising=False)
    with _homebrew_libraries():
        assert "/opt/homebrew/lib" in os.environ["DYLD_FALLBACK_LIBRARY_PATH"]
    assert "DYLD_FALLBACK_LIBRARY_PATH" not in os.environ
