"""ulanzi-niri command-line interface."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import socket
import subprocess
import sys
import time
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

from . import host
from .config import (
    UnsupportedConfigError,
    control_socket_path,
    default_config_path,
    load_config,
)
from .log import configure as configure_logging
from .protocol import hid_macos
from .protocol.manager import find_device_path, open_device

if TYPE_CHECKING:
    from .ai_usage import UsageFetchResult

log = logging.getLogger(__name__)


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--config", "-c", type=Path, default=None, help="path to config.toml (defaults to XDG)"
    )
    p.add_argument("--log-level", default=None, help="DEBUG, INFO, WARNING, ERROR")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ulanzi-niri", description="Ulanzi D200X driver for niri")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="run the daemon (default for systemd unit)")
    _add_common(p_run)

    p_doctor = sub.add_parser("doctor", help="report environment + device status")
    _add_common(p_doctor)

    p_usage = sub.add_parser("ai-usage", help="show AI usage cached by the running daemon")
    p_usage.add_argument("--log-level", default=None, help="DEBUG, INFO, WARNING, ERROR")
    p_usage.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="daemon reply timeout in seconds (default: 2, or 30 with --refresh)",
    )
    p_usage.add_argument("--json", action="store_true", help="output usage data as JSON")
    p_usage.add_argument(
        "--refresh", action="store_true", help="wait for fresh usage from the daemon before printing"
    )

    p_agents = sub.add_parser(
        "agent-status", help="show agent session counts cached by the running daemon"
    )
    p_agents.add_argument("--log-level", default=None, help="DEBUG, INFO, WARNING, ERROR")
    p_agents.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="daemon reply timeout in seconds (default: 2, or 15 with --refresh)",
    )
    p_agents.add_argument("--json", action="store_true", help="output session counts as JSON")
    p_agents.add_argument(
        "--refresh",
        action="store_true",
        help="wait for a fresh agent-berth reading from the daemon before printing",
    )

    p_render = sub.add_parser("render", help="render the current page to PNG files (no device)")
    _add_common(p_render)
    p_render.add_argument("--out", type=Path, default=Path("/tmp/ulanzi-render"))
    p_render.add_argument("--page", default=None, help="page name (default: default page)")

    p_push = sub.add_parser("push", help="render a page and push it to the device once")
    _add_common(p_push)
    p_push.add_argument("--page", default=None)

    p_brightness = sub.add_parser("brightness", help="set device brightness (0..100)")
    _add_common(p_brightness)
    p_brightness.add_argument("value", type=int)

    p_sniff = sub.add_parser("sniff", help="dump raw input events from the device")
    _add_common(p_sniff)
    p_sniff.add_argument("--seconds", type=float, default=0.0, help="0 = run forever")

    p_control = sub.add_parser("control", help="send a command to the running daemon")
    p_control.add_argument("--log-level", default=None, help="DEBUG, INFO, WARNING, ERROR")
    ctrl = p_control.add_subparsers(dest="control_cmd", required=True)
    ctrl.add_parser("next-page", help="cycle to the next page in the current layer")
    ctrl.add_parser("prev-page", help="cycle to the previous page in the current layer")
    p_goto = ctrl.add_parser("goto", help="jump to a named page")
    p_goto.add_argument("page")
    ctrl.add_parser("back", help="return to the previous page in history")
    ctrl.add_parser("refresh-ai-usage", help="request a background refresh of all AI usage")
    ctrl.add_parser("refresh-agent-status", help="request a background agent status refresh")

    sub.add_parser("install-udev", help="print the sudo commands to install the udev rule")

    sub.add_parser("admin-setup", help="install and reload the udev rule (requires root)")

    p_setup = sub.add_parser("setup", help="install user config and service; check udev setup")
    for component in ("config", "service"):
        p_setup.add_argument(
            f"--no-{component}", action="store_true", help=f"skip {component} installation"
        )
    p_setup.add_argument(
        "--no-start", action="store_true", help="install service without enabling or starting it"
    )

    sub.add_parser("version", help="print the package version")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging(getattr(args, "log_level", None))
    try:
        return _run_command(args)
    except UnsupportedConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if host.is_macos():
            hid_macos.shutdown()


def _run_command(args: argparse.Namespace) -> int:
    cmd = args.cmd
    if cmd == "run":
        return _cmd_run(args)
    if cmd == "doctor":
        return _cmd_doctor(args)
    if cmd == "ai-usage":
        return _cmd_usage(args)
    if cmd == "agent-status":
        return _cmd_agent_status(args)
    if cmd == "render":
        return _cmd_render(args)
    if cmd == "push":
        return _cmd_push(args)
    if cmd == "brightness":
        return _cmd_brightness(args)
    if cmd == "sniff":
        return _cmd_sniff(args)
    if cmd == "control":
        return _cmd_control(args)
    if cmd == "install-udev":
        return _cmd_install_udev()
    if cmd == "admin-setup":
        from .setup import admin_setup

        return admin_setup()
    if cmd == "setup":
        from .setup import setup

        return setup(args)
    if cmd == "version":
        return _cmd_version()
    return 2


CONTROL_CONNECT_TIMEOUT = 2.0
CONTROL_REPLY_TIMEOUT = 2.0


def _cmd_control(args: argparse.Namespace) -> int:
    cmd = args.control_cmd
    if cmd == "next-page":
        return _send_control("next")
    if cmd == "prev-page":
        return _send_control("prev")
    if cmd == "goto":
        return _send_control(f"goto {args.page}")
    if cmd == "back":
        return _send_control("back")
    if cmd == "refresh-ai-usage":
        return _send_control("refresh-ai-usage")
    if cmd == "refresh-agent-status":
        return _send_control("refresh-agent-status")
    return 2


def _send_control(request: str) -> int:
    path = control_socket_path()
    if path is None:
        print("driver not running", file=sys.stderr)
        return 1
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(CONTROL_CONNECT_TIMEOUT)
    try:
        sock.connect(str(path))
    except OSError:
        print("driver not running", file=sys.stderr)
        return 1
    sock.settimeout(CONTROL_REPLY_TIMEOUT)
    try:
        sock.sendall((request + "\n").encode())
        raw = sock.makefile().readline()
    except TimeoutError:
        print("driver busy", file=sys.stderr)
        return 1
    except OSError:
        print("driver not running", file=sys.stderr)
        return 1
    finally:
        sock.close()
    reply = raw.strip()
    if reply.startswith("OK "):
        print(reply[3:])
        return 0
    if reply == "ERR no-such-page":
        name = request.removeprefix("goto ").strip()
        print(f"no such page: {name}", file=sys.stderr)
        return 1
    if reply == "ERR no-device":
        print("device not connected", file=sys.stderr)
        return 1
    if reply == "ERR unknown":
        print("command not supported; restart the daemon after upgrading", file=sys.stderr)
        return 1
    print("driver busy", file=sys.stderr)
    return 1


# ---------------------------------------------------------------------------- handlers
def _cmd_run(args: argparse.Namespace) -> int:
    from .service import run_service

    cfg_path = args.config or default_config_path()
    if not cfg_path.exists():
        print(f"error: config not found at {cfg_path}", file=sys.stderr)
        print("hint: run ulanzi-niri setup --no-service", file=sys.stderr)
        return 1
    asyncio.run(run_service(cfg_path))
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    print(f"python:        {sys.executable}")
    print(f"version:       {sys.version.split()[0]}")
    cfg_path = args.config or default_config_path()
    print(f"config path:   {cfg_path} ({'present' if cfg_path.exists() else 'MISSING'})")
    if cfg_path.exists():
        try:
            cfg = load_config(cfg_path)
            print(f"config:        ok ({len(cfg.page)} page(s))")
            print(f"default page:  {cfg.default_page().name}")
        except Exception as exc:  # noqa: BLE001
            print(f"config:        ERROR {exc}")
    path = find_device_path()
    if path is None:
        print("device:        not detected (vid:pid 2207:0019 not enumerated)")
    else:
        print(f"device path:   {path!r}")
        dev = open_device()
        if dev is None:
            hint = (
                "another app may hold it; quit Ulanzi Studio and retry"
                if host.is_macos()
                else "likely missing udev rule; run sudo ulanzi-niri admin-setup"
            )
            print(f"device open:   FAILED ({hint})")
        else:
            print("device open:   ok")
            dev.close()
    from shutil import which

    if host.is_macos():
        print(f"hammerspoon:   {_hammerspoon_status()}")
        tools: tuple[str, ...] = ("osascript", "agent-berth", "claude", "codex", "pi", "omp", "agy")
    else:
        tools = ("niri", "playerctl", "wpctl", "wtype", "ydotool")
    for tool in tools:
        present = which(tool)
        print(f"  {tool:10}{'present at ' + present if present else 'not found'}")
    return 0


def _hammerspoon_status() -> str:
    from .actions import hammerspoon

    cli = hammerspoon.find_cli()
    if cli is None:
        return "not found (needed for keys and media track actions)"
    try:
        result = subprocess.run(
            hammerspoon.argv(cli, "return hs.accessibilityState()"),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"ERROR {exc}"
    if result.returncode != 0:
        return 'not reachable (start it and add require("hs.ipc") to ~/.hammerspoon/init.lua)'
    if result.stdout.strip() != "true":
        return "MISSING Accessibility permission (System Settings > Privacy & Security)"
    return "ok"


def _cmd_version() -> int:
    from importlib.metadata import PackageNotFoundError, version

    try:
        print(f"ulanzi-niri {version('ulanzi-studio-niri')}")
    except PackageNotFoundError:
        print("ulanzi-niri (not installed as a package)")
    return 0


def _human_limit_name(name: str) -> str:
    return {
        "five_hour": "5-hour",
        "seven_day": "7-day",
        "seven_day_fable": "7-day Fable",
        "seven_day_sonnet": "7-day Sonnet",
        "thirty_day": "30-day",
        "rolling": "5-hour rolling",
        "weekly": "Weekly",
        "monthly": "Monthly",
        "balance": "Balance",
    }.get(name, name.replace("_", " "))


def _human_percent(value: object) -> str:
    try:
        return f"{float(str(value)):.2f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return "?"


def _format_usage_report(data: dict | None) -> tuple[str, bool]:
    """Return display text and whether at least one provider succeeded."""
    from .ai_usage import format_balance, format_reset

    providers = data.get("providers") if isinstance(data, dict) else None
    if not isinstance(providers, dict):
        return "No usage data available.", False

    provider_names = [
        name
        for name in ("claude", "codex", "opencode-go", "moonshot", "xai", "kimi-code", "agy", "radius")
        if name in providers
    ]
    provider_names.extend(sorted(name for name in providers if name not in provider_names))
    sections: list[str] = []
    any_success = False
    limit_order = {
        "five_hour": 0,
        "rolling": 0,
        "balance": 0,
        "seven_day": 1,
        "weekly": 1,
        "seven_day_fable": 2,
        "monthly": 3,
    }

    for provider_name in provider_names:
        provider = providers[provider_name]
        title = {
            "opencode-go": "OpenCode Go",
            "xai": "xAI",
            "kimi-code": "Kimi Code",
            "agy": "Antigravity",
        }.get(provider_name, provider_name.capitalize())
        if not isinstance(provider, dict):
            sections.append(f"{title}: unavailable (invalid response)")
            continue
        accounts = provider.get("accounts")
        if not isinstance(accounts, list) or not accounts:
            error = provider.get("error")
            sections.append(f"{title}: unavailable ({error or 'no account data'})")
            continue

        any_success = True
        lines = [title]
        for account in accounts:
            if not isinstance(account, dict):
                continue
            email = account.get("email")
            if email:
                lines.append(f"  Account: {email}")
            error = account.get("error")
            if error:
                lines.append(f"  Unavailable: {error}")
                continue
            limits = account.get("limits")
            if not isinstance(limits, dict) or not limits:
                lines.append("  No usage windows reported")
                continue
            names = sorted(limits, key=lambda name: (limit_order.get(name, 99), name))
            for name in names:
                limit = limits[name]
                if not isinstance(limit, dict):
                    continue
                amount = limit.get("remaining_amount")
                if amount is not None:
                    balance = format_balance(float(amount), str(limit.get("currency", "")))
                    lines.append(f"  {_human_limit_name(name)}: {balance} available")
                    continue
                remaining = _human_percent(limit.get("remaining_percent"))
                reset = format_reset(float(limit.get("reset_after_seconds", 0)))
                lines.append(
                    f"  {_human_limit_name(name)}: {remaining}% remaining, resets in {reset}"
                )
        sections.append("\n".join(lines))

    return "\n\n".join(sections), any_success


def _read_cached_usage(timeout: float, *, refresh: bool = False) -> UsageFetchResult:
    from .ai_usage import FetchStatus, UsageFetchResult

    path = control_socket_path()
    if path is None:
        raise RuntimeError("driver not running")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(CONTROL_CONNECT_TIMEOUT)
            sock.connect(str(path))
            sock.settimeout(timeout)
            sock.sendall(b"ai-usage --refresh\n" if refresh else b"ai-usage\n")
            with sock.makefile(encoding="utf-8") as stream:
                reply = stream.readline()
    except TimeoutError as exc:
        raise RuntimeError("driver busy") from exc
    except OSError as exc:
        raise RuntimeError("driver not running") from exc
    if reply.strip() == "ERR unknown":
        raise RuntimeError("restart the daemon to enable cached AI usage")
    try:
        if not reply.startswith("OK "):
            raise ValueError("unexpected reply")
        payload = json.loads(reply[3:])
        data = payload["data"]
        if data is not None and not isinstance(data, dict):
            raise ValueError("invalid usage data")
        return UsageFetchResult(FetchStatus(payload["status"]), data)
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeError("invalid usage response from daemon") from exc


def _cmd_usage(args: argparse.Namespace) -> int:
    from .ai_usage import FetchStatus, UsageFetchResult

    timeout = args.timeout if args.timeout is not None else (30.0 if args.refresh else 2.0)
    if timeout <= 0:
        print("timeout must be greater than zero", file=sys.stderr)
        return 2
    try:
        result = _read_cached_usage(timeout=timeout, refresh=args.refresh)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        result = UsageFetchResult(FetchStatus.ERROR)
    report, any_success = _format_usage_report(result.data)
    print(json.dumps(result.data, indent=2) if args.json else report)
    if result.status is FetchStatus.TIMEOUT:
        return 1
    return 0 if any_success else 1


def _read_cached_agent_status(timeout: float, *, refresh: bool = False) -> dict:
    path = control_socket_path()
    if path is None:
        raise RuntimeError("driver not running")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(CONTROL_CONNECT_TIMEOUT)
            sock.connect(str(path))
            sock.settimeout(timeout)
            sock.sendall(b"agent-status --refresh\n" if refresh else b"agent-status\n")
            with sock.makefile(encoding="utf-8") as stream:
                reply = stream.readline()
    except TimeoutError as exc:
        raise RuntimeError("driver busy") from exc
    except OSError as exc:
        raise RuntimeError("driver not running") from exc
    if reply.strip() == "ERR unknown":
        raise RuntimeError("restart the daemon to enable cached agent status")
    try:
        if not reply.startswith("OK "):
            raise ValueError("unexpected reply")
        payload = json.loads(reply[3:])
        if not isinstance(payload, dict) or not isinstance(payload.get("providers"), dict):
            raise ValueError("invalid agent status data")
        return payload
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeError("invalid agent status response from daemon") from exc


def _format_agent_counts(counts: dict) -> str:
    from .agent_status import STATUSES

    parts = []
    for status in STATUSES:
        value = counts.get(status)
        if isinstance(value, int) and value > 0:
            parts.append(f"{value} {status}")
    return ", ".join(parts) if parts else "no sessions"


def _format_agent_report(payload: dict) -> str:
    from .agent_status import summarize

    providers = payload.get("providers") if isinstance(payload, dict) else None
    if not isinstance(providers, dict) or not providers:
        error = payload.get("error") if isinstance(payload, dict) else None
        suffix = f" ({error})" if error else ""
        return f"No agent status data available.{suffix}"
    lines = [f"{name}: {_format_agent_counts(providers[name])}" for name in sorted(providers)]
    if len(providers) > 1:
        lines.append(f"all: {_format_agent_counts(summarize(providers, 'all').counts)}")
    return "\n".join(lines)


def _cmd_agent_status(args: argparse.Namespace) -> int:
    timeout = args.timeout if args.timeout is not None else (15.0 if args.refresh else 2.0)
    if timeout <= 0:
        print("timeout must be greater than zero", file=sys.stderr)
        return 2
    try:
        payload = _read_cached_agent_status(timeout=timeout, refresh=args.refresh)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        payload = {"providers": {}, "error": str(exc)}
    print(json.dumps(payload, indent=2) if args.json else _format_agent_report(payload))
    error = payload.get("error")
    return 1 if error or not payload.get("providers") else 0


def _cmd_render(args: argparse.Namespace) -> int:
    from .icons import render_cached, request_from_button
    from .protocol.ulanzi_d200x import BUTTON_GEOMETRY

    cfg = load_config(args.config or default_config_path())
    page = cfg.get_page(args.page) if args.page else cfg.default_page()
    if page is None:
        print(f"no such page: {args.page}", file=sys.stderr)
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    by_pos = {b.pos: b for b in page.button}
    for pos, geom in BUTTON_GEOMETRY.items():
        b = by_pos.get(pos)
        if b is None:
            continue
        req = request_from_button(b.label, b.icon, geom.width, geom.height, cfg.label)
        cached = render_cached(req)
        target = args.out / f"pos-{pos:02d}.png"
        target.write_bytes(cached.read_bytes())
        print(f"wrote {target}")
    return 0


def _cmd_push(args: argparse.Namespace) -> int:
    from .zip_builder import build_buttons_zip

    cfg = load_config(args.config or default_config_path())
    page = cfg.get_page(args.page) if args.page else cfg.default_page()
    if page is None:
        print(f"no such page: {args.page}", file=sys.stderr)
        return 1
    dev = open_device()
    if dev is None:
        print("device not available (check connection and udev rule)", file=sys.stderr)
        return 1
    try:

        async def _push() -> None:
            await dev.set_brightness(cfg.device.brightness, force=True)
            await dev.set_label_style(cfg.label.model_dump(), force=True)
            blob = build_buttons_zip(page.button, cfg.label)
            await dev.push_buttons_zip(blob)

        asyncio.run(_push())
    finally:
        dev.close()
    print(f"pushed page {page.name!r}")
    return 0


def _cmd_brightness(args: argparse.Namespace) -> int:
    if not (0 <= args.value <= 100):
        print("brightness must be 0..100", file=sys.stderr)
        return 2
    dev = open_device()
    if dev is None:
        print("device not available", file=sys.stderr)
        return 1
    try:
        asyncio.run(dev.set_brightness(args.value, force=True))
    finally:
        dev.close()
    return 0


def _cmd_sniff(args: argparse.Namespace) -> int:
    dev = open_device()
    if dev is None:
        print("device not available", file=sys.stderr)
        return 1

    deadline = time.monotonic() + args.seconds if args.seconds > 0 else None

    async def _loop() -> None:
        async for ev in dev:
            print(
                f"{ev.kind.value:14} pos={ev.pos} encoder={ev.encoder_index} "
                f"pressed={ev.pressed} delta={ev.delta} extras={ev.extras} "
                f"raw={(ev.raw or b'')[:16].hex()}"
            )
            if deadline is not None and time.monotonic() >= deadline:
                break

    try:
        asyncio.run(_loop())
    except KeyboardInterrupt:
        pass
    finally:
        dev.close()
    return 0


def _cmd_install_udev() -> int:
    if host.is_macos():
        print("macOS needs no udev rule; nothing to install")
        return 0
    rule = resources.files("ulanzi_niri.data").joinpath("70-ulanzi-d200x.rules")
    rule_text = rule.read_text()
    target = "/etc/udev/rules.d/70-ulanzi-d200x.rules"
    print("# To install the udev rule, run the following as root:")
    print()
    print(f"sudo tee {target} > /dev/null <<'EOF'")
    print(rule_text.rstrip())
    print("EOF")
    print("sudo udevadm control --reload-rules")
    print("sudo udevadm trigger --subsystem-match=hidraw")
    print()
    print("# Make sure your user is in the 'input' group:")
    print(f"#   sudo usermod -aG input {os.environ.get('USER', '$USER')}")
    print("#   (then log out + back in)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
