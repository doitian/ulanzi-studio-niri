"""TOML configuration model for ulanzi-niri."""

from __future__ import annotations

import logging
import os
import re
import shlex
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from urllib.parse import unquote, urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import host
from .protocol.ulanzi_d200x import (
    BUTTON_GEOMETRY,
    ENCODER_COUNT,
    EXTRA_BUTTON_COUNT,
    EXTRA_BUTTON_POS_BASE,
    WIDE_TILE_POS,
)

log = logging.getLogger(__name__)

LCD_POS_RANGE = set(BUTTON_GEOMETRY.keys())
EXTRA_POS_RANGE = set(range(EXTRA_BUTTON_POS_BASE, EXTRA_BUTTON_POS_BASE + EXTRA_BUTTON_COUNT))
BUTTON_POS_RANGE = LCD_POS_RANGE | EXTRA_POS_RANGE


# ---------------------------------------------------------------------------- actions
class _ActionBase(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoopAction(_ActionBase):
    type: Literal["noop"]


class NiriAction(_ActionBase):
    type: Literal["niri"]
    action: str
    args: list[str] = Field(default_factory=list)
    unsafe_raw: bool = False


class ExecAction(_ActionBase):
    type: Literal["exec"]
    cmd: str | list[str]
    shell: bool = False
    env: dict[str, str] = Field(default_factory=dict)


class UrlAction(_ActionBase):
    type: Literal["url"]
    url: str
    opener: str | None = None  # override; defaults to xdg-open (open on macOS)

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("url must not be empty")
        if "://" not in v and not v.startswith("mailto:"):
            raise ValueError(f"url {v!r} must include a scheme (e.g. https://)")
        return v


class MediaAction(_ActionBase):
    type: Literal["media"]
    cmd: Literal[
        "play-pause",
        "play",
        "pause",
        "next",
        "prev",
        "stop",
        "vol-up",
        "vol-down",
        "mute",
    ]
    player: str | None = None
    step: int = 5  # percent step for volume


_COMBO_MODIFIERS = ("cmd", "alt", "ctrl", "shift", "fn")


def split_combo(combo: str) -> tuple[list[str], str]:
    """Split ``"cmd+shift+4"`` into its modifiers and Hammerspoon key name."""
    modifiers: list[str] = []
    key = combo.strip().lower()
    while True:
        head, separator, rest = key.partition("+")
        if not separator or head not in _COMBO_MODIFIERS:
            break
        modifiers.append(head)
        key = rest
    if not key or ("+" in key and key != "pad+"):
        raise ValueError(
            f"combo {combo!r} must be modifiers ({', '.join(_COMBO_MODIFIERS)}) "
            "and one key joined by '+', e.g. cmd+shift+4"
        )
    return modifiers, key


class KeysAction(_ActionBase):
    type: Literal["keys"]
    keys: str | None = None  # text to type
    combo: str | None = None  # one shortcut, e.g. "cmd+shift+4" (macOS only)
    backend: Literal["auto", "wtype", "ydotool", "hammerspoon"] = "auto"

    @model_validator(mode="after")
    def _validate(self) -> KeysAction:
        if (self.keys is None) == (self.combo is None):
            raise ValueError("keys action requires exactly one of keys or combo")
        if self.combo is not None:
            split_combo(self.combo)
        return self


class PageAction(_ActionBase):
    type: Literal["page"]
    goto: str | None = None
    back: bool = False
    toggle: str | None = None
    cycle: int | None = None  # +1 next page, -1 previous page

    @model_validator(mode="after")
    def _validate(self) -> PageAction:
        if not (self.goto or self.back or self.toggle or self.cycle):
            raise ValueError("page action requires one of: goto, back=true, toggle, cycle")
        return self


class BrightnessAction(_ActionBase):
    type: Literal["brightness"]
    delta: int | None = None
    set: int | None = Field(default=None, alias="set")

    @model_validator(mode="after")
    def _validate(self) -> BrightnessAction:
        if (self.delta is None) == (self.set is None):
            raise ValueError("brightness action requires exactly one of delta or set")
        return self


class SmallWindowAction(_ActionBase):
    type: Literal["small_window"]
    mode: Literal["clock", "stats", "background"]


Action = Annotated[
    NoopAction
    | NiriAction
    | ExecAction
    | UrlAction
    | MediaAction
    | KeysAction
    | PageAction
    | BrightnessAction
    | SmallWindowAction,
    Field(discriminator="type"),
]


# ---------------------------------------------------------------------------- entries
class ButtonEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pos: int
    label: str = ""
    icon: str | None = None
    on_press: Action | None = None
    on_release: Action | None = None
    on_long_press: Action | None = None
    long_press_ms: int = 500

    @field_validator("pos")
    @classmethod
    def _validate_pos(cls, v: int) -> int:
        if v == WIDE_TILE_POS:
            raise ValueError(
                f"pos {WIDE_TILE_POS} is the wide tile; configure it under [[page.wide_tile]] instead"
            )
        if v not in BUTTON_POS_RANGE:
            raise ValueError(
                f"pos {v} out of range; valid: LCD {sorted(LCD_POS_RANGE)}, plain {sorted(EXTRA_POS_RANGE)}"
            )
        return v


class EncoderEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    label: str = ""
    on_press: Action | None = None
    on_rotate_cw: Action | None = None
    on_rotate_ccw: Action | None = None
    on_press_rotate_cw: Action | None = None
    on_press_rotate_ccw: Action | None = None

    @field_validator("index")
    @classmethod
    def _validate_index(cls, v: int) -> int:
        if not (0 <= v < ENCODER_COUNT):
            raise ValueError(f"encoder index must be 0..{ENCODER_COUNT - 1}")
        return v


PROVIDER_URLS = {
    "claude": "https://claude.ai/new#settings/usage",
    "codex": "https://chatgpt.com/#settings/Usage",
    "opencode-go": "https://opencode.ai/go",
    "moonshot": "https://platform.kimi.com/console/account",
    "xai": "https://grok.com/?_s=usage",
    "kimi-code": "https://www.kimi.com/code/console",
    "radius": "https://radius.earendil.com/o/-/billing",
}


class UsageWidget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pos: int
    provider: Literal["claude", "codex", "opencode-go", "moonshot", "xai", "kimi-code", "agy", "radius"]
    account: str = ""  # empty = the provider's active account
    limit: Literal[
        "five_hour", "seven_day", "seven_day_fable", "rolling", "weekly", "monthly", "balance"
    ]
    label: str = ""
    icon: str | None = None
    url: str | None = None  # opened on press; defaults to PROVIDER_URLS[provider]
    gauge: Literal["none", "bars"] = "none"  # usage/time side bars; day-based windows only

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("url must not be empty")
        if "://" not in v:
            raise ValueError(f"url {v!r} must include a scheme (e.g. https://)")
        return v

    @model_validator(mode="after")
    def _validate_limit(self) -> UsageWidget:
        allowed = {
            "claude": {"five_hour", "seven_day", "seven_day_fable"},
            "codex": {"five_hour", "seven_day"},
            "opencode-go": {"rolling", "weekly", "monthly"},
            "moonshot": {"balance"},
            "xai": {"weekly"},
            "kimi-code": {"five_hour", "monthly"},
            "agy": {"five_hour", "weekly"},
            "radius": {"monthly", "balance"},
        }
        if self.limit not in allowed[self.provider]:
            raise ValueError(
                f"{self.limit} limit is not available for the {self.provider} provider"
            )
        return self

    @field_validator("pos")
    @classmethod
    def _validate_pos(cls, v: int) -> int:
        if v not in LCD_POS_RANGE:
            raise ValueError(
                f"widget pos {v} out of range; valid LCD positions: {sorted(LCD_POS_RANGE)}"
            )
        return v


_AGENT_NAME = re.compile(r"(?:all|[a-z0-9][a-z0-9_-]{0,31})$")


class AgentStatusWidget(BaseModel):
    """A button showing agent-berth session counts for one agent or ``all``."""

    model_config = ConfigDict(extra="forbid")

    pos: int
    agent: str = "all"  # provider name, or "all" to sum every provider
    label: str = ""
    icon: str | None = None
    url: str | None = None  # opened on press; blank only refreshes the counts

    @field_validator("agent")
    @classmethod
    def _validate_agent(cls, v: str) -> str:
        v = v.strip().lower()
        if not _AGENT_NAME.fullmatch(v):
            raise ValueError(f"agent {v!r} must be 'all' or a provider name")
        return v

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("url must not be empty")
        if "://" not in v:
            raise ValueError(f"url {v!r} must include a scheme (e.g. https://)")
        return v

    @field_validator("pos")
    @classmethod
    def _validate_pos(cls, v: int) -> int:
        if v not in LCD_POS_RANGE:
            raise ValueError(
                f"widget pos {v} out of range; valid LCD positions: {sorted(LCD_POS_RANGE)}"
            )
        return v


class WideTileEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal[
        "clock", "dial", "stats", "background", "time-date", "time-weekday", "date-time-weekday"
    ] = "clock"
    format: str = "%H:%M:%S"  # strftime for the time portion of clock modes
    image: str | None = None  # for mode=background
    on_press: Action | None = None

    @model_validator(mode="after")
    def _check_background_image(self) -> WideTileEntry:
        if self.mode == "background" and not self.image:
            raise ValueError("wide_tile mode 'background' requires `image` path")
        return self


class PageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    layer: str = "default"
    default: bool = False
    button: list[ButtonEntry] = Field(default_factory=list)
    encoder: list[EncoderEntry] = Field(default_factory=list)
    ai_usage: list[UsageWidget] = Field(default_factory=list)
    # Deprecated alias for `ai_usage`; entries are merged into `ai_usage` on
    # load. Use [[page.ai_usage]] instead of [[page.widget]] in new configs.
    widget: list[UsageWidget] = Field(default_factory=list)
    agent_status: list[AgentStatusWidget] = Field(default_factory=list)
    wide_tile: WideTileEntry | None = None

    @field_validator("wide_tile", mode="before")
    @classmethod
    def _unwrap_wide_tile(cls, v: Any) -> Any:
        # Allow either [page.wide_tile] (table) or [[page.wide_tile]] (single-element array)
        if isinstance(v, list):
            if len(v) == 0:
                return None
            if len(v) > 1:
                raise ValueError("at most one [[page.wide_tile]] per page")
            return v[0]
        return v

    @model_validator(mode="after")
    def _merge_legacy_widget(self) -> PageConfig:
        if self.widget:
            log.warning(
                "page %r: [[page.widget]] is deprecated; rename to [[page.ai_usage]]",
                self.name,
            )
            self.ai_usage = [*self.widget, *self.ai_usage]
            self.widget = []
        return self

    @model_validator(mode="after")
    def _no_dupe_pos(self) -> PageConfig:
        seen: set[int] = set()
        for b in self.button:
            if b.pos in seen:
                raise ValueError(f"page {self.name!r}: duplicate button pos {b.pos}")
            seen.add(b.pos)
        seen_e: set[int] = set()
        for e in self.encoder:
            if e.index in seen_e:
                raise ValueError(f"page {self.name!r}: duplicate encoder index {e.index}")
            seen_e.add(e.index)
        widget_pos = [w.pos for w in self.ai_usage] + [w.pos for w in self.agent_status]
        if len(widget_pos) != len(set(widget_pos)):
            raise ValueError(f"page {self.name!r}: duplicate widget pos")
        overlap = seen & set(widget_pos)
        if overlap:
            raise ValueError(
                f"page {self.name!r}: widget pos {sorted(overlap)} overlaps a button pos"
            )
        return self


class DeviceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brightness: int = Field(default=70, ge=0, le=100)
    stats_interval_ms: int = Field(default=1000, ge=100)
    encoder_coalesce_ms: int = Field(default=50, ge=0)


class AU05Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


def split_http_proxy(proxy: str) -> tuple[str, str | None, str | None, str]:
    """Return ``(scheme, user, password, hostport)`` for an HTTP(S) proxy URL."""
    parsed = urlparse(proxy.strip())
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"http_proxy {proxy!r} has an invalid port") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or port is None:
        raise ValueError(
            f"http_proxy {proxy!r} must be an http:// or https:// URL with a host and port"
        )
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError(f"http_proxy {proxy!r} must not include a path, query, or fragment")
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    user = unquote(parsed.username) if parsed.username is not None else None
    password = unquote(parsed.password or "") if user is not None else None
    return parsed.scheme, user, password, f"{host}:{port}"


class AIUsageConfig(BaseModel):
    """Shared options for all [[page.ai_usage]] widgets."""

    model_config = ConfigDict(extra="forbid")

    # Provider usage and token refresh go only through this proxy. An unusable
    # or down proxy fails the fetch and does not block daemon startup; requests
    # are not sent directly to the API servers.
    http_proxy: str = ""

    @field_validator("http_proxy")
    @classmethod
    def _validate_http_proxy(cls, v: str) -> str:
        # Do not reject an unusable URL here. Config load runs at startup, and
        # a missing proxy must not prevent the daemon from serving the device.
        return v.strip()


class LabelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    align: Literal["top", "middle", "bottom"] = "bottom"
    color: str = "FFFFFF"
    font_name: str = "Roboto"
    show_title: bool = True
    size: int = 28
    weight: int = 80


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device: DeviceConfig = Field(default_factory=DeviceConfig)
    au05: AU05Config = Field(default_factory=AU05Config)
    ai_usage: AIUsageConfig = Field(default_factory=AIUsageConfig)
    label: LabelConfig = Field(default_factory=LabelConfig)
    page: list[PageConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _has_default_page(self) -> Config:
        if not self.page:
            raise ValueError("config must define at least one [[page]]")
        defaults = [p for p in self.page if p.default]
        if len(defaults) > 1:
            raise ValueError("only one page may have default = true")
        if not defaults:
            self.page[0].default = True
        names = [p.name for p in self.page]
        if len(names) != len(set(names)):
            raise ValueError("page names must be unique")
        return self

    def default_page(self) -> PageConfig:
        for p in self.page:
            if p.default:
                return p
        return self.page[0]

    def get_page(self, name: str) -> PageConfig | None:
        for p in self.page:
            if p.name == name:
                return p
        return None

    def pages_in_layer(self, layer: str) -> list[PageConfig]:
        return [p for p in self.page if p.layer == layer]

    def cycle_target(self, current_name: str, step: int) -> str | None:
        """Name of the page ``step`` positions from ``current_name`` within its layer.

        ``step = 1`` is next page, ``step = -1`` is previous page. Returns
        ``None`` when the current page has no layer peers to cycle to.
        """
        current = self.get_page(current_name)
        if current is None:
            return None
        peers = self.pages_in_layer(current.layer)
        names = [p.name for p in peers]
        if not names or current_name not in names:
            return None
        return peers[(names.index(current_name) + step) % len(names)].name


# ---------------------------------------------------------------------------- loading
def default_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "ulanzi-niri" / "config.toml"


_CS_DARWIN_USER_TEMP_DIR = 65537  # from <unistd.h>


def control_socket_path() -> Path | None:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime and host.is_macos():
        runtime = os.confstr(_CS_DARWIN_USER_TEMP_DIR)
    if not runtime:
        return None
    return Path(runtime) / "ulanzi-niri.sock"


class UnsupportedConfigError(ValueError):
    """The config uses features that do not exist on this platform."""


def _iter_actions(cfg: Config) -> Iterator[tuple[str, Action]]:
    for page in cfg.page:
        entries: list[tuple[str, BaseModel]] = [
            *((f"button {b.pos}", b) for b in page.button),
            *((f"encoder {e.index}", e) for e in page.encoder),
        ]
        if page.wide_tile is not None:
            entries.append(("wide_tile", page.wide_tile))
        for where, entry in entries:
            for name, value in entry:
                if isinstance(value, _ActionBase):
                    yield f"page {page.name!r} {where} {name}", cast(Action, value)


def _runs_niri(action: ExecAction) -> bool:
    try:
        argv = shlex.split(action.cmd) if isinstance(action.cmd, str) else action.cmd
    except ValueError:
        return False
    return bool(argv) and Path(argv[0]).name == "niri"


def _macos_problem(action: Action) -> str | None:
    if isinstance(action, NiriAction):
        return f"niri action {action.action!r} requires the niri compositor"
    if isinstance(action, ExecAction) and _runs_niri(action):
        return "exec runs niri, which requires the niri compositor"
    if isinstance(action, KeysAction) and action.backend in {"wtype", "ydotool"}:
        return f"keys backend {action.backend!r} is Linux-only; use 'hammerspoon'"
    if isinstance(action, MediaAction):
        if action.cmd in {"play", "pause", "stop"}:
            return f"media cmd {action.cmd!r} is Linux-only; use 'play-pause'"
        if action.player is not None:
            return "media player selection is Linux-only"
    return None


def _linux_problem(action: Action) -> str | None:
    if isinstance(action, KeysAction):
        if action.backend == "hammerspoon":
            return "keys backend 'hammerspoon' requires macOS"
        if action.combo is not None:
            return "keys combo requires macOS"
    return None


def _check_platform_support(cfg: Config) -> None:
    check, name = (
        (_macos_problem, "macOS") if host.is_macos() else (_linux_problem, "Linux")
    )
    problems = [
        f"  {where}: {problem}"
        for where, action in _iter_actions(cfg)
        if (problem := check(action)) is not None
    ]
    if problems:
        raise UnsupportedConfigError(
            "\n".join([f"config uses features not supported on {name}:", *problems])
        )


def load_config(path: Path | None = None) -> Config:
    p = path or default_config_path()
    with open(p, "rb") as fp:
        data: dict[str, Any] = tomllib.load(fp)
    cfg = Config.model_validate(data)
    _check_platform_support(cfg)
    return cfg
