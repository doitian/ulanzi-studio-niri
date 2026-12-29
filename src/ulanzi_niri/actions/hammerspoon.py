"""Simulate input on macOS by running Lua in Hammerspoon through its ``hs`` CLI."""

from __future__ import annotations

import shutil
from pathlib import Path

_BUNDLED_CLI = Path("/Applications/Hammerspoon.app/Contents/Frameworks/hs/hs")

MEDIA_KEYS = {"play-pause": "PLAY", "next": "NEXT", "prev": "PREVIOUS"}


def find_cli() -> str | None:
    found = shutil.which("hs")
    if found is None and _BUNDLED_CLI.is_file():
        return str(_BUNDLED_CLI)
    return found


def argv(cli: str, script: str) -> list[str]:
    # -a: fail instead of prompting when Hammerspoon is not running.
    return [cli, "-a", "-q", "-c", script]


def _lua_string(value: str) -> str:
    return '"' + "".join(f"\\{byte:03d}" for byte in value.encode()) + '"'


def type_text(text: str) -> str:
    return f"hs.eventtap.keyStrokes({_lua_string(text)})"


def press_combo(modifiers: list[str], key: str) -> str:
    mods = ",".join(_lua_string(modifier) for modifier in modifiers)
    name = _lua_string(key)
    return (
        f'assert(hs.keycodes.map[{name}], "unknown key: " .. {name}) '
        f"hs.eventtap.keyStroke({{{mods}}}, {name}, 10000)"
    )


def press_media_key(cmd: str) -> str:
    event = f'hs.eventtap.event.newSystemKeyEvent("{MEDIA_KEYS[cmd]}", %s):post()'
    return f"{event % 'true'} {event % 'false'}"
