"""Tests for the plan-usage fetcher and renderer."""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from ulanzi_niri import ai_usage
from ulanzi_niri.ai_usage import (
    FetchStatus,
    UsageFetcher,
    _default_label,
    format_reset,
    render_widget,
    resolve_auth_error,
    resolve_http_status,
    resolve_limit,
    result_auth_denied,
)
from ulanzi_niri.config import UsageWidget

PROVIDERS = {
    "claude": {
        "accounts": [
            {
                "email": "ian@example.com",
                "active": True,
                "limits": {
                    "five_hour": {
                        "used_percent": 20,
                        "remaining_percent": 80,
                        "resets_at": "2026-09-02T04:50:00+00:00",
                        "reset_after_seconds": 1461,
                    },
                    "seven_day": {
                        "used_percent": 3,
                        "remaining_percent": 97,
                        "resets_at": "2026-09-03T08:00:00+00:00",
                        "reset_after_seconds": 99261,
                    },
                    "seven_day_fable": {
                        "used_percent": 2,
                        "remaining_percent": 98,
                        "resets_at": "2026-09-03T08:00:00+00:00",
                        "reset_after_seconds": 99261,
                    },
                },
            }
        ]
    },
    "codex": {
        "accounts": [
            {
                "email": "me@pomail.net",
                "active": True,
                "limits": {
                    "five_hour": {
                        "used_percent": 3,
                        "remaining_percent": 97,
                        "resets_at": "2026-09-02T09:20:05+00:00",
                        "reset_after_seconds": 17666,
                    },
                    "seven_day": {
                        "used_percent": 57,
                        "remaining_percent": 43,
                        "resets_at": "2026-09-07T03:42:00+00:00",
                        "reset_after_seconds": 429381,
                    },
                },
            }
        ]
    },
    "opencode-go": {
        "accounts": [
            {
                "email": "",
                "active": True,
                "limits": {
                    "rolling": {
                        "used_percent": 25,
                        "remaining_percent": 75,
                        "resets_at": "2026-09-02T05:00:00+00:00",
                        "reset_after_seconds": 3600,
                    },
                    "weekly": {
                        "used_percent": 40,
                        "remaining_percent": 60,
                        "resets_at": "2026-09-08T00:00:00+00:00",
                        "reset_after_seconds": 500000,
                    },
                    "monthly": {
                        "used_percent": 10,
                        "remaining_percent": 90,
                        "resets_at": "2026-10-01T00:00:00+00:00",
                        "reset_after_seconds": 2000000,
                    },
                },
            }
        ]
    },
    "moonshot": {
        "accounts": [
            {
                "email": "",
                "active": True,
                "limits": {
                    "balance": {
                        "remaining_amount": 49.59,
                        "currency": "CNY",
                    },
                },
            }
        ]
    },
    "xai": {
        "accounts": [
            {
                "email": "grok@example.com",
                "active": True,
                "limits": {
                    "weekly": {
                        "used_percent": 24,
                        "remaining_percent": 76,
                        "resets_at": "2026-09-13T00:00:00+00:00",
                        "reset_after_seconds": 500000,
                    },
                },
            }
        ]
    },
    "kimi-code": {
        "accounts": [
            {
                "email": "",
                "active": True,
                "limits": {
                    "five_hour": {
                        "used_percent": 16,
                        "remaining_percent": 84,
                        "resets_at": "2026-09-02T05:00:00+00:00",
                        "reset_after_seconds": 3600,
                    },
                    "monthly": {
                        "used_percent": 20,
                        "remaining_percent": 80,
                        "resets_at": "2026-10-01T00:00:00+00:00",
                        "reset_after_seconds": 2000000,
                    },
                },
            }
        ]
    },
}


def test_resolve_limit_by_email() -> None:
    info = resolve_limit(PROVIDERS, "codex", "me@pomail.net", "seven_day")
    assert info is not None
    assert info.remaining_percent == 43
    assert info.reset_after_seconds == 429381


def test_resolve_limit_active_fallback() -> None:
    info = resolve_limit(PROVIDERS, "claude", "", "five_hour")
    assert info is not None
    assert info.remaining_percent == 80


def test_resolve_limit_anonymous_active_credential() -> None:
    providers = {
        "claude": {
            "accounts": [
                {
                    "email": "",
                    "active": True,
                    "limits": PROVIDERS["claude"]["accounts"][0]["limits"],
                }
            ]
        }
    }
    info = resolve_limit(providers, "claude", "previous-config@example.com", "five_hour")
    assert info is not None
    assert info.remaining_percent == 80


def test_resolve_claude_fable_limit() -> None:
    info = resolve_limit(PROVIDERS, "claude", "", "seven_day_fable")
    assert info is not None
    assert info.remaining_percent == 98


def test_default_labels() -> None:
    assert _default_label(UsageWidget(pos=1, provider="claude", limit="five_hour")) == "5H"
    assert _default_label(UsageWidget(pos=1, provider="codex", limit="seven_day")) == "7D"
    assert _default_label(UsageWidget(pos=1, provider="claude", limit="seven_day_fable")) == "FABLE"
    assert _default_label(UsageWidget(pos=1, provider="opencode-go", limit="rolling")) == "5H"
    assert _default_label(UsageWidget(pos=1, provider="opencode-go", limit="weekly")) == "7D"
    assert _default_label(UsageWidget(pos=1, provider="opencode-go", limit="monthly")) == "30D"
    assert _default_label(UsageWidget(pos=1, provider="moonshot", limit="balance")) == "BAL"
    assert _default_label(UsageWidget(pos=1, provider="xai", limit="weekly")) == "7D"
    assert _default_label(UsageWidget(pos=1, provider="kimi-code", limit="five_hour")) == "5H"
    assert _default_label(UsageWidget(pos=1, provider="kimi-code", limit="monthly")) == "30D"


def test_resolve_limit_missing() -> None:
    assert resolve_limit(PROVIDERS, "codex", "nobody@x.com", "five_hour") is None
    assert resolve_limit(PROVIDERS, "claude", "ian@example.com", "thirty_day") is None
    assert resolve_limit({}, "claude", "", "five_hour") is None


def test_resolve_auth_error_account() -> None:
    providers = {
        "claude": {
            "accounts": [
                {
                    "email": "ian@example.com",
                    "active": True,
                    "limits": None,
                    "error": "auth denied: HTTP 401 from https://api.anthropic.com: ...",
                }
            ]
        }
    }
    assert resolve_auth_error(providers, "claude", "") is not None


def test_resolve_auth_error_provider_level() -> None:
    providers = {
        "claude": {
            "error": "auth missing: claude token not found — run `claude /login` to authenticate"
        }
    }
    assert resolve_auth_error(providers, "claude", "") is not None


def test_resolve_auth_error_none() -> None:
    assert resolve_auth_error(PROVIDERS, "claude", "") is None
    assert resolve_auth_error({}, "claude", "") is None


def test_result_auth_denied() -> None:
    assert result_auth_denied(None) is False
    assert result_auth_denied({"providers": PROVIDERS}) is False
    assert (
        result_auth_denied(
            {"providers": {"claude": {"accounts": [{"error": "auth denied: HTTP 401"}]}}}
        )
        is True
    )
    assert result_auth_denied({"providers": {"claude": {"error": "auth missing"}}}) is True


def test_provider_error_does_not_classify_transport_failure_as_auth() -> None:
    provider = ai_usage._provider_error(
        "request to https://api.anthropic.com failed: SSL: UNEXPECTED_EOF_WHILE_READING"
    )

    assert provider == {
        "error": "request failed: request to https://api.anthropic.com failed: "
        "SSL: UNEXPECTED_EOF_WHILE_READING"
    }
    assert result_auth_denied({"providers": {"claude": provider}}) is False


def test_provider_error_classifies_missing_and_rejected_credentials() -> None:
    assert ai_usage._provider_error("claude token not found") == {
        "error": "auth missing: claude token not found"
    }
    assert ai_usage._provider_error("HTTP 401 from https://example.test") == {
        "error": "auth denied: HTTP 401 from https://example.test"
    }


def test_render_widget_auth_error() -> None:
    providers = {
        "claude": {
            "accounts": [
                {
                    "email": "ian@example.com",
                    "active": True,
                    "limits": None,
                    "error": "auth denied: HTTP 401 from https://api.anthropic.com",
                }
            ]
        }
    }
    widget = UsageWidget(pos=1, provider="claude", account="", limit="five_hour")
    png = render_widget(widget, providers)
    assert Image.open(io.BytesIO(png)).size == (196, 196)


def test_resolve_http_status() -> None:
    providers = {
        "claude": {
            "accounts": [
                {
                    "email": "ian@example.com",
                    "active": True,
                    "limits": None,
                    "error": "auth denied: HTTP 403 from https://api.anthropic.com: forbidden",
                }
            ]
        },
        "codex": {
            "accounts": [
                {
                    "email": "me@pomail.net",
                    "active": True,
                    "limits": None,
                    "error": "transient failure: HTTP 429 from https://api.openai.com: slow down",
                }
            ]
        },
    }
    assert resolve_http_status(providers, "claude", "") == 403
    assert resolve_http_status(providers, "codex", "") == 429


def test_resolve_http_status_provider_level() -> None:
    providers = {"claude": {"error": "transient failure: HTTP 500 from https://api.anthropic.com"}}
    assert resolve_http_status(providers, "claude", "") == 500


def test_resolve_http_status_none() -> None:
    assert resolve_http_status(PROVIDERS, "claude", "") is None
    assert resolve_http_status({}, "claude", "") is None
    assert (
        resolve_http_status(
            {"claude": {"error": "auth missing: claude token not found"}}, "claude", ""
        )
        is None
    )


def test_resolve_http_status_isolated_per_provider() -> None:
    providers = {
        "claude": {
            "accounts": [
                {"email": "ian@example.com", "active": True, "error": "auth denied: HTTP 401"}
            ]
        },
        "codex": PROVIDERS["codex"],
    }
    assert resolve_http_status(providers, "claude", "") == 401
    assert resolve_http_status(providers, "codex", "") is None


def test_format_reset() -> None:
    assert format_reset(0) == "now"
    assert format_reset(-5) == "now"
    assert format_reset(53) == "<1m"
    assert format_reset(1461) == "24m"
    assert format_reset(17666) == "4h54m"
    assert format_reset(99261) == "1d3h"
    assert format_reset(429381) == "4d23h"


def test_render_widget_dimensions() -> None:
    widget = UsageWidget(pos=1, provider="claude", account="", limit="five_hour", label="Claude 5h")
    png = render_widget(widget, PROVIDERS)
    img = Image.open(io.BytesIO(png))
    assert img.size == (196, 196)


def test_render_widget_missing_data() -> None:
    widget = UsageWidget(
        pos=1, provider="codex", account="nobody@x.com", limit="five_hour", label="Codex 5h"
    )
    png = render_widget(widget, PROVIDERS)
    assert Image.open(io.BytesIO(png)).size == (196, 196)


def test_render_widget_keeps_provider_data_when_other_provider_failed(monkeypatch) -> None:
    drawn = []
    monkeypatch.setattr(
        ai_usage, "_draw_fit", lambda _draw, _center, text, *_args, **_kwargs: drawn.append(text)
    )
    widget = UsageWidget(pos=1, provider="claude", account="", limit="five_hour")

    render_widget(widget, PROVIDERS, status=FetchStatus.ERROR)

    assert "80%" in drawn
    assert "Err" not in drawn


def test_render_widget_shows_timeout_only_for_timed_out_provider(monkeypatch) -> None:
    drawn: list[str] = []
    monkeypatch.setattr(
        ai_usage, "_draw_fit", lambda _draw, _center, text, *_args, **_kwargs: drawn.append(text)
    )
    providers = {
        "claude": PROVIDERS["claude"],
        "radius": {"error": "timeout: timed out after 20s"},
    }

    render_widget(
        UsageWidget(pos=1, provider="claude", limit="five_hour"),
        providers,
        status=FetchStatus.ERROR,
    )
    render_widget(
        UsageWidget(pos=2, provider="radius", limit="monthly"),
        providers,
        status=FetchStatus.ERROR,
    )

    assert drawn == ["80%", "TO"]


def test_render_widget_corner_icon(tmp_path, monkeypatch) -> None:
    icon = tmp_path / "app.png"
    Image.new("RGB", (64, 64), (255, 255, 255)).save(icon)

    widget = UsageWidget(
        pos=1,
        provider="claude",
        account="",
        limit="five_hour",
        icon="app",
    )

    monkeypatch.setattr(ai_usage, "resolve_icon_path", lambda _name: str(icon))

    img = Image.open(io.BytesIO(render_widget(widget, PROVIDERS))).convert("RGB")
    assert img.size == (196, 196)
    assert img.getpixel((164, 32)) != (0, 0, 0)
    assert img.getpixel((0, 0)) == (0, 0, 0)


def test_render_widget_missing_icon_falls_back_to_black(monkeypatch) -> None:
    widget = UsageWidget(
        pos=1,
        provider="claude",
        account="",
        limit="five_hour",
        icon="nope",
    )

    monkeypatch.setattr(ai_usage, "resolve_icon_path", lambda _name: None)

    img = Image.open(io.BytesIO(render_widget(widget, PROVIDERS))).convert("RGB")
    assert img.getpixel((0, 0)) == (0, 0, 0)


def _limit_info(
    remaining: float, seconds: float, resets_at: str = "2026-09-03T08:00:00+00:00"
) -> ai_usage.UsageLimit:
    return ai_usage.UsageLimit(
        remaining_percent=remaining, resets_at=resets_at, reset_after_seconds=seconds
    )


def test_gauges_cover_day_windows_only() -> None:
    for limit in ("five_hour", "rolling", "balance", "absent"):
        assert ai_usage.gauges(_limit_info(50, 86400), limit) is None
    assert ai_usage.gauges(None, "seven_day") is None
    balance = ai_usage.UsageLimit(
        remaining_percent=None,
        resets_at="",
        reset_after_seconds=0,
        remaining_amount=12.0,
        currency="USD",
    )
    assert ai_usage.gauges(balance, "seven_day") is None


def test_gauges_clamp_remaining_share_of_period() -> None:
    day = 86400
    assert ai_usage.gauges(_limit_info(40, 3.5 * day), "seven_day") == (0.4, 0.5)
    assert ai_usage.gauges(_limit_info(0, 15 * day), "monthly") == (0.0, 0.5)
    assert ai_usage.gauges(_limit_info(60, 0), "weekly") == (0.6, 0.0)
    assert ai_usage.gauges(_limit_info(60, 30 * day), "weekly") == (0.6, 1.0)
    assert ai_usage.gauges(_limit_info(60, 0, resets_at=""), "weekly") == (0.6, None)


def test_render_widget_gauge_bars() -> None:
    widget = UsageWidget(pos=1, provider="claude", limit="seven_day", gauge="bars")
    img = Image.open(io.BytesIO(render_widget(widget, PROVIDERS))).convert("RGB")
    # 97% usage fills most of the left bar; the top sliver stays on the track.
    assert img.getpixel((10, 180)) == ai_usage._COLOR_GREEN
    assert img.getpixel((10, 72)) == ai_usage._COLOR_TRACK
    # 16% of the window remains: the right bar is blue at the bottom, track above.
    assert img.getpixel((185, 180)) == ai_usage._COLOR_BLUE
    assert img.getpixel((185, 100)) == ai_usage._COLOR_TRACK


def test_reset_color_thresholds() -> None:
    now = datetime(2030, 3, 10, tzinfo=UTC)
    day = timedelta(days=1)
    assert ai_usage._reset_color(now + 2 * day, now) == ai_usage._COLOR_RED
    assert ai_usage._reset_color(now + 3 * day, now) == ai_usage._COLOR_RED
    assert ai_usage._reset_color(now + 5 * day, now) == ai_usage._COLOR_YELLOW
    assert ai_usage._reset_color(now + 7 * day, now) == ai_usage._COLOR_YELLOW
    assert ai_usage._reset_color(now + 8 * day, now) == ai_usage._COLOR_WHITE
    assert ai_usage._reset_color(None, now) == ai_usage._COLOR_WHITE


class _RecordingDraw:
    def __init__(self) -> None:
        self.ellipses = []
        self.texts = []

    def ellipse(self, box, fill=None) -> None:
        self.ellipses.append((box, fill))

    def textbbox(self, _xy, text, font=None):
        return (0, 0, 8 * len(text), 12)

    def text(self, _xy, text, font=None, fill=None) -> None:
        self.texts.append(text)


def test_draw_reset_pips_one_per_reset_colored_by_expiry() -> None:
    now = datetime(2030, 3, 10, tzinfo=UTC)
    soon = now + timedelta(days=1)
    later = now + timedelta(days=30)
    draw = _RecordingDraw()
    ai_usage._draw_reset_pips(draw, 98, 140, 3, [soon, later], now)
    assert [fill for _, fill in draw.ellipses] == [
        ai_usage._COLOR_RED,
        ai_usage._COLOR_WHITE,
        ai_usage._COLOR_WHITE,
    ]
    assert draw.texts == []


def test_draw_reset_pips_collapse_above_three() -> None:
    now = datetime(2030, 3, 10, tzinfo=UTC)
    draw = _RecordingDraw()
    ai_usage._draw_reset_pips(draw, 98, 140, 5, [now + timedelta(days=1)], now)
    assert [fill for _, fill in draw.ellipses] == [ai_usage._COLOR_RED]
    assert draw.texts == ["×5"]


def test_draw_reset_pips_pixel_positions() -> None:
    img = Image.new("RGB", (196, 196), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    now = datetime(2030, 3, 10, tzinfo=UTC)
    soon = now + timedelta(days=1)
    later = now + timedelta(days=30)
    ai_usage._draw_reset_pips(draw, 98, 140, 2, [soon, later], now)
    assert img.getpixel((90, 140)) == ai_usage._COLOR_RED
    assert img.getpixel((106, 140)) == ai_usage._COLOR_WHITE
    assert img.getpixel((98, 140)) == (0, 0, 0)


def test_resolve_limit_carries_reset_credits() -> None:
    providers = copy.deepcopy(PROVIDERS)
    account = providers["codex"]["accounts"][0]
    account["reset_credits"] = 2
    account["reset_expiries"] = ["2030-03-20T00:00:00Z", 5]
    info = resolve_limit(providers, "codex", "", "seven_day")
    assert info is not None
    assert info.reset_credits == 2
    assert info.reset_expiries == ("2030-03-20T00:00:00Z",)
    info = resolve_limit(PROVIDERS, "codex", "", "seven_day")
    assert info is not None
    assert info.reset_credits == 0
    assert info.reset_expiries == ()


def test_render_widget_reset_pips_on_seven_day_only(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(
        ai_usage,
        "_draw_reset_pips",
        lambda _draw, _cx, _y, count, expiries, _now: calls.append((count, expiries)),
    )
    providers = copy.deepcopy(PROVIDERS)
    providers["claude"]["accounts"][0]["reset_credits"] = 2
    providers["claude"]["accounts"][0]["reset_expiries"] = [
        "2099-01-02T00:00:00+00:00",
        "bad",
    ]

    widget = UsageWidget(pos=1, provider="claude", limit="seven_day")
    render_widget(widget, providers)

    assert calls == [(2, [datetime(2099, 1, 2, tzinfo=UTC), None])]

    widget = UsageWidget(pos=1, provider="claude", limit="five_hour")
    render_widget(widget, providers)

    assert len(calls) == 1


def test_render_widget_gauge_draws_nothing_when_off_or_hour_window() -> None:
    for gauge, limit in (("none", "seven_day"), ("bars", "five_hour")):
        widget = UsageWidget(pos=1, provider="claude", limit=limit, gauge=gauge)
        img = Image.open(io.BytesIO(render_widget(widget, PROVIDERS))).convert("RGB")
        for point in ((10, 100), (185, 100)):
            assert img.getpixel(point) == (0, 0, 0), (gauge, limit, point)


async def test_fetch_usage_combines_providers(monkeypatch) -> None:
    async def immediate(func, *args):
        return func(*args)

    monkeypatch.setattr(ai_usage.asyncio, "to_thread", immediate)
    monkeypatch.setattr(ai_usage, "_fetch_claude", lambda _timeout: PROVIDERS["claude"])
    monkeypatch.setattr(ai_usage, "_fetch_codex", lambda _timeout: PROVIDERS["codex"])
    monkeypatch.setattr(ai_usage, "_fetch_opencode_go", lambda _timeout: PROVIDERS["opencode-go"])
    monkeypatch.setattr(ai_usage, "_fetch_moonshot", lambda _timeout: PROVIDERS["moonshot"])
    monkeypatch.setattr(ai_usage, "_fetch_xai", lambda _timeout: PROVIDERS["xai"])
    monkeypatch.setattr(ai_usage, "_fetch_kimi_code", lambda _timeout: PROVIDERS["kimi-code"])
    monkeypatch.setattr(ai_usage, "_fetch_agy", lambda _timeout: PROVIDERS["claude"])
    monkeypatch.setattr(ai_usage, "_fetch_radius", lambda _timeout: PROVIDERS["moonshot"])
    result = await ai_usage.fetch_usage()
    assert result.status is FetchStatus.OK
    assert result.data == {
        "providers": {**PROVIDERS, "agy": PROVIDERS["claude"], "radius": PROVIDERS["moonshot"]}
    }


async def test_fetch_usage_preserves_provider_error(monkeypatch) -> None:
    async def immediate(func, *args):
        return func(*args)

    monkeypatch.setattr(ai_usage.asyncio, "to_thread", immediate)
    error = {"error": "auth missing: codex token not found"}
    monkeypatch.setattr(ai_usage, "_fetch_claude", lambda _timeout: PROVIDERS["claude"])
    monkeypatch.setattr(ai_usage, "_fetch_codex", lambda _timeout: error)
    monkeypatch.setattr(ai_usage, "_fetch_opencode_go", lambda _timeout: PROVIDERS["opencode-go"])
    monkeypatch.setattr(ai_usage, "_fetch_moonshot", lambda _timeout: PROVIDERS["moonshot"])
    monkeypatch.setattr(ai_usage, "_fetch_xai", lambda _timeout: PROVIDERS["xai"])
    monkeypatch.setattr(ai_usage, "_fetch_kimi_code", lambda _timeout: PROVIDERS["kimi-code"])
    monkeypatch.setattr(ai_usage, "_fetch_agy", lambda _timeout: PROVIDERS["claude"])
    monkeypatch.setattr(ai_usage, "_fetch_radius", lambda _timeout: PROVIDERS["moonshot"])
    result = await ai_usage.fetch_usage()
    assert result.status is FetchStatus.ERROR
    assert result.data == {
        "providers": {
            "claude": PROVIDERS["claude"],
            "codex": error,
            "opencode-go": PROVIDERS["opencode-go"],
            "moonshot": PROVIDERS["moonshot"],
            "xai": PROVIDERS["xai"],
            "kimi-code": PROVIDERS["kimi-code"],
            "agy": PROVIDERS["claude"],
            "radius": PROVIDERS["moonshot"],
        }
    }


def test_codex_window_key() -> None:
    assert ai_usage._codex_window_key(18000) == "five_hour"
    assert ai_usage._codex_window_key(604800) == "seven_day"
    assert ai_usage._codex_window_key(123) == "window_123s"


def test_opencode_go_key_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("OPENCODE_GO_API_KEY", " test-key ")
    assert ai_usage._opencode_go_key() == "test-key"


def test_opencode_go_key_from_auth_file(monkeypatch, tmp_path) -> None:
    auth_dir = tmp_path / "opencode"
    auth_dir.mkdir()
    (auth_dir / "auth.json").write_text(
        json.dumps({"opencode-go": {"type": "api", "key": "stored-key"}})
    )
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))

    assert ai_usage._opencode_go_key() == "stored-key"


def test_fetch_opencode_go(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(ai_usage, "_opencode_go_key", lambda: "test-key")
    monkeypatch.setattr(
        ai_usage,
        "_request_json",
        lambda *_args, **_kwargs: {
            "usage": {
                "rolling": {"status": "ok", "percent": 25, "resetsAt": "2099-01-01T00:00:00Z"},
                "weekly": {"status": "ok", "percent": 40, "resetsAt": "2099-01-02T00:00:00Z"},
                "monthly": {"status": "ok", "percent": 10, "resetsAt": "2099-02-01T00:00:00Z"},
            }
        },
    )

    provider = ai_usage._fetch_opencode_go(5)
    limits = provider["accounts"][0]["limits"]

    assert limits["rolling"]["remaining_percent"] == 75
    assert limits["weekly"]["remaining_percent"] == 60
    assert limits["monthly"]["remaining_percent"] == 90


_GO_USAGE = {
    "usage": {"rolling": {"status": "ok", "percent": 25, "resetsAt": "2099-01-01T00:00:00Z"}}
}


def _opencode_db(tmp_path, value: dict) -> Path:
    directory = tmp_path / "opencode"
    directory.mkdir(exist_ok=True)
    path = directory / "opencode.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE credential (id text PRIMARY KEY, integration_id text, label text NOT NULL,"
            " value text NOT NULL, connector_id text, method_id text, active integer,"
            " time_created integer NOT NULL, time_updated integer NOT NULL)"
        )
        db.execute(
            "INSERT INTO credential VALUES ('cred_1', 'opencode', 'Default', ?, NULL, NULL, 1, 1, 1)",
            (json.dumps(value),),
        )
    return path


def _console_value(expires: int) -> dict:
    return {
        "type": "oauth",
        "methodID": "device",
        "access": "old-access",
        "refresh": "old-refresh",
        "expires": expires,
        "metadata": {"server": "https://console.test", "orgID": "org_1", "orgName": "Org"},
    }


def test_opencode_go_usage_with_console_oauth(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    _opencode_db(tmp_path, _console_value(4102444800000))
    calls = []

    def request_json(url, token, _timeout, *, extra_headers=None):
        calls.append((url, token, extra_headers))
        return _GO_USAGE

    monkeypatch.setattr(ai_usage, "_request_json", request_json)

    assert ai_usage._opencode_go_usage(5) == _GO_USAGE
    assert calls == [(ai_usage._OPENCODE_GO_CONSOLE_USAGE_URL, "old-access", {"x-org-id": "org_1"})]


def test_opencode_console_token_refreshes_and_writes_back(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    path = _opencode_db(tmp_path, _console_value(1000))
    posts = []

    def post(url, values, _timeout, **kwargs):
        posts.append((url, values, kwargs.get("json_body")))
        return {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600}

    monkeypatch.setattr(ai_usage, "_post_form_json", post)
    credential = ai_usage._opencode_console_credential()

    assert ai_usage._opencode_console_access_token(credential, 5) == "new-access"
    assert posts == [
        (
            "https://console.test/auth/device/token",
            {
                "grant_type": "refresh_token",
                "refresh_token": "old-refresh",
                "client_id": "opencode-cli",
            },
            True,
        )
    ]
    with sqlite3.connect(path) as db:
        stored = json.loads(db.execute("SELECT value FROM credential").fetchone()[0])
    assert stored["access"] == "new-access"
    assert stored["refresh"] == "new-refresh"
    assert stored["metadata"]["orgID"] == "org_1"


def test_opencode_console_refresh_keeps_newer_credential(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    path = _opencode_db(tmp_path, _console_value(1000))
    credential = ai_usage._opencode_console_credential()
    with sqlite3.connect(path) as db:
        db.execute("UPDATE credential SET value = '{}'")
    monkeypatch.setattr(
        ai_usage,
        "_post_form_json",
        lambda *_args, **_kwargs: {"access_token": "new-access", "expires_in": 3600},
    )

    with pytest.raises(RuntimeError, match="changed while refreshing"):
        ai_usage._opencode_console_access_token(credential, 5)


def test_opencode_go_usage_falls_back_to_api_key(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    _opencode_db(tmp_path, _console_value(4102444800000))
    (tmp_path / "opencode" / "auth.json").write_text(
        json.dumps({"opencode-go": {"type": "api", "key": "stored-key"}})
    )
    monkeypatch.setattr(
        ai_usage, "_opencode_console_access_token", lambda *_args, **_kwargs: "access"
    )

    def request_json(url, token, _timeout, *, extra_headers=None):
        if url == ai_usage._OPENCODE_GO_CONSOLE_USAGE_URL:
            raise ai_usage._HTTPStatusError(401, "HTTP 401")
        assert (url, token) == (ai_usage._OPENCODE_GO_USAGE_URL, "stored-key")
        return _GO_USAGE

    monkeypatch.setattr(ai_usage, "_request_json", request_json)

    assert ai_usage._opencode_go_usage(5) == _GO_USAGE


def test_moonshot_credential_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("MOONSHOT_API_KEY", " test-key ")
    monkeypatch.delenv("MOONSHOT_BASE_URL", raising=False)
    key, url, currency = ai_usage._moonshot_credential()
    assert key == "test-key"
    assert url == ai_usage._MOONSHOT_BALANCE_URL_AI
    assert currency == "USD"


def test_moonshot_credential_base_url_override(monkeypatch) -> None:
    monkeypatch.setenv("MOONSHOT_API_KEY", "test-key")
    monkeypatch.setenv("MOONSHOT_BASE_URL", "https://api.moonshot.cn/v1/")
    key, url, currency = ai_usage._moonshot_credential()
    assert key == "test-key"
    assert url == "https://api.moonshot.cn/v1/users/me/balance"
    assert currency == "CNY"


def test_moonshot_credential_from_auth_file(monkeypatch, tmp_path) -> None:
    auth_dir = tmp_path / "opencode"
    auth_dir.mkdir()
    (auth_dir / "auth.json").write_text(
        json.dumps(
            {
                "moonshotai": {"type": "api", "key": "intl-key"},
                "moonshotai-cn": {"type": "api", "key": "cn-key"},
            }
        )
    )
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))

    key, url, currency = ai_usage._moonshot_credential()
    assert key == "intl-key"
    assert url == ai_usage._MOONSHOT_BALANCE_URL_AI
    assert currency == "USD"


def test_moonshot_credential_cn_fallback(monkeypatch, tmp_path) -> None:
    auth_dir = tmp_path / "opencode"
    auth_dir.mkdir()
    (auth_dir / "auth.json").write_text(
        json.dumps({"moonshotai-cn": {"type": "api", "key": "cn-key"}})
    )
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))

    key, url, currency = ai_usage._moonshot_credential()
    assert key == "cn-key"
    assert url == ai_usage._MOONSHOT_BALANCE_URL_CN
    assert currency == "CNY"


def test_fetch_moonshot(monkeypatch) -> None:
    monkeypatch.setattr(
        ai_usage,
        "_moonshot_credential",
        lambda: ("test-key", ai_usage._MOONSHOT_BALANCE_URL_CN, "CNY"),
    )
    monkeypatch.setattr(
        ai_usage,
        "_request_json",
        lambda *_args, **_kwargs: {
            "code": 0,
            "data": {
                "available_balance": 97.32403,
                "voucher_balance": 90.0,
                "cash_balance": 7.32403,
            },
            "scode": "0x0",
            "status": True,
        },
    )

    provider = ai_usage._fetch_moonshot(5)
    limits = provider["accounts"][0]["limits"]

    assert limits["balance"] == {"remaining_amount": 97.32403, "currency": "CNY"}


def test_fetch_moonshot_bad_response(monkeypatch) -> None:
    monkeypatch.setattr(
        ai_usage,
        "_moonshot_credential",
        lambda: ("test-key", ai_usage._MOONSHOT_BALANCE_URL_AI, "USD"),
    )
    monkeypatch.setattr(ai_usage, "_request_json", lambda *_args, **_kwargs: {"code": 10001})

    provider = ai_usage._fetch_moonshot(5)

    assert "error" in provider


def test_format_balance() -> None:
    assert ai_usage.format_balance(4.96, "USD") == "$4.96"
    assert ai_usage.format_balance(97.32403, "CNY") == "¥97.32"
    assert ai_usage.format_balance(1.5, "EUR") == "EUR 1.50"


def test_balance_color_thresholds() -> None:
    assert ai_usage._balance_color(70.0, "CNY") == ai_usage._COLOR_GREEN
    assert ai_usage._balance_color(36.0, "CNY") == ai_usage._COLOR_YELLOW
    assert ai_usage._balance_color(35.99, "CNY") == ai_usage._COLOR_RED
    assert ai_usage._balance_color(12.0, "USD") == ai_usage._COLOR_GREEN
    assert ai_usage._balance_color(6.0, "USD") == ai_usage._COLOR_YELLOW
    assert ai_usage._balance_color(5.99, "USD") == ai_usage._COLOR_RED


def test_resolve_limit_balance() -> None:
    info = resolve_limit(PROVIDERS, "moonshot", "", "balance")
    assert info is not None
    assert info.remaining_amount == 49.59
    assert info.currency == "CNY"
    assert info.remaining_percent is None


def test_render_widget_balance(monkeypatch) -> None:
    drawn = []
    monkeypatch.setattr(
        ai_usage, "_draw_fit", lambda _draw, _center, text, *_args, **_kwargs: drawn.append(text)
    )
    bottom = []
    monkeypatch.setattr(
        ai_usage,
        "_draw_fit_bottom",
        lambda _draw, _cx, _bottom, text, *_args, **_kwargs: bottom.append(text),
    )
    widget = UsageWidget(pos=1, provider="moonshot", account="", limit="balance")

    render_widget(widget, PROVIDERS)

    assert "¥49" in drawn
    assert bottom == [".59"]


def test_balance_parts() -> None:
    assert ai_usage._balance_parts(87.32403, "CNY") == ("¥87", ".32")
    assert ai_usage._balance_parts(123.45, "USD") == ("$123", ".45")
    assert ai_usage._balance_parts(5.999, "USD") == ("$6", ".00")
    assert ai_usage._balance_parts(-2.5, "USD") == ("$0", ".00")
    assert ai_usage._balance_parts(12345.0, "CNY") == ("¥12K", ".345")
    assert ai_usage._balance_parts(12346.0, "CNY") == ("¥12K", ".346")
    assert ai_usage._balance_parts(123456.0, "USD") == ("$123K", ".456")
    assert ai_usage._balance_parts(1500.0, "USD") == ("$1K", ".500")
    assert ai_usage._balance_parts(12345678.0, "USD") == ("$12M", ".345")
    assert ai_usage._balance_parts(45_000_000_000.0, "USD") == ("$45B", ".000")
    assert ai_usage._balance_parts(999500.0, "USD") == ("$999K", ".500")
    assert ai_usage._balance_parts(12.5, "EUR") == ("EUR 12", ".50")


def test_draw_fit_reference_keeps_short_text_at_reference_size(monkeypatch) -> None:
    img = Image.new("RGB", (196, 196))
    draw = ImageDraw.Draw(img)
    sizes = {}
    monkeypatch.setattr(
        ai_usage,
        "_draw_centered",
        lambda _draw, _center, text, font, _fill: sizes.update({text: font.size}),
    )
    reference = "$00M"
    ai_usage._draw_fit(draw, (98, 98), "$12", 56, (0, 0, 0), 156, reference=reference)
    ai_usage._draw_fit(draw, (98, 98), "$123", 56, (0, 0, 0), 156, reference=reference)
    ai_usage._draw_fit(draw, (98, 98), "$12K", 56, (0, 0, 0), 156, reference=reference)
    ai_usage._draw_fit(draw, (98, 98), "$123K", 56, (0, 0, 0), 156, reference=reference)

    assert sizes["$12"] == sizes["$123"] == sizes["$12K"]
    assert sizes["$123K"] < sizes["$123"]


def test_jwt_email() -> None:
    payload = base64.urlsafe_b64encode(json.dumps({"email": "me@example.com"}).encode()).rstrip(
        b"="
    )
    assert ai_usage._jwt_email(f"header.{payload.decode()}.signature") == "me@example.com"
    assert ai_usage._jwt_email("not-a-jwt") == ""


def test_claude_refreshes_expired_token(monkeypatch, tmp_path) -> None:
    credential = {
        "claudeAiOauth": {
            "accessToken": "old-access",
            "refreshToken": "old-refresh",
            "expiresAt": 1,
        },
        "preserved": True,
    }
    written = []
    monkeypatch.setattr(
        ai_usage,
        "_refresh_token",
        lambda *_args: {
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
        },
    )
    monkeypatch.setattr(
        ai_usage,
        "_write_json_atomic",
        lambda _path, value, **_kwargs: written.append(value),
    )

    token = ai_usage._claude_access_token(tmp_path / "credentials.json", credential, 5)

    assert token == "new-access"
    assert credential["claudeAiOauth"]["refreshToken"] == "new-refresh"
    assert credential["preserved"] is True
    assert written == [credential]


def test_claude_resets_from_cedar_ember() -> None:
    grant = {
        "resets_left": 1,
        "usable_now": True,
        "paused": False,
        "ends_at": "2030-03-20T00:00:00Z",
    }
    result = ai_usage._claude_resets(
        {
            "cedar_ember": {
                "eligible": True,
                "grants": [
                    grant,
                    {**grant, "resets_left": 2, "ends_at": "2030-03-19T00:00:00+00:00"},
                    {**grant, "resets_left": 1, "ends_at": None},
                    {**grant, "usable_now": False},
                    {**grant, "paused": True},
                    {**grant, "resets_left": 0},
                    {**grant, "resets_left": "1"},
                    None,
                ],
            }
        }
    )
    assert result == {
        "count": 4,
        "expiries": [
            "2030-03-19T00:00:00+00:00",
            "2030-03-19T00:00:00+00:00",
            "2030-03-20T00:00:00+00:00",
        ],
    }
    for block in ({"eligible": False, "grants": [grant]}, None, "nope"):
        assert ai_usage._claude_resets({"cedar_ember": block}) == {"count": 0, "expiries": []}
    assert ai_usage._claude_resets({}) == {"count": 0, "expiries": []}


def test_fetch_claude_reads_cedar_ember_resets(monkeypatch, tmp_path) -> None:
    config_dir = tmp_path / ".claude"
    config_dir.mkdir()
    (config_dir / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "claude-access",
                    "refreshToken": "claude-refresh",
                    "expiresAt": 0,
                }
            }
        )
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    calls = []

    def fake_request(url, _token, _timeout, _refresh, *, extra_headers=None):
        calls.append((url, extra_headers))
        return {
            "five_hour": {"utilization": 20, "resets_at": "2099-03-18T17:00:00Z"},
            "cedar_ember": {
                "eligible": True,
                "grants": [
                    {
                        "id": "secret-handle",
                        "resets_left": 2,
                        "usable_now": True,
                        "paused": False,
                        "ends_at": "2099-04-20T00:00:00Z",
                    }
                ],
            },
        }

    monkeypatch.setattr(ai_usage, "_request_json_retry_unauthorized", fake_request)

    provider = ai_usage._fetch_claude(5)

    assert calls[0][0] == "https://api.anthropic.com/api/oauth/usage?cedar_ember=1"
    assert calls[0][1]["User-Agent"].startswith("claude-cli/2.1.")
    assert calls[0][1]["User-Agent"].endswith(" (external, cli)")
    account = provider["accounts"][0]
    assert account["reset_credits"] == 2
    assert account["reset_expiries"] == [
        "2099-04-20T00:00:00+00:00",
        "2099-04-20T00:00:00+00:00",
    ]
    assert "secret-handle" not in json.dumps(provider)


def test_grok_limits_missing_percent_is_unused() -> None:
    limits = ai_usage._grok_limits(
        {
            "config": {
                "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY", "end": "2030-03-18T12:00:00Z"}
            }
        }
    )
    assert limits["weekly"]["remaining_percent"] == 100


def test_grok_limits_empty() -> None:
    assert ai_usage._grok_limits({"config": {}}) == {}


def test_grok_credentials_path(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ULANZI_GROK_CREDENTIALS", str(tmp_path / "custom.json"))
    assert ai_usage._grok_credentials_path() == tmp_path / "custom.json"
    monkeypatch.delenv("ULANZI_GROK_CREDENTIALS")
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok-home"))
    assert ai_usage._grok_credentials_path() == tmp_path / "grok-home" / "auth.json"


def test_grok_access_token_refreshes_expired(monkeypatch, tmp_path) -> None:
    credential = {
        "https://auth.x.ai::client": {
            "key": "old-access",
            "refresh_token": "old-refresh",
            "oidc_client_id": "grok-client",
            "email": "grok@example.com",
            "expires_at": "2000-01-01T00:00:00Z",
        },
        "extra": {"keep": True},
    }
    written = []
    monkeypatch.setattr(
        ai_usage,
        "_refresh_token",
        lambda *_args: {
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
        },
    )
    monkeypatch.setattr(
        ai_usage,
        "_write_json_atomic",
        lambda _path, value, **_kwargs: written.append(value),
    )

    token = ai_usage._grok_access_token(tmp_path / "auth.json", credential, 5)

    assert token == "new-access"
    assert credential["https://auth.x.ai::client"]["refresh_token"] == "new-refresh"
    assert credential["extra"] == {"keep": True}
    assert written == [credential]


def test_fetch_xai(monkeypatch, tmp_path) -> None:
    path = tmp_path / "auth.json"
    path.write_text(
        json.dumps(
            {
                "https://auth.x.ai::client": {
                    "key": "grok-access",
                    "refresh_token": "grok-refresh",
                    "oidc_client_id": "grok-client",
                    "email": "grok@example.com",
                    "expires_at": "2099-01-01T00:00:00Z",
                }
            }
        )
    )
    monkeypatch.setenv("ULANZI_GROK_CREDENTIALS", str(path))
    monkeypatch.setattr(
        ai_usage,
        "_request_json_retry_unauthorized",
        lambda *_args, **_kwargs: {
            "config": {
                "creditUsagePercent": 24,
                "currentPeriod": {
                    "type": "USAGE_PERIOD_TYPE_WEEKLY",
                    "end": "2030-03-18T12:00:00Z",
                },
            }
        },
    )

    provider = ai_usage._fetch_xai(5)

    assert provider["accounts"][0]["email"] == "grok@example.com"
    assert provider["accounts"][0]["limits"]["weekly"]["remaining_percent"] == 76


def test_fetch_xai_missing_credentials(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ULANZI_GROK_CREDENTIALS", str(tmp_path / "missing.json"))
    provider = ai_usage._fetch_xai(5)
    assert "error" in provider


KIMI_USAGE = {
    "usages": {
        "limit_5h": {"used_ratio": 0.16, "reset_time": "2099-03-18T17:00:00Z"},
        "limit_month_total": {"used_ratio": 0.2, "reset_time": "2099-04-01T00:00:00Z"},
    },
    "limits": [
        {
            "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
            "detail": {
                "limit": "100",
                "used": "16",
                "remaining": "84",
                "resetTime": "2099-03-18T12:00:00.123456789Z",
            },
        },
        {
            "window": {"duration": 10, "timeUnit": "TIME_UNIT_DAY"},
            "detail": {"limit": 10, "used": 5, "reset_in": 3600},
        },
    ],
}


def test_kimi_code_limits() -> None:
    limits = ai_usage._kimi_code_limits(KIMI_USAGE)

    assert limits["five_hour"]["remaining_percent"] == 84
    assert limits["five_hour"]["resets_at"] == "2099-03-18T17:00:00+00:00"
    assert limits["monthly"]["remaining_percent"] == 80
    # The 300-minute windowed row matches five_hour but does not replace the plan quota.
    assert limits["window_864000s"]["remaining_percent"] == 50


def test_kimi_code_limits_drops_malformed_rows() -> None:
    assert ai_usage._kimi_code_limits({}) == {}
    assert (
        ai_usage._kimi_code_limits(
            {"usages": {"limit_5h": {"used_ratio": "x", "reset_time": "2030-01-01"}}}
        )
        == {}
    )
    assert ai_usage._kimi_code_limits({"usages": {"limit_5h": {"used_ratio": 0.4}}}) == {}
    assert ai_usage._kimi_code_limits({"limits": [{"detail": {"limit": 10, "used": 5}}]}) == {}
    assert (
        ai_usage._kimi_code_limits(
            {
                "limits": [
                    {
                        "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                        "detail": {"limit": "", "used": 5, "resetTime": "2030-01-01"},
                    }
                ]
            }
        )
        == {}
    )
    clamped = ai_usage._kimi_code_limits(
        {"usages": {"limit_month_total": {"used_ratio": 1.5, "reset_time": "2030-01-01"}}}
    )
    assert clamped["monthly"]["remaining_percent"] == 0
    window = ai_usage._kimi_code_limits(
        {
            "limits": [
                {
                    "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                    "detail": {"limit": "100", "remaining": "40", "resetTime": "2030-01-01"},
                }
            ]
        }
    )
    assert window["five_hour"]["remaining_percent"] == 40


def test_kimi_cli_credentials_path(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ULANZI_KIMI_CODE_CREDENTIALS", str(tmp_path / "custom.json"))
    assert ai_usage._kimi_cli_credentials_path() == tmp_path / "custom.json"
    monkeypatch.delenv("ULANZI_KIMI_CODE_CREDENTIALS")
    monkeypatch.setenv("KIMI_SHARE_DIR", str(tmp_path / "kimi"))
    assert (
        ai_usage._kimi_cli_credentials_path()
        == tmp_path / "kimi" / "credentials" / "kimi-code.json"
    )


def test_fetch_kimi_code_with_cli_credentials(monkeypatch, tmp_path) -> None:
    path = tmp_path / "kimi-code.json"
    path.write_text(
        json.dumps(
            {
                "access_token": "kimi-access",
                "refresh_token": "kimi-refresh",
                "expires_at": datetime.now(UTC).timestamp() + 3600,
            }
        )
    )
    monkeypatch.setenv("ULANZI_KIMI_CODE_CREDENTIALS", str(path))
    requested = []
    monkeypatch.setattr(
        ai_usage,
        "_request_json_retry_unauthorized",
        lambda url, token, *_args, **_kwargs: requested.append((url, token)) or KIMI_USAGE,
    )

    provider = ai_usage._fetch_kimi_code(5)

    assert requested == [("https://api.kimi.com/coding/v1/usages", "kimi-access")]
    limits = provider["accounts"][0]["limits"]
    assert limits["five_hour"]["remaining_percent"] == 84
    assert limits["monthly"]["remaining_percent"] == 80


def test_kimi_cli_refreshes_expired_token(monkeypatch, tmp_path) -> None:
    (tmp_path / "device_id").write_text("device-123")
    monkeypatch.setenv("KIMI_SHARE_DIR", str(tmp_path))
    credential = {
        "access_token": "old-access",
        "refresh_token": "old-refresh",
        "expires_at": 1,
        "expires_in": 3600,
        "preserved": True,
    }
    captured = {}

    def refresh(_url, _client_id, refresh_token, _timeout, *, extra_headers=None):
        captured["refresh_token"] = refresh_token
        captured["headers"] = extra_headers
        return {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600}

    written = []
    monkeypatch.setattr(ai_usage, "_refresh_token", refresh)
    monkeypatch.setattr(
        ai_usage, "_write_json_atomic", lambda _path, value, **_kwargs: written.append(value)
    )

    token = ai_usage._kimi_cli_access_token(
        tmp_path / "credentials" / "kimi-code.json", credential, 5
    )

    assert token == "new-access"
    assert captured["refresh_token"] == "old-refresh"
    assert captured["headers"]["X-Msh-Device-Id"] == "device-123"
    assert credential["refresh_token"] == "new-refresh"
    assert credential["preserved"] is True
    assert written == [credential]


def test_fetch_kimi_code_falls_back_to_pi(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ULANZI_KIMI_CODE_CREDENTIALS", str(tmp_path / "missing.json"))
    pi_auth = tmp_path / "pi-auth.json"
    pi_auth.write_text(
        json.dumps(
            {
                "kimi-coding": {
                    "type": "oauth",
                    "access": "pi-access",
                    "refresh": "pi-refresh",
                    "expires": int((datetime.now(UTC).timestamp() + 3600) * 1000),
                }
            }
        )
    )
    monkeypatch.setenv("ULANZI_PI_AUTH", str(pi_auth))
    requested = []
    monkeypatch.setattr(
        ai_usage,
        "_request_json_retry_unauthorized",
        lambda url, token, *_args, **_kwargs: requested.append((url, token)) or KIMI_USAGE,
    )

    provider = ai_usage._fetch_kimi_code(5)

    assert requested == [("https://api.kimi.com/coding/v1/usages", "pi-access")]
    assert provider["accounts"][0]["limits"]["five_hour"]["remaining_percent"] == 84


def test_kimi_pi_access_token_preserves_other_entries(monkeypatch, tmp_path) -> None:
    xai_entry = {"type": "oauth", "access": "keep-xai", "refresh": "keep-xai-refresh"}
    credential = {
        "kimi-coding": {
            "type": "oauth",
            "access": "old-access",
            "refresh": "old-refresh",
            "expires": 1,
        },
        "xai": xai_entry,
    }
    monkeypatch.setattr(
        ai_usage,
        "_refresh_token",
        lambda *_args, **_kwargs: {
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
        },
    )
    written = []
    monkeypatch.setattr(
        ai_usage, "_write_json_atomic", lambda _path, value, **_kwargs: written.append(value)
    )

    token = ai_usage._kimi_pi_access_token(tmp_path / "auth.json", credential, 5)

    assert token == "new-access"
    assert credential["kimi-coding"]["refresh"] == "new-refresh"
    assert credential["kimi-coding"]["expires"] > datetime.now(UTC).timestamp() * 1000
    assert credential["xai"] == xai_entry
    assert written == [credential]


def test_fetch_kimi_code_falls_back_to_opencode_api_key(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ULANZI_KIMI_CODE_CREDENTIALS", str(tmp_path / "missing.json"))
    monkeypatch.setenv("ULANZI_PI_AUTH", str(tmp_path / "missing-pi.json"))
    auth_dir = tmp_path / "opencode"
    auth_dir.mkdir()
    (auth_dir / "auth.json").write_text(
        json.dumps({"kimi-code-plan-cn": {"type": "api", "key": "cn-key"}})
    )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    requested = []
    monkeypatch.setattr(
        ai_usage,
        "_request_json",
        lambda url, token, _timeout, **_kwargs: requested.append((url, token)) or KIMI_USAGE,
    )

    provider = ai_usage._fetch_kimi_code(5)

    assert requested == [("https://api.kimi.com/coding/v1/usages", "cn-key")]
    assert provider["accounts"][0]["limits"]["monthly"]["remaining_percent"] == 80


def test_fetch_kimi_code_global_api_key_uses_global_base_url(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ULANZI_KIMI_CODE_CREDENTIALS", str(tmp_path / "missing.json"))
    monkeypatch.setenv("ULANZI_PI_AUTH", str(tmp_path / "missing-pi.json"))
    auth_dir = tmp_path / "opencode"
    auth_dir.mkdir()
    (auth_dir / "auth.json").write_text(
        json.dumps({"kimi-code-plan-global": {"type": "api", "key": "global-key"}})
    )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    requested = []
    monkeypatch.setattr(
        ai_usage,
        "_request_json",
        lambda url, token, _timeout, **_kwargs: requested.append((url, token)) or KIMI_USAGE,
    )

    provider = ai_usage._fetch_kimi_code(5)

    assert requested == [("https://api.kimi.ai/coding/v1/usages", "global-key")]
    assert "accounts" in provider


def test_fetch_kimi_code_missing_credentials(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ULANZI_KIMI_CODE_CREDENTIALS", str(tmp_path / "missing.json"))
    monkeypatch.setenv("ULANZI_PI_AUTH", str(tmp_path / "missing-pi.json"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))

    provider = ai_usage._fetch_kimi_code(5)

    assert provider["error"].startswith("auth missing")


def test_fetch_kimi_code_requires_usage_windows(monkeypatch, tmp_path) -> None:
    path = tmp_path / "kimi-code.json"
    path.write_text(json.dumps({"access_token": "kimi-access", "expires_at": 0}))
    monkeypatch.setenv("ULANZI_KIMI_CODE_CREDENTIALS", str(path))
    monkeypatch.setattr(ai_usage, "_request_json_retry_unauthorized", lambda *_a, **_kw: {})

    provider = ai_usage._fetch_kimi_code(5)

    assert provider == {
        "error": "request failed: kimi code usage response has no recognized windows"
    }


def test_codex_refreshes_expired_token(monkeypatch, tmp_path) -> None:
    payload = base64.urlsafe_b64encode(b'{"exp":1}').rstrip(b"=").decode()
    credential = {
        "tokens": {
            "access_token": f"header.{payload}.signature",
            "refresh_token": "old-refresh",
            "id_token": "old-id",
        }
    }
    monkeypatch.setattr(
        ai_usage,
        "_refresh_token",
        lambda *_args: {
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "id_token": "new-id",
        },
    )
    monkeypatch.setattr(ai_usage, "_write_json_atomic", lambda *_args, **_kwargs: None)

    token = ai_usage._codex_access_token(tmp_path / "auth.json", credential, 5)

    assert token == "new-access"
    assert credential["tokens"]["refresh_token"] == "new-refresh"
    assert credential["tokens"]["id_token"] == "new-id"


def test_codex_resets() -> None:
    usage = {"rate_limit_reset_credits": {"available_count": 2}}
    assert ai_usage._codex_resets(usage) == {"count": 2, "expiries": []}
    details = {
        "credits": [
            {"status": "redeemed", "expires_at": "2030-03-18T00:00:00Z"},
            {"status": "available", "expires_at": "2030-03-25T00:00:00Z"},
            {"status": "available", "expires_at": "2030-03-21T00:00:00Z"},
            {"status": "available", "expires_at": "bad"},
        ]
    }
    assert ai_usage._codex_resets(usage, details) == {
        "count": 2,
        "expiries": ["2030-03-21T00:00:00+00:00", "2030-03-25T00:00:00+00:00"],
    }
    for value in ({"available_count": -1}, {"available_count": "2"}, None, "nope"):
        assert ai_usage._codex_resets({"rate_limit_reset_credits": value}) == {
            "count": 0,
            "expiries": [],
        }


def _codex_auth(tmp_path: Path) -> None:
    exp = int(datetime.now(UTC).timestamp()) + 3600
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).rstrip(b"=").decode()
    id_payload = (
        base64.urlsafe_b64encode(json.dumps({"email": "me@example.com"}).encode())
        .rstrip(b"=")
        .decode()
    )
    config_dir = tmp_path / ".codex"
    config_dir.mkdir()
    (config_dir / "auth.json").write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": f"header.{payload}.signature",
                    "id_token": f"header.{id_payload}.signature",
                    "refresh_token": "codex-refresh",
                }
            }
        )
    )


_CODEX_USAGE = {
    "rate_limit": {
        "primary_window": {
            "used_percent": 3,
            "reset_at": 1893456000,
            "limit_window_seconds": 18000,
        },
        "secondary_window": {
            "used_percent": 57,
            "reset_at": 1894051200,
            "limit_window_seconds": 604800,
        },
    },
    "rate_limit_reset_credits": {"available_count": 1},
}


def test_fetch_codex_reset_credits(monkeypatch, tmp_path) -> None:
    _codex_auth(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    urls = []

    def fake_request(url, _token, _timeout, _refresh, *, extra_headers=None):
        urls.append(url)
        if url.endswith("/rate-limit-reset-credits"):
            return {
                "credits": [
                    {
                        "id": "secret-credit",
                        "status": "available",
                        "expires_at": "2099-03-21T00:00:00Z",
                    }
                ]
            }
        return _CODEX_USAGE

    monkeypatch.setattr(ai_usage, "_request_json_retry_unauthorized", fake_request)

    provider = ai_usage._fetch_codex(5)

    assert urls == [
        ai_usage._CODEX_USAGE_URL,
        "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits",
    ]
    account = provider["accounts"][0]
    assert account["reset_credits"] == 1
    assert account["reset_expiries"] == ["2099-03-21T00:00:00+00:00"]
    assert "secret-credit" not in json.dumps(provider)


def test_fetch_codex_keeps_reset_count_when_credit_fetch_fails(monkeypatch, tmp_path) -> None:
    _codex_auth(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    def fake_request(url, *_args, **_kwargs):
        if url.endswith("/rate-limit-reset-credits"):
            raise RuntimeError("HTTP 500")
        return _CODEX_USAGE

    monkeypatch.setattr(ai_usage, "_request_json_retry_unauthorized", fake_request)

    account = ai_usage._fetch_codex(5)["accounts"][0]
    assert account["reset_credits"] == 1
    assert account["reset_expiries"] == []


def test_fetch_codex_skips_reset_credits_when_none_banked(monkeypatch, tmp_path) -> None:
    _codex_auth(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    urls = []

    def fake_request(url, *_args, **_kwargs):
        urls.append(url)
        return {"rate_limit": _CODEX_USAGE["rate_limit"]}

    monkeypatch.setattr(ai_usage, "_request_json_retry_unauthorized", fake_request)

    account = ai_usage._fetch_codex(5)["accounts"][0]
    assert account["reset_credits"] == 0
    assert account["reset_expiries"] == []
    assert not any(url.endswith("/rate-limit-reset-credits") for url in urls)


def test_request_refreshes_and_retries_once_after_401(monkeypatch) -> None:
    requested_tokens = []
    refreshed = []

    def request(_url, token, _timeout, **_kwargs):
        requested_tokens.append(token)
        if len(requested_tokens) == 1:
            raise ai_usage._HTTPStatusError(401, "HTTP 401")
        return {"ok": True}

    monkeypatch.setattr(ai_usage, "_request_json", request)

    result = ai_usage._request_json_retry_unauthorized(
        "https://example.test/usage",
        "old-access",
        5,
        lambda: refreshed.append(True) or "new-access",
    )

    assert result == {"ok": True}
    assert requested_tokens == ["old-access", "new-access"]
    assert refreshed == [True]


def test_request_does_not_refresh_or_retry_non_401(monkeypatch) -> None:
    refreshed = []

    def request(*_args, **_kwargs):
        raise ai_usage._HTTPStatusError(403, "HTTP 403")

    monkeypatch.setattr(ai_usage, "_request_json", request)

    with pytest.raises(ai_usage._HTTPStatusError, match="HTTP 403"):
        ai_usage._request_json_retry_unauthorized(
            "https://example.test/usage",
            "old-access",
            5,
            lambda: refreshed.append(True) or "new-access",
        )

    assert refreshed == []


def test_request_surfaces_second_401_without_another_refresh(monkeypatch) -> None:
    attempts = []
    refreshed = []

    def request(_url, token, _timeout, **_kwargs):
        attempts.append(token)
        raise ai_usage._HTTPStatusError(401, "HTTP 401")

    monkeypatch.setattr(ai_usage, "_request_json", request)

    with pytest.raises(ai_usage._HTTPStatusError, match="HTTP 401"):
        ai_usage._request_json_retry_unauthorized(
            "https://example.test/usage",
            "old-access",
            5,
            lambda: refreshed.append(True) or "new-access",
        )

    assert attempts == ["old-access", "new-access"]
    assert refreshed == [True]


def test_rate_limited_result_is_detected() -> None:
    data = {"providers": {"claude": {"error": "request failed: rate limited: HTTP 429"}}}
    assert ai_usage.result_rate_limited(data) is True


async def test_fetch_usage_timeout(monkeypatch) -> None:
    async def immediate(func, *args):
        return func(*args)

    def timed_out(_timeout: float) -> dict:
        raise TimeoutError

    monkeypatch.setattr(ai_usage.asyncio, "to_thread", immediate)
    monkeypatch.setattr(ai_usage, "_fetch_claude", timed_out)
    monkeypatch.setattr(ai_usage, "_fetch_codex", timed_out)
    monkeypatch.setattr(ai_usage, "_fetch_opencode_go", timed_out)
    monkeypatch.setattr(ai_usage, "_fetch_moonshot", timed_out)
    monkeypatch.setattr(ai_usage, "_fetch_xai", timed_out)
    monkeypatch.setattr(ai_usage, "_fetch_kimi_code", timed_out)
    monkeypatch.setattr(ai_usage, "_fetch_agy", timed_out)
    monkeypatch.setattr(ai_usage, "_fetch_radius", timed_out)
    result = await ai_usage.fetch_usage(timeout=0.1)
    assert result.status is FetchStatus.TIMEOUT
    assert result.data is None


async def test_fetch_usage_keeps_other_providers_when_one_times_out(monkeypatch) -> None:
    async def immediate(func, *args):
        return func(*args)

    def timed_out(_timeout: float) -> dict:
        raise TimeoutError

    monkeypatch.setattr(ai_usage.asyncio, "to_thread", immediate)
    monkeypatch.setattr(ai_usage, "_fetch_claude", lambda _timeout: PROVIDERS["claude"])
    monkeypatch.setattr(ai_usage, "_fetch_codex", timed_out)
    monkeypatch.setattr(ai_usage, "_fetch_opencode_go", lambda _timeout: PROVIDERS["opencode-go"])
    monkeypatch.setattr(ai_usage, "_fetch_moonshot", lambda _timeout: PROVIDERS["moonshot"])
    monkeypatch.setattr(ai_usage, "_fetch_xai", lambda _timeout: PROVIDERS["xai"])
    monkeypatch.setattr(ai_usage, "_fetch_kimi_code", lambda _timeout: PROVIDERS["kimi-code"])
    monkeypatch.setattr(ai_usage, "_fetch_agy", lambda _timeout: PROVIDERS["claude"])
    monkeypatch.setattr(ai_usage, "_fetch_radius", lambda _timeout: PROVIDERS["moonshot"])

    result = await ai_usage.fetch_usage(timeout=0.1)

    assert result.status is FetchStatus.ERROR
    providers = result.data["providers"]
    assert providers["claude"] == PROVIDERS["claude"]
    assert providers["codex"]["error"].startswith("timeout:")
    assert ai_usage.resolve_timeout(providers, "claude", "") is False
    assert ai_usage.resolve_timeout(providers, "codex", "") is True


def test_deadline_budget_expires_across_sequential_requests(monkeypatch) -> None:
    monkeypatch.setattr(ai_usage.time, "monotonic", lambda: 100.0)
    token = ai_usage._deadline.set(101.0)
    try:
        assert ai_usage._remaining(20) == 1.0
        assert ai_usage._remaining(20, cap=5.0) == 1.0
        monkeypatch.setattr(ai_usage.time, "monotonic", lambda: 102.0)
        with pytest.raises(RuntimeError, match="timed out"):
            ai_usage._remaining(20)
    finally:
        ai_usage._deadline.reset(token)


async def test_usage_fetcher_keeps_cached_usage_when_fetch_times_out(monkeypatch) -> None:
    cached = ai_usage.UsageFetchResult(FetchStatus.OK, {"providers": PROVIDERS})

    async def fake_fetch(timeout: float = 20.0, **_kwargs) -> ai_usage.UsageFetchResult:
        return ai_usage.UsageFetchResult(FetchStatus.TIMEOUT)

    monkeypatch.setattr(ai_usage, "fetch_usage", fake_fetch)
    monkeypatch.setattr(ai_usage, "RETRY_BACKOFF_SECONDS", (3600,))
    fetcher = UsageFetcher()
    fetcher._result = cached

    fetcher.refresh()
    await fetcher._task

    assert fetcher.get() == cached
    assert fetcher._retry_task is not None
    fetcher._cancel_retry()
    await asyncio.sleep(0)


async def test_usage_fetcher_retries_transient_failure_with_auth_error(monkeypatch) -> None:
    async def fake_fetch(timeout: float = 20.0, **_kwargs) -> ai_usage.UsageFetchResult:
        return ai_usage.UsageFetchResult(
            FetchStatus.ERROR,
            {
                "providers": {
                    "claude": {"error": "auth missing: claude token not found"},
                    "radius": {"error": "timeout: timed out after 20s"},
                }
            },
        )

    monkeypatch.setattr(ai_usage, "fetch_usage", fake_fetch)
    monkeypatch.setattr(ai_usage, "RETRY_BACKOFF_SECONDS", (3600,))
    fetcher = UsageFetcher()

    fetcher.refresh()
    await fetcher._task

    assert fetcher._retry_task is not None
    fetcher._cancel_retry()
    await asyncio.sleep(0)


async def test_usage_fetcher_refreshes_in_background(monkeypatch) -> None:
    calls = 0

    async def fake_fetch(timeout: float = 20.0, **_kwargs) -> ai_usage.UsageFetchResult:
        nonlocal calls
        calls += 1
        return ai_usage.UsageFetchResult(FetchStatus.OK, {"providers": PROVIDERS})

    monkeypatch.setattr(ai_usage, "fetch_usage", fake_fetch)

    updates = 0

    async def on_update() -> None:
        nonlocal updates
        updates += 1

    fetcher = UsageFetcher()
    fetcher.set_on_update(on_update)
    assert fetcher.get() is None

    fetcher.refresh()
    assert fetcher._task is not None
    await fetcher._task
    assert fetcher.get() is not None
    assert updates == 1

    fetcher.refresh()
    assert calls == 1

    fetcher.refresh(force=True)
    assert calls == 1

    assert fetcher._fetched_at is not None
    fetcher._fetched_at -= ai_usage.MANUAL_REFRESH_THROTTLE_SECONDS
    fetcher.refresh(force=True)
    assert fetcher._task is not None
    await fetcher._task
    assert calls == 2


async def test_usage_refresh_waiters_share_fetch_and_cancellation(monkeypatch) -> None:
    release = asyncio.Event()
    started = asyncio.Event()
    calls = 0
    result = ai_usage.UsageFetchResult(FetchStatus.OK, {"providers": PROVIDERS})

    async def fetch(**_kwargs):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return result

    monkeypatch.setattr(ai_usage, "fetch_usage", fetch)
    fetcher = UsageFetcher()
    first = asyncio.create_task(fetcher.refresh_and_wait())
    await started.wait()
    second = asyncio.create_task(fetcher.refresh_and_wait())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert fetcher._task is not None and not fetcher._task.done()
    release.set()
    assert await second == result
    assert calls == 1


async def test_usage_refresh_wait_replaces_pending_retry(monkeypatch) -> None:
    fetcher = UsageFetcher()
    fetcher._retry_task = asyncio.create_task(asyncio.sleep(3600))
    retry = fetcher._retry_task

    async def fetch(**_kwargs):
        return ai_usage.UsageFetchResult(FetchStatus.OK, {"providers": PROVIDERS})

    monkeypatch.setattr(ai_usage, "fetch_usage", fetch)
    result = await fetcher.refresh_and_wait()
    assert result.status is FetchStatus.OK
    assert retry.cancelled()
    assert fetcher._retry_task is None


async def test_usage_fetcher_retries_after_failure(monkeypatch) -> None:
    calls = 0

    async def fake_fetch(timeout: float = 20.0, **_kwargs) -> ai_usage.UsageFetchResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            return ai_usage.UsageFetchResult(FetchStatus.ERROR)
        return ai_usage.UsageFetchResult(FetchStatus.OK, {"providers": PROVIDERS})

    monkeypatch.setattr(ai_usage, "fetch_usage", fake_fetch)
    monkeypatch.setattr(ai_usage, "RETRY_BACKOFF_SECONDS", (0,))

    fetcher = UsageFetcher()
    fetcher.refresh()
    await fetcher._task
    assert fetcher.get().status is FetchStatus.ERROR
    assert fetcher._retry_task is not None

    retry_task = fetcher._retry_task
    await retry_task
    assert fetcher.get().status is FetchStatus.OK
    assert calls == 2


async def test_usage_fetcher_does_not_retry_auth_error(monkeypatch) -> None:
    async def fake_fetch(timeout: float = 20.0, **_kwargs) -> ai_usage.UsageFetchResult:
        return ai_usage.UsageFetchResult(
            FetchStatus.ERROR,
            {
                "providers": {
                    "claude": {
                        "error": "auth missing: claude token not found — run `claude /login` to authenticate"
                    }
                }
            },
        )

    monkeypatch.setattr(ai_usage, "fetch_usage", fake_fetch)
    monkeypatch.setattr(ai_usage, "RETRY_BACKOFF_SECONDS", (0,))

    fetcher = UsageFetcher()
    fetcher.refresh()
    await fetcher._task
    assert fetcher.get().status is FetchStatus.ERROR
    assert fetcher._retry_task is None


async def test_usage_fetcher_does_not_retry_rate_limit(monkeypatch) -> None:
    async def fake_fetch(timeout: float = 20.0, **_kwargs) -> ai_usage.UsageFetchResult:
        return ai_usage.UsageFetchResult(
            FetchStatus.ERROR,
            {"providers": {"claude": {"error": "request failed: rate limited: HTTP 429"}}},
        )

    monkeypatch.setattr(ai_usage, "fetch_usage", fake_fetch)
    monkeypatch.setattr(ai_usage, "RETRY_BACKOFF_SECONDS", (0,))

    fetcher = UsageFetcher()
    fetcher.refresh()
    await fetcher._task
    assert fetcher.get().status is FetchStatus.ERROR
    assert fetcher._retry_task is None


def test_proxy_only_handler_refuses_direct_connection(monkeypatch) -> None:
    import http.client

    handler = ai_usage._ProxyOnlyHTTPSHandler("127.0.0.1:7890")

    class Boom:
        debuglevel = 0

        def __init__(self, *args, **kwargs):
            pytest.fail(f"direct connection attempted: {args}")

    monkeypatch.setattr(http.client, "HTTPSConnection", Boom)
    request = ai_usage.Request("https://api.anthropic.com/api/oauth/usage")
    with pytest.raises(ai_usage.URLError, match="direct connection"):
        handler.https_open(request)


def _block_sockets(monkeypatch):
    import socket

    dials: list[tuple] = []

    def record(address, timeout=None, source_address=None):
        dials.append(address)
        raise OSError("proxy down")

    monkeypatch.setattr(socket, "create_connection", record)
    return dials


def test_configured_proxy_dials_proxy_not_origin_when_proxy_is_down(monkeypatch) -> None:
    import http.client

    dials = _block_sockets(monkeypatch)
    tunnels: list[tuple[str, dict]] = []
    original_set_tunnel = http.client.HTTPSConnection.set_tunnel

    def recording_set_tunnel(self, host, port=None, headers=None):
        tunnels.append((host, dict(headers or {})))
        return original_set_tunnel(self, host, port, headers)

    monkeypatch.setattr(http.client.HTTPSConnection, "set_tunnel", recording_set_tunnel)
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("https_proxy", "http://env-proxy.example:9999")
    monkeypatch.setenv("http_proxy", "http://env-proxy.example:9999")

    token = ai_usage._http_proxy.set("http://user:p%40ss@127.0.0.1:7890")
    try:
        with pytest.raises(RuntimeError, match="proxy down"):
            ai_usage._request_json("https://api.anthropic.com/api/oauth/usage", "tok", 5)
        with pytest.raises(RuntimeError, match="proxy down"):
            ai_usage._post_form_json(
                "https://auth.openai.com/oauth/token",
                {"grant_type": "refresh_token"},
                5,
            )
    finally:
        ai_usage._http_proxy.reset(token)

    assert dials == [("127.0.0.1", 7890), ("127.0.0.1", 7890)]
    assert [host for host, _headers in tunnels] == ["api.anthropic.com", "auth.openai.com"]
    auth = base64.b64encode(b"user:p@ss").decode("ascii")
    assert tunnels[0][1]["Proxy-Authorization"] == f"Basic {auth}"
    assert tunnels[1][1]["Proxy-Authorization"] == f"Basic {auth}"


def test_configured_proxy_redirect_does_not_dial_origin(monkeypatch) -> None:
    import socket
    import urllib.request
    from email.message import Message

    class FakeResponse(io.BytesIO):
        def __init__(self, status: int, body: bytes, location: str | None = None) -> None:
            super().__init__(body)
            self.status = status
            self.code = status
            self.reason = "OK" if status == 200 else "Found"
            self.msg = self.reason
            self.headers = Message()
            if location:
                self.headers["Location"] = location

        def info(self):
            return self.headers

    seen: list[tuple[str, str | None]] = []

    def fake_do_open(self, http_class, req, **kwargs):
        seen.append((req.host, req._tunnel_host))
        if req._tunnel_host == "api.anthropic.com":
            return FakeResponse(302, b"", location="https://api.example.test/v1/usage")
        return FakeResponse(200, b'{"ok": true}')

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", fake_do_open)
    monkeypatch.setattr(
        socket, "create_connection", lambda *args, **kwargs: pytest.fail(f"direct socket {args}")
    )
    monkeypatch.setenv("no_proxy", "*")
    token = ai_usage._http_proxy.set("http://127.0.0.1:7890")
    try:
        assert ai_usage._request_json("https://api.anthropic.com/api/oauth/usage", "tok", 5) == {
            "ok": True
        }
    finally:
        ai_usage._http_proxy.reset(token)
    assert seen == [
        ("127.0.0.1:7890", "api.anthropic.com"),
        ("127.0.0.1:7890", "api.example.test"),
    ]


def test_unusable_proxy_does_not_dial_origin(monkeypatch) -> None:
    dials = _block_sockets(monkeypatch)
    token = ai_usage._http_proxy.set("http://127.0.0.1:78901")
    try:
        with pytest.raises(RuntimeError, match="invalid port"):
            ai_usage._request_json("https://api.anthropic.com/api/oauth/usage", "tok", 1)
    finally:
        ai_usage._http_proxy.reset(token)
    assert dials == []


def test_unconfigured_proxy_connects_directly(monkeypatch) -> None:
    dials = _block_sockets(monkeypatch)
    for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(RuntimeError, match="proxy down"):
        ai_usage._request_json("https://api.anthropic.com/api/oauth/usage", "tok", 1)
    assert dials == [("api.anthropic.com", 443)]


async def test_fetch_usage_propagates_proxy_to_workers() -> None:
    seen: list[str] = []

    def capture(_timeout: float) -> dict:
        seen.append(ai_usage._http_proxy.get())
        return {"accounts": []}

    original = {
        name: getattr(ai_usage, name)
        for name in (
            "_fetch_claude",
            "_fetch_codex",
            "_fetch_opencode_go",
            "_fetch_moonshot",
            "_fetch_xai",
            "_fetch_kimi_code",
            "_fetch_agy",
            "_fetch_radius",
        )
    }
    for name in original:
        setattr(ai_usage, name, capture)
    try:
        await ai_usage.fetch_usage(proxy="http://127.0.0.1:7890")
    finally:
        for name, func in original.items():
            setattr(ai_usage, name, func)
    assert seen == ["http://127.0.0.1:7890"] * 8
    assert ai_usage._http_proxy.get() == ""


async def test_usage_fetcher_passes_configured_proxy(monkeypatch) -> None:
    seen: list[str] = []

    async def fake_fetch(timeout: float = 20.0, *, proxy: str = "") -> ai_usage.UsageFetchResult:
        seen.append(proxy)
        return ai_usage.UsageFetchResult(FetchStatus.OK, {"providers": PROVIDERS})

    monkeypatch.setattr(ai_usage, "fetch_usage", fake_fetch)
    fetcher = UsageFetcher(http_proxy="http://127.0.0.1:7890")
    fetcher.refresh()
    await fetcher._task
    fetcher.set_http_proxy("http://127.0.0.1:8080")
    fetcher._fetched_at = None
    fetcher.refresh()
    await fetcher._task
    assert seen == ["http://127.0.0.1:7890", "http://127.0.0.1:8080"]
