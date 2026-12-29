import os
import plistlib
from importlib import resources
from unittest.mock import Mock

import pytest

from ulanzi_niri import actions, cli, setup
from ulanzi_niri.actions import hammerspoon
from ulanzi_niri.config import (
    Config,
    KeysAction,
    MediaAction,
    UnsupportedConfigError,
    control_socket_path,
    load_config,
    split_combo,
)
from ulanzi_niri.protocol import hid_macos, manager
from ulanzi_niri.protocol import ulanzi_au05 as au05


def _config(tmp_path, action):
    path = tmp_path / "config.toml"
    path.write_text(f'[[page]]\nname = "p"\n[[page.button]]\npos = 3\non_press = {action}\n')
    return path


@pytest.mark.parametrize(
    ("action", "message"),
    [
        ('{ type = "niri", action = "focus-column-left" }', "requires the niri compositor"),
        ('{ type = "exec", cmd = "niri msg action quit" }', "requires the niri compositor"),
        ('{ type = "exec", cmd = ["/usr/bin/niri", "msg"] }', "requires the niri compositor"),
        ('{ type = "keys", keys = "x", backend = "wtype" }', "Linux-only"),
        ('{ type = "media", cmd = "stop" }', "use 'play-pause'"),
        ('{ type = "media", cmd = "next", player = "mpv" }', "Linux-only"),
    ],
)
def test_unsupported_action_is_rejected(macos_host, tmp_path, action, message):
    with pytest.raises(UnsupportedConfigError, match=message) as exc:
        load_config(_config(tmp_path, action))
    assert "page 'p' button 3 on_press" in str(exc.value)


def test_every_niri_binding_is_listed(macos_host, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(resources.files("ulanzi_niri.data").joinpath("config.toml").read_text())
    with pytest.raises(UnsupportedConfigError) as exc:
        load_config(path)
    assert str(exc.value).count("requires the niri compositor") == 6


def test_run_reports_unsupported_config(macos_host, tmp_path, capsys):
    path = _config(tmp_path, '{ type = "niri", action = "quit" }')
    assert cli.main(["run", "--config", str(path)]) == 1
    assert "error: config uses features not supported on macOS" in capsys.readouterr().err


def test_linux_accepts_niri_and_rejects_combo(tmp_path):
    load_config(_config(tmp_path, '{ type = "niri", action = "quit" }'))
    with pytest.raises(UnsupportedConfigError, match="requires macOS"):
        load_config(_config(tmp_path, '{ type = "keys", combo = "cmd+c" }'))


@pytest.mark.parametrize(
    ("combo", "expected"),
    [
        ("cmd+shift+4", (["cmd", "shift"], "4")),
        ("Escape", ([], "escape")),
        ("ctrl+pad+", (["ctrl"], "pad+")),
    ],
)
def test_split_combo(combo, expected):
    assert split_combo(combo) == expected


@pytest.mark.parametrize("fields", [{}, {"keys": "a", "combo": "b"}, {"combo": "super+a"}, {"combo": "cmd+"}])
def test_invalid_keys_action(fields):
    with pytest.raises(ValueError):
        KeysAction(type="keys", **fields)


def test_lua_text_cannot_escape_its_string():
    script = hammerspoon.type_text('") os.exit() --\n')
    assert script == (
        'hs.eventtap.keyStrokes("\\034\\041\\032\\111\\115\\046\\101\\120\\105\\116'
        '\\040\\041\\032\\045\\045\\010")'
    )


@pytest.fixture
def run_argv(macos_host, monkeypatch):
    calls: list[list[str]] = []

    async def run(argv, **_kwargs):
        calls.append(argv)
        return 0

    monkeypatch.setattr(actions, "_run_argv", run)
    monkeypatch.setattr(hammerspoon, "find_cli", lambda: "/bin/hs")
    return calls


async def test_keys_go_through_hammerspoon(run_argv):
    await actions._do_keys(KeysAction(type="keys", combo="cmd+c"))
    assert run_argv[0][:4] == ["/bin/hs", "-a", "-q", "-c"]
    assert "hs.eventtap.keyStroke(" in run_argv[0][4]


async def test_media(run_argv):
    await actions._do_media(MediaAction(type="media", cmd="vol-down", step=2))
    await actions._do_media(MediaAction(type="media", cmd="next"))
    assert "setOutputVolume" in run_argv[0][4] and "(-2)" in run_argv[0][4]
    assert 'newSystemKeyEvent("NEXT", true)' in run_argv[1][4]


@pytest.mark.parametrize("cmd", ["vol-up", "mute"])
async def test_volume_falls_back_to_osascript(macos_host, monkeypatch, cmd):
    calls = []

    async def run(argv, **_kwargs):
        calls.append(argv[0])
        return 1

    monkeypatch.setattr(actions, "_run_argv", run)
    monkeypatch.setattr(hammerspoon, "find_cli", lambda: "/bin/hs")
    await actions._do_media(MediaAction(type="media", cmd=cmd))
    monkeypatch.setattr(hammerspoon, "find_cli", lambda: None)
    await actions._do_media(MediaAction(type="media", cmd=cmd))
    assert calls == ["/bin/hs", "osascript", "osascript"]


def test_control_socket_without_xdg_runtime_dir(macos_host, monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(os, "confstr", lambda _name: "/var/folders/x/T/")
    assert str(control_socket_path()) == "/var/folders/x/T/ulanzi-niri.sock"


@pytest.fixture
def fake_hid(macos_host, monkeypatch):
    fake = Mock()
    fake.device.side_effect = lambda: Mock(write=Mock(return_value=1025), read=Mock(return_value=[]))
    monkeypatch.setattr(hid_macos, "_hid", lambda: fake)
    monkeypatch.setattr(hid_macos, "shutdown", Mock())
    return fake


def test_open_device_uses_interface_zero(fake_hid):
    fake_hid.enumerate.return_value = [
        {"interface_number": 1, "path": b"DevSrvsID:1"},
        {"interface_number": 0, "path": b"DevSrvsID:2"},
    ]
    device = manager.open_device()
    assert device is not None
    device._hid._dev.open_path.assert_called_once_with(b"DevSrvsID:2")
    assert device._hid.write(b"\x7c" * 1024) == 1024
    device._hid._dev.write.assert_called_once_with(b"\x00" + b"\x7c" * 1024)
    device._hid._dev.write.return_value = -1
    device._hid._dev.error.return_value = "gone"
    with pytest.raises(OSError, match="gone"):
        device._hid.write(b"x")


def test_au05_needs_both_interfaces(fake_hid):
    interfaces = [{"interface_number": 2, "path": b"a"}, {"interface_number": 2, "path": b"a"}]
    fake_hid.enumerate.return_value = interfaces
    assert au05.open_au05() is None
    interfaces.append({"interface_number": 3, "path": b"b"})
    device = au05.open_au05()
    assert device is not None and len(device._handles) == 2


def test_au05_permission_denied_closes_and_explains(fake_hid, caplog):
    fake_hid.enumerate.return_value = [
        {"interface_number": 2, "path": b"a"}, {"interface_number": 3, "path": b"b"},
    ]
    opened = Mock()
    denied = Mock(open_path=Mock(side_effect=OSError("open failed")))
    denied.error.return_value = "not permitted"
    fake_hid.device.side_effect = [opened, denied]
    assert au05.open_au05() is None
    opened.close.assert_called_once()
    assert "Input Monitoring" in caplog.text


@pytest.fixture
def launchd(macos_host, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", "/opt/homebrew/bin:/usr/bin")
    monkeypatch.setattr(setup.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(setup.time, "sleep", Mock())
    launchctl = Mock(return_value=True)
    monkeypatch.setattr(setup, "_launchctl", launchctl)
    return tmp_path, launchctl


def test_setup_installs_launch_agent(launchd):
    root, launchctl = launchd
    launchctl.side_effect = [True, True, False, True]  # bootstrap succeeds on the retry
    assert cli.main(["setup"]) == 0
    assert isinstance(load_config(root / "config/ulanzi-niri/config.toml"), Config)
    plist = plistlib.loads(
        (root / f"Library/LaunchAgents/{setup.LAUNCHD_LABEL}.plist").read_bytes()
    )
    assert plist["ProgramArguments"][1:4] == ["-m", "ulanzi_niri", "run"]
    assert plist["EnvironmentVariables"]["PATH"] == "/opt/homebrew/bin:/usr/bin"
    verbs = [call.args[0] for call in launchctl.call_args_list]
    assert verbs == ["enable", "bootout", "bootstrap", "bootstrap"]


def test_setup_no_start_leaves_service_disabled(launchd):
    _, launchctl = launchd
    launchctl.side_effect = [False, True]
    assert cli.main(["setup", "--no-start"]) == 0
    assert [call.args[0] for call in launchctl.call_args_list] == ["print", "disable"]


def test_admin_setup_is_a_no_op(launchd, capsys):
    assert cli.main(["admin-setup"]) == 0
    assert cli.main(["install-udev"]) == 0
    assert "sudo" not in capsys.readouterr().out
