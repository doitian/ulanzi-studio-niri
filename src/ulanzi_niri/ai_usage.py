"""Fetch and render Claude, Codex, OpenCode Go, Kimi Code, xAI, and Moonshot usage for D200X buttons.

Provider credentials are read from the files maintained by their CLIs. Usage
is fetched from each provider without an additional command-line program.
When ``http_proxy`` is configured, those requests are sent only through that
HTTP proxy and never directly to the provider, including when the proxy is
down. Moonshot (Kimi API) is pay-as-you-go, so instead of a rate-limit window
it reports the remaining account balance.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Awaitable, Callable
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from functools import partial
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import (
    BaseHandler,
    HTTPHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
    urlopen,
)

from PIL import Image, ImageDraw

from . import host
from .config import UsageWidget, split_http_proxy
from .icons import LABEL_BOTTOM_PADDING, _load_icon_image, resolve_icon_path
from .icons import _font as load_font
from .protocol.ulanzi_d200x import STD_ICON

log = logging.getLogger(__name__)

USAGE_REFRESH_SECONDS = 30 * 60
MANUAL_REFRESH_THROTTLE_SECONDS = 90

RETRY_BACKOFF_SECONDS = (300, 600, 1800)

WIDGET_SIZE = STD_ICON  # (196, 196)


@dataclass
class UsageLimit:
    remaining_percent: float | None
    resets_at: str
    reset_after_seconds: float
    remaining_amount: float | None = None  # pay-as-you-go balance (Moonshot)
    currency: str = ""
    # Banked limit resets (Claude and Codex) with their known expiries, earliest first.
    reset_credits: int = 0
    reset_expiries: tuple[str, ...] = ()


class FetchStatus(Enum):
    OK = "ok"
    TIMEOUT = "timeout"
    ERROR = "error"


@dataclass
class UsageFetchResult:
    status: FetchStatus
    data: dict | None = None


USAGE_TTL_SECONDS = USAGE_REFRESH_SECONDS

_CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage?cedar_ember=1"
_CLAUDE_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
_CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
_CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
_CODEX_RESET_CREDITS_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"
_CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
_CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
_OPENCODE_GO_USAGE_URL = "https://opencode.ai/zen/go/v1/usage"
_OPENCODE_GO_CONSOLE_USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
_OPENCODE_CONSOLE_URL = "https://opencode.ai/console"
_OPENCODE_CLIENT_ID = "opencode-cli"
_MOONSHOT_BALANCE_URL_AI = "https://api.moonshot.ai/v1/users/me/balance"
_MOONSHOT_BALANCE_URL_CN = "https://api.moonshot.cn/v1/users/me/balance"
_XAI_USAGE_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
_XAI_TOKEN_URL = "https://auth.x.ai/oauth2/token"
_KIMI_CODE_TOKEN_URL = "https://auth.kimi.com/api/oauth/token"
_KIMI_CODE_CLIENT_ID = "17e5f671-d194-4dfb-9706-5516cb48c098"
_KIMI_CODE_BASE_URL = "https://api.kimi.com/coding/v1"
_KIMI_CODE_GLOBAL_BASE_URL = "https://api.kimi.ai/coding/v1"
_KIMI_USAGE_KEYS = {"limit_5h": "five_hour", "limit_month_total": "monthly"}
# (green, yellow) minimum available balance; below yellow the widget turns red
_MOONSHOT_BALANCE_THRESHOLDS = {"USD": (12.0, 6.0), "CNY": (70.0, 36.0)}
_CURRENCY_SYMBOLS = {"USD": "$", "CNY": "¥"}
_RADIUS_GATEWAY = "https://radius.pi.dev"
_REFRESH_SKEW_SECONDS = 30


class _HTTPStatusError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


# Set for the duration of a fetch so worker threads use the same proxy.
_http_proxy: ContextVar[str] = ContextVar("ai_usage_http_proxy", default="")
# Deadline shared by all sequential requests of one provider.
_deadline: ContextVar[float | None] = ContextVar("ai_usage_deadline", default=None)


def _remaining(timeout: float, cap: float | None = None) -> float:
    deadline = _deadline.get()
    if deadline is not None:
        left = deadline - time.monotonic()
        if left <= 0:
            raise RuntimeError("usage request timed out")
        timeout = min(timeout, left)
    return timeout if cap is None else min(timeout, cap)


class _ForcedProxyHandler(BaseHandler):
    """Apply the configured proxy and never honor ``NO_PROXY``.

    urllib's ``ProxyHandler`` returns without calling ``set_proxy`` when
    ``proxy_bypass`` matches, and the HTTP handler then connects to the origin.
    A configured usage proxy must not do that, even if the proxy is down.
    """

    handler_order = 100

    def __init__(self, scheme: str, hostport: str, user: str | None, password: str | None) -> None:
        self._scheme = scheme
        self._hostport = hostport
        self._user = user
        self._password = password

    def _force(self, req: Request) -> None:
        if self._user is not None:
            token = base64.b64encode(f"{self._user}:{self._password or ''}".encode()).decode(
                "ascii"
            )
            req.add_header("Proxy-authorization", f"Basic {token}")
        req.set_proxy(self._hostport, self._scheme)
        return None

    def http_open(self, req: Request) -> None:
        return self._force(req)

    def https_open(self, req: Request) -> None:
        return self._force(req)


class _ProxyOnlyHTTPHandler(HTTPHandler):
    """Connect only to the configured proxy."""

    def __init__(self, proxy_host: str) -> None:
        super().__init__()
        self._proxy_host = proxy_host

    def http_open(self, req: Request):  # type: ignore[no-untyped-def]
        if req.host != self._proxy_host or not req.has_proxy():
            raise URLError("refusing direct connection while http_proxy is configured")
        return super().http_open(req)


class _ProxyOnlyHTTPSHandler(HTTPSHandler):
    """Connect only to the configured proxy."""

    def __init__(self, proxy_host: str) -> None:
        super().__init__()
        self._proxy_host = proxy_host

    def https_open(self, req: Request):  # type: ignore[no-untyped-def]
        # HTTPS via an HTTP proxy keeps the origin in ``_tunnel_host`` and the
        # TCP destination in ``host``. A missing tunnel would dial the API.
        if req.host != self._proxy_host or not getattr(req, "_tunnel_host", None):
            raise URLError("refusing direct connection while http_proxy is configured")
        return super().https_open(req)


def _proxy_opener(proxy: str):
    try:
        scheme, user, password, hostport = split_http_proxy(proxy)
    except ValueError as exc:
        # Fail closed: an unusable proxy must not fall through to a direct dial.
        raise URLError(f"unusable http_proxy {proxy!r}: {exc}") from exc
    # Empty ProxyHandler replaces the default env-proxy handler so NO_PROXY
    # and https_proxy cannot add a direct path.
    return build_opener(
        ProxyHandler({}),
        _ForcedProxyHandler(scheme, hostport, user, password),
        _ProxyOnlyHTTPHandler(hostport),
        _ProxyOnlyHTTPSHandler(hostport),
    )


def _urlopen(request: Request, timeout: float):
    proxy = _http_proxy.get()
    if not proxy:
        return urlopen(request, timeout=timeout)  # noqa: S310
    return _proxy_opener(proxy).open(request, timeout=timeout)


class UsageFetcher:
    """Serve cached provider usage and refresh it in the background.

    ``get()`` returns the last known result immediately and never blocks;
    ``refresh()`` starts a background fetch only when the cache is older than
    ``ttl`` and no fetch is already in flight. Forced refreshes use a shorter
    90-second throttle window. A finished fetch invokes ``on_update`` so
    callers can repaint with fresh data.

    Failed fetches are retried with a capped exponential backoff
    (``RETRY_BACKOFF_SECONDS``) instead of waiting for the next external
    refresh, so a transient failure recovers on its own. Auth failures (e.g. an
    expired Claude token needing ``claude /login``) are cached as-is and never
    retried in the background after the request's one refresh-token attempt —
    the renderer surfaces them as ``401``.

    With ``http_proxy`` set, provider requests are sent only through that HTTP
    proxy. A down proxy fails the fetch (cached data is kept) and is retried
    on the same backoff; the request is not sent directly to the API server.
    """

    def __init__(self, *, ttl: float = USAGE_TTL_SECONDS, http_proxy: str = "") -> None:
        self._ttl = ttl
        self._http_proxy = http_proxy
        self._result: UsageFetchResult | None = None
        self._fetched_at: float | None = None
        self._task: asyncio.Task | None = None
        self._retry_task: asyncio.Task | None = None
        self._retry_attempt = 0
        self._on_update: Callable[[], Awaitable[None]] | None = None

    def set_on_update(self, callback: Callable[[], Awaitable[None]]) -> None:
        self._on_update = callback

    def set_http_proxy(self, http_proxy: str) -> None:
        self._http_proxy = http_proxy

    def get(self) -> UsageFetchResult | None:
        return self._result

    def refresh(self, *, force: bool = False) -> None:
        if self._task is not None and not self._task.done():
            return
        if self._fetched_at is not None:
            age = asyncio.get_running_loop().time() - self._fetched_at
            minimum_age = MANUAL_REFRESH_THROTTLE_SECONDS if force else self._ttl
            if age < minimum_age:
                log.debug(
                    "usage refresh throttled: manual=%s age=%.1fs minimum=%.1fs",
                    force,
                    age,
                    minimum_age,
                )
                return
        self._task = asyncio.create_task(self._run())

    async def refresh_and_wait(self) -> UsageFetchResult | None:
        """Fetch fresh usage, joining an in-flight fetch and bypassing the cache throttle."""
        if self._task is None or self._task.done():
            if self._retry_task is not None:
                self._retry_task.cancel()
                self._retry_task = None
            self._task = asyncio.create_task(self._run())
        # A disconnected or cancelled caller must not cancel the daemon's refresh.
        await asyncio.shield(self._task)
        return self._result

    async def _run(self) -> None:
        result = await fetch_usage(proxy=self._http_proxy)
        if result.status is FetchStatus.TIMEOUT and result.data is None and self._result is not None:
            log.warning("usage fetch timed out; keeping cached usage")
        else:
            self._result = result
        self._fetched_at = asyncio.get_running_loop().time()
        log.debug("usage fetch complete: status=%s", result.status)
        await self._notify()
        if result.status is FetchStatus.OK or not result_retryable(result.data):
            self._retry_attempt = 0
            self._cancel_retry()
        else:
            self._schedule_retry()

    def _cancel_retry(self) -> None:
        task, self._retry_task = self._retry_task, None
        if task is not None and not task.done():
            task.cancel()

    def _schedule_retry(self) -> None:
        if self._retry_task is not None and not self._retry_task.done():
            return
        idx = min(self._retry_attempt, len(RETRY_BACKOFF_SECONDS) - 1)
        delay = RETRY_BACKOFF_SECONDS[idx]
        self._retry_attempt += 1
        log.info("usage fetch failed; retrying in %.0fs", delay)
        self._retry_task = asyncio.create_task(self._retry_later(delay))

    async def _retry_later(self, delay: float) -> None:
        await asyncio.sleep(delay)
        self._retry_task = None
        self._task = asyncio.create_task(self._run())
        await self._task

    async def _notify(self) -> None:
        callback = self._on_update
        if callback is not None:
            try:
                await callback()
            except Exception:  # noqa: BLE001
                log.exception("usage update callback failed")


async def _run_provider(name: str, fetcher: Callable[[float], dict], timeout: float) -> dict:
    started = time.monotonic()
    deadline = _deadline.set(started + timeout)
    try:
        value = await asyncio.wait_for(asyncio.to_thread(fetcher, timeout), timeout=timeout + 1)
    except TimeoutError:
        log.warning(
            "%s usage fetch timed out after %.1fs (budget %.0fs)",
            name,
            time.monotonic() - started,
            timeout,
        )
        return _provider_error(f"timed out after {timeout:.0f}s")
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "%s usage fetch failed after %.1fs: %s", name, time.monotonic() - started, exc
        )
        return _provider_error(str(exc))
    finally:
        _deadline.reset(deadline)
    elapsed = time.monotonic() - started
    if not isinstance(value, dict):
        log.warning("%s usage fetch returned invalid data after %.1fs", name, elapsed)
        return _provider_error(f"{name} usage fetch returned invalid data")
    error = value.get("error")
    if isinstance(error, str) and error:
        log.info("%s usage fetch failed in %.1fs", name, elapsed)
    elif elapsed >= 1.0:
        log.info("%s usage fetch completed in %.1fs", name, elapsed)
    else:
        log.debug("%s usage fetch completed in %.1fs", name, elapsed)
    return value


async def fetch_usage(timeout: float = 20.0, *, proxy: str = "") -> UsageFetchResult:
    """Fetch all provider usage concurrently using their CLI credentials."""
    started = time.monotonic()
    token = _http_proxy.set(proxy)
    try:
        fetchers = {
            "claude": _fetch_claude,
            "codex": _fetch_codex,
            "opencode-go": _fetch_opencode_go,
            "moonshot": _fetch_moonshot,
            "xai": _fetch_xai,
            "kimi-code": _fetch_kimi_code,
            "agy": _fetch_agy,
            "radius": _fetch_radius,
        }
        results = await asyncio.gather(
            *(_run_provider(name, fetcher, timeout) for name, fetcher in fetchers.items())
        )
    finally:
        _http_proxy.reset(token)

    providers = dict(zip(fetchers, results, strict=True))
    summary = ", ".join(
        f"{name}="
        + (
            "timeout"
            if _is_timeout_provider(value)
            else "error"
            if "error" in value
            else "ok"
        )
        for name, value in providers.items()
    )
    elapsed = time.monotonic() - started
    if all(_is_timeout_provider(value) for value in providers.values()):
        log.error("usage fetch timed out after %.1fs: %s", elapsed, summary)
        return UsageFetchResult(FetchStatus.TIMEOUT)
    status = (
        FetchStatus.ERROR
        if any("error" in value for value in providers.values())
        else FetchStatus.OK
    )
    log.info("usage fetch finished in %.1fs: %s", elapsed, summary)
    return UsageFetchResult(status, {"providers": providers})


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise RuntimeError(f"token not found at {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"could not read credentials at {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"credentials at {path} are not a JSON object")
    return value


def _request_json(
    url: str, token: str, timeout: float, *, extra_headers: dict[str, str] | None = None
) -> dict:
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "ulanzi-niri/1.0",
    }
    if extra_headers:
        headers.update(extra_headers)
    try:
        with _urlopen(Request(url, headers=headers), _remaining(timeout)) as response:  # noqa: S310
            raw = response.read(1024 * 1024 + 1)
    except HTTPError as exc:
        detail = exc.read(512).decode("utf-8", "replace").strip()
        retry_after = exc.headers.get("Retry-After", "")
        prefix = "rate limited: " if exc.code == 429 else ""
        suffix = f" (retry after {retry_after}s)" if retry_after else ""
        raise _HTTPStatusError(
            exc.code, f"{prefix}HTTP {exc.code} from {url}: {detail}{suffix}"
        ) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"request to {url} failed: {exc}") from exc
    if len(raw) > 1024 * 1024:
        raise RuntimeError(f"response from {url} is too large")
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"non-JSON response from {url}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"response from {url} is not a JSON object")
    return value


def _post_form_json(
    url: str,
    values: dict[str, str],
    timeout: float,
    *,
    extra_headers: dict[str, str] | None = None,
    json_body: bool = False,
) -> dict:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json" if json_body else "application/x-www-form-urlencoded",
        "User-Agent": "ulanzi-niri/1.0",
    }
    if extra_headers:
        headers.update(extra_headers)
    request = Request(
        url,
        data=(json.dumps(values) if json_body else urlencode(values)).encode(),
        headers=headers,
        method="POST",
    )
    try:
        with _urlopen(request, _remaining(timeout, cap=5.0)) as response:  # noqa: S310
            raw = response.read(1024 * 1024 + 1)
    except HTTPError as exc:
        detail = exc.read(512).decode("utf-8", "replace").strip()
        retry_after = exc.headers.get("Retry-After", "")
        prefix = "rate limited: " if exc.code == 429 else ""
        suffix = f" (retry after {retry_after}s)" if retry_after else ""
        raise RuntimeError(f"{prefix}HTTP {exc.code} from {url}: {detail}{suffix}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"request to {url} failed: {exc}") from exc
    if len(raw) > 1024 * 1024:
        raise RuntimeError(f"response from {url} is too large")
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"non-JSON response from {url}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"response from {url} is not a JSON object")
    return value


def _write_json_atomic(path: Path, value: dict, *, expected: dict | None = None) -> None:
    """Replace a CLI credential without exposing a partially written file."""
    if expected is not None and _read_json(path) != expected:
        raise RuntimeError(f"credentials at {path} changed while refreshing; keeping newer file")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _jwt_claim(token: str, claim: str) -> object | None:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return claims.get(claim) if isinstance(claims, dict) else None


def _refresh_token(
    url: str,
    client_id: str,
    refresh_token: str,
    timeout: float,
    *,
    extra_headers: dict[str, str] | None = None,
    json_body: bool = False,
) -> dict:
    if not refresh_token:
        raise RuntimeError("credential expired and no refresh token is available; log in again")
    result = _post_form_json(
        url,
        {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id},
        timeout,
        extra_headers=extra_headers,
        json_body=json_body,
    )
    if not isinstance(result.get("access_token"), str) or not result["access_token"]:
        raise RuntimeError(f"refresh response from {url} is missing access_token")
    return result


def _claude_access_token(
    path: Path, credential: dict, timeout: float, *, force_refresh: bool = False
) -> str:
    oauth = credential.get("claudeAiOauth", {})
    if not isinstance(oauth, dict):
        raise RuntimeError("claude token not found — run `claude /login`")
    token = oauth.get("accessToken")
    if not isinstance(token, str) or not token:
        raise RuntimeError("claude token not found — run `claude /login`")
    expires_at = float(oauth.get("expiresAt", 0)) / 1000
    if force_refresh or (
        expires_at and expires_at <= datetime.now(UTC).timestamp() + _REFRESH_SKEW_SECONDS
    ):
        original = copy.deepcopy(credential)
        refreshed = _refresh_token(
            _CLAUDE_TOKEN_URL, _CLAUDE_CLIENT_ID, str(oauth.get("refreshToken", "")), timeout
        )
        oauth["accessToken"] = refreshed["access_token"]
        oauth["refreshToken"] = refreshed.get("refresh_token") or oauth.get("refreshToken", "")
        expires_in = float(refreshed.get("expires_in", 0))
        oauth["expiresAt"] = (
            int((datetime.now(UTC).timestamp() + expires_in) * 1000) if expires_in > 0 else 0
        )
        _write_json_atomic(path, credential, expected=original)
        token = str(oauth["accessToken"])
    return token


def _codex_access_token(
    path: Path, credential: dict, timeout: float, *, force_refresh: bool = False
) -> str:
    tokens = credential.get("tokens", {})
    if not isinstance(tokens, dict):
        raise RuntimeError("codex token not found — run `codex login`")
    token = tokens.get("access_token")
    if not isinstance(token, str) or not token:
        raise RuntimeError("codex token not found — run `codex login`")
    expires_at = _jwt_claim(token, "exp")
    if force_refresh or (
        isinstance(expires_at, (int, float))
        and expires_at <= datetime.now(UTC).timestamp() + _REFRESH_SKEW_SECONDS
    ):
        original = copy.deepcopy(credential)
        refreshed = _refresh_token(
            _CODEX_TOKEN_URL, _CODEX_CLIENT_ID, str(tokens.get("refresh_token", "")), timeout
        )
        tokens["access_token"] = refreshed["access_token"]
        tokens["refresh_token"] = refreshed.get("refresh_token") or tokens.get("refresh_token", "")
        if refreshed.get("id_token"):
            tokens["id_token"] = refreshed["id_token"]
        credential["last_refresh"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        _write_json_atomic(path, credential, expected=original)
        token = str(tokens["access_token"])
    return token


def _request_json_retry_unauthorized(
    url: str,
    token: str,
    timeout: float,
    refresh: Callable[[], str],
    *,
    extra_headers: dict[str, str] | None = None,
) -> dict:
    """Refresh the access token and retry once when a request returns HTTP 401."""
    try:
        return _request_json(url, token, timeout, extra_headers=extra_headers)
    except _HTTPStatusError as exc:
        if exc.status != 401:
            raise
    return _request_json(url, refresh(), timeout, extra_headers=extra_headers)


def _limit(used: float, resets_at: str | int | float) -> dict:
    if isinstance(resets_at, str):
        reset = datetime.fromisoformat(resets_at.replace("Z", "+00:00"))
    else:
        reset = datetime.fromtimestamp(resets_at, UTC)
    reset = reset.astimezone(UTC).replace(microsecond=0)
    seconds = max(0, int((reset - datetime.now(UTC)).total_seconds()))
    return {
        "used_percent": used,
        "remaining_percent": max(0.0, min(100.0, 100.0 - used)),
        "resets_at": reset.isoformat(),
        "reset_after_seconds": seconds,
    }


def _iso_time(value: object) -> str | None:
    """Normalize epoch seconds or an ISO timestamp to a UTC ISO string."""
    timestamp: float | None = None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        timestamp = float(value)
    elif isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    if timestamp is None or timestamp <= 0:
        return None
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def _claude_resets(data: dict) -> dict:
    """Banked limit resets from cedar_ember: a count plus known expiries, earliest first.

    Only grants the server marks usable right now are counted; one expiry entry
    per reset, so the list can be shorter than the count when an expiry is
    unknown.
    """
    resets: dict = {"count": 0, "expiries": []}
    block = data.get("cedar_ember")
    if not isinstance(block, dict) or block.get("eligible") is not True:
        return resets
    grants = block.get("grants")
    if not isinstance(grants, list):
        return resets
    for grant in grants:
        if not isinstance(grant, dict):
            continue
        left = grant.get("resets_left")
        if (
            grant.get("usable_now") is not True
            or grant.get("paused") is True
            or not isinstance(left, int)
            or isinstance(left, bool)
            or left <= 0
        ):
            continue
        resets["count"] += left
        expiry = _iso_time(grant.get("ends_at"))
        if expiry is not None:
            resets["expiries"].extend([expiry] * min(left, 64))
    resets["expiries"] = sorted(resets["expiries"])[: resets["count"]]
    return resets


def _codex_resets(data: dict, details: dict | None = None) -> dict:
    """Banked limit resets from rate_limit_reset_credits.

    The usage response only carries the count; expiries come from the optional
    reset-credits endpoint (``details``).
    """
    block = data.get("rate_limit_reset_credits")
    count = block.get("available_count") if isinstance(block, dict) else 0
    if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
        return {"count": 0, "expiries": []}
    credits = details.get("credits") if isinstance(details, dict) else None
    expiries = []
    if isinstance(credits, list):
        for credit in credits:
            if not isinstance(credit, dict) or credit.get("status") != "available":
                continue
            expiry = _iso_time(credit.get("expires_at"))
            if expiry is not None:
                expiries.append(expiry)
    return {"count": count, "expiries": sorted(expiries)[:count]}


def _account(email: str, limits: dict, *, error: str | None = None) -> dict:
    result = {"email": email, "active": True, "limits": limits}
    if error:
        result["error"] = error
    return result


def _provider_error(message: str) -> dict:
    lowered = message.lower()
    if any(
        marker in lowered
        for marker in ("http 401", "http 403", "invalid_grant", "already been used")
    ):
        kind = "auth denied"
    elif any(
        marker in lowered
        for marker in ("token not found", "credential expired", "no refresh token")
    ):
        kind = "auth missing"
    elif "timed out" in lowered or "timeout" in lowered:
        kind = "timeout"
    else:
        kind = "request failed"
    return {"error": f"{kind}: {message}"}


def _run_cli(argv: list[str], timeout: float) -> str:
    """Run a credential or usage CLI and return its stdout, which may be a secret."""
    name = argv[0]
    executable = shutil.which(name)
    if executable is None:
        raise RuntimeError(f"{name} token not found — `{name}` is not on PATH")
    env = None
    proxy = _http_proxy.get()
    if proxy:
        env = {k: v for k, v in os.environ.items() if k.lower() != "no_proxy"}
        env |= dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"), proxy)
    try:
        result = subprocess.run(
            [executable, *argv[1:]],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_remaining(timeout),
            env=env,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"`{name}` timed out") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"could not run `{name}`: {exc}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"{name} token not found — `{name}` exited {result.returncode}")
    return result.stdout.strip()


@dataclass
class _TokenSource:
    name: str
    get: Callable[[bool], str]  # called with force_refresh


def _file_source(name: str, path: Path, resolve_token: Callable[..., str], timeout: float):
    credential: dict = {}

    def get(force_refresh: bool) -> str:
        if not credential:
            credential.update(_read_json(path))
        return resolve_token(path, credential, timeout, force_refresh=force_refresh)

    return _TokenSource(name, get)


def _pi_source(provider: str, timeout: float) -> _TokenSource:
    """pi refreshes and stores its own login, so its tokens are never rotated here."""

    def get(force_refresh: bool) -> str:
        if force_refresh:
            raise RuntimeError(f"HTTP 401: pi's {provider} token was rejected")
        token = _run_cli(["pi", "auth", "print-bearer-token", "--provider", provider], timeout)
        if not token:
            raise RuntimeError(f"pi {provider} token not found — run `pi auth login {provider}`")
        return token

    return _TokenSource("pi", get)


def _omp_source(provider: str, timeout: float) -> _TokenSource:
    """omp refreshes and stores its own login, so its tokens are never rotated here."""

    def get(force_refresh: bool) -> str:
        argv = ["omp", "token", provider, "--account", "1"]
        token = _run_cli([*argv, "--force-refresh"] if force_refresh else argv, timeout)
        if not token:
            raise RuntimeError(f"omp {provider} token not found — run `omp login {provider}`")
        return token

    return _TokenSource("omp", get)


def _claude_keychain_token(force_refresh: bool) -> str:
    """Read Claude Code's macOS login, which only Claude Code itself refreshes."""
    if force_refresh:
        raise RuntimeError("HTTP 401: Claude Code's token was rejected")
    raw = _run_cli(
        ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"], 5.0
    )
    try:
        oauth = json.loads(raw)["claudeAiOauth"]
        token, expires_at = oauth["accessToken"], float(oauth.get("expiresAt", 0)) / 1000
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("claude token not found — run `claude /login`") from None
    if expires_at and expires_at <= datetime.now(UTC).timestamp() + _REFRESH_SKEW_SECONDS:
        raise RuntimeError("claude credential expired — run `claude` to refresh it")
    return str(token)


def _claude_sources(timeout: float) -> list[_TokenSource]:
    path = Path.home() / ".claude" / ".credentials.json"
    if host.is_macos() and not path.exists():
        cli = _TokenSource("claude", _claude_keychain_token)
    else:
        cli = _file_source("claude", path, _claude_access_token, timeout)
    return [cli, _pi_source("anthropic", timeout), _omp_source("anthropic", timeout)]


def _codex_sources(timeout: float) -> list[_TokenSource]:
    path = Path.home() / ".codex" / "auth.json"
    return [
        _file_source("codex", path, _codex_access_token, timeout),
        _pi_source("openai-codex", timeout),
        _omp_source("openai-codex", timeout),
    ]


def _request_from_sources(
    url: str,
    sources: list[_TokenSource],
    timeout: float,
    *,
    extra_headers: dict[str, str] | None = None,
) -> tuple[dict, _TokenSource]:
    """Request ``url`` with the first login that works.

    Only a missing, expired, or rejected login moves on to the next source; any
    other failure (rate limit, network) would repeat there, so it is raised.
    """
    errors: list[str] = []
    for source in sources:
        try:
            response = _request_json_retry_unauthorized(
                url,
                source.get(False),
                timeout,
                partial(source.get, True),
                extra_headers=extra_headers,
            )
        except RuntimeError as exc:
            if not _is_auth_error(_provider_error(str(exc))["error"]):
                raise
            log.info("%s login unusable for %s: %s", source.name, url, exc)
            errors.append(str(exc))
        else:
            return response, source
    raise RuntimeError("; ".join(errors))


def _fetch_claude(timeout: float) -> dict:
    try:
        headers = {
            "Anthropic-Beta": "oauth-2025-04-20",
            # cedar_ember is only returned to a released claude-cli >= 2.1.280
            # in this exact User-Agent shape.
            "User-Agent": "claude-cli/2.1.288 (external, cli)",
        }
        usage, _ = _request_from_sources(
            _CLAUDE_USAGE_URL, _claude_sources(timeout), timeout, extra_headers=headers
        )
        limits: dict[str, dict] = {}
        for key in ("five_hour", "seven_day", "seven_day_sonnet"):
            window = usage.get(key)
            if isinstance(window, dict) and window.get("resets_at") is not None:
                limits[key] = _limit(float(window.get("utilization", 0)), window["resets_at"])
        scoped = usage.get("limits")
        if isinstance(scoped, list):
            for entry in scoped:
                if not isinstance(entry, dict) or entry.get("resets_at") is None:
                    continue
                kind = entry.get("kind")
                scoped_key: str | None = {
                    "session": "five_hour",
                    "weekly_all": "seven_day",
                }.get(str(kind))
                if kind == "weekly_scoped":
                    scope = entry.get("scope", {})
                    model = scope.get("model", {}) if isinstance(scope, dict) else {}
                    name = model.get("display_name", "") if isinstance(model, dict) else ""
                    slug = re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")
                    scoped_key = f"seven_day_{slug}" if slug else None
                if scoped_key and scoped_key not in limits:
                    limits[scoped_key] = _limit(float(entry.get("percent", 0)), entry["resets_at"])
        account = _account("", limits)
        resets = _claude_resets(usage)
        account["reset_credits"] = resets["count"]
        account["reset_expiries"] = resets["expiries"]
        return {"accounts": [account]}
    except (RuntimeError, TypeError, ValueError) as exc:
        log.warning("Claude usage fetch failed: %s", exc)
        return _provider_error(str(exc))


def _jwt_email(token: str) -> str:
    value = _jwt_claim(token, "email")
    return str(value) if value is not None else ""


def _codex_window_key(seconds: int) -> str:
    for duration, name in ((18000, "five_hour"), (604800, "seven_day"), (2592000, "thirty_day")):
        if duration * 0.95 <= seconds <= duration * 1.05:
            return name
    return f"window_{seconds}s"


def _codex_email(token: str) -> str:
    profile = _jwt_claim(token, "https://api.openai.com/profile")
    return str(profile.get("email") or "") if isinstance(profile, dict) else ""


def _codex_cli_email() -> str:
    tokens = _read_json(Path.home() / ".codex" / "auth.json").get("tokens")
    return _jwt_email(str(tokens.get("id_token", ""))) if isinstance(tokens, dict) else ""


def _fetch_codex(timeout: float) -> dict:
    try:
        usage, source = _request_from_sources(_CODEX_USAGE_URL, _codex_sources(timeout), timeout)
        rate_limit = usage.get("rate_limit")
        if not isinstance(rate_limit, dict):
            raise RuntimeError("codex usage response missing rate_limit object")
        limits: dict[str, dict] = {}
        for field in ("primary_window", "secondary_window"):
            window = rate_limit.get(field)
            if not isinstance(window, dict) or float(window.get("reset_at", 0)) <= 0:
                continue
            key = _codex_window_key(int(window.get("limit_window_seconds", 0)))
            limits[key] = _limit(float(window.get("used_percent", 0)), window["reset_at"])
        email = _codex_cli_email() if source.name == "codex" else _codex_email(source.get(False))
        account = _account(email, limits)
        resets = _codex_resets(usage)
        if resets["count"] > 0:
            try:
                details, _ = _request_from_sources(_CODEX_RESET_CREDITS_URL, [source], timeout)
            except RuntimeError as exc:
                # The count stands without expiries.
                log.warning("Codex reset credits fetch failed: %s", exc)
            else:
                resets = _codex_resets(usage, details)
        account["reset_credits"] = resets["count"]
        account["reset_expiries"] = resets["expiries"]
        return {"accounts": [account]}
    except (RuntimeError, TypeError, ValueError) as exc:
        log.warning("Codex usage fetch failed: %s", exc)
        return _provider_error(str(exc))


def _opencode_data_dir() -> Path:
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    root = Path(data_home).expanduser() if data_home else Path.home() / ".local" / "share"
    return root / "opencode"


def _opencode_go_key() -> str:
    key = os.environ.get("OPENCODE_GO_API_KEY", "").strip()
    if key:
        return key

    path = _opencode_data_dir() / "auth.json"
    credential = _read_json(path).get("opencode-go")
    if not isinstance(credential, dict):
        raise RuntimeError("opencode-go token not found — run `opencode` and use `/connect`")
    stored_key = credential.get("key")
    if credential.get("type") != "api" or not isinstance(stored_key, str) or not stored_key:
        raise RuntimeError("opencode-go token not found — run `opencode` and use `/connect`")
    return stored_key


@dataclass
class _ConsoleCredential:
    """OpenCode Console OAuth login stored in OpenCode's SQLite database."""

    path: Path
    id: str
    raw: str
    value: dict


def _opencode_console_credential() -> _ConsoleCredential | None:
    path = _opencode_data_dir() / "opencode.db"
    if not path.exists():
        return None
    try:
        with closing(sqlite3.connect(path, timeout=5)) as db:
            row = db.execute(
                "SELECT id, value FROM credential WHERE integration_id = 'opencode' "
                "ORDER BY active DESC, time_updated DESC LIMIT 1"
            ).fetchone()
    except sqlite3.Error as exc:
        raise RuntimeError(f"could not read credentials at {path}: {exc}") from exc
    if row is None:
        return None
    try:
        value = json.loads(row[1])
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"could not read credentials at {path}: {exc}") from exc
    if not isinstance(value, dict) or value.get("type") != "oauth":
        return None
    return _ConsoleCredential(path, str(row[0]), str(row[1]), value)


def _write_console_credential(credential: _ConsoleCredential, value: dict) -> None:
    """Store a rotated console token unless OpenCode replaced the row meanwhile."""
    raw = json.dumps(value, separators=(",", ":"))
    now = int(datetime.now(UTC).timestamp() * 1000)
    try:
        with closing(sqlite3.connect(credential.path, timeout=5)) as db, db:
            updated = db.execute(
                "UPDATE credential SET value = ?, time_updated = ? WHERE id = ? AND value = ?",
                (raw, now, credential.id, credential.raw),
            ).rowcount
    except sqlite3.Error as exc:
        raise RuntimeError(f"could not write credentials at {credential.path}: {exc}") from exc
    if not updated:
        raise RuntimeError(
            f"credentials at {credential.path} changed while refreshing; keeping newer credential"
        )
    credential.raw = raw
    credential.value = value


def _opencode_console_access_token(
    credential: _ConsoleCredential, timeout: float, *, force_refresh: bool = False
) -> str:
    value = credential.value
    token = value.get("access")
    if not isinstance(token, str) or not token:
        raise RuntimeError("opencode console token not found — sign in to OpenCode Console")
    expires_at = float(value.get("expires") or 0) / 1000
    if force_refresh or (
        expires_at and expires_at <= datetime.now(UTC).timestamp() + _REFRESH_SKEW_SECONDS
    ):
        metadata = value.get("metadata")
        metadata = dict(metadata) if isinstance(metadata, dict) else {}
        server = metadata.get("server")
        server = server.rstrip("/") if isinstance(server, str) and server else _OPENCODE_CONSOLE_URL
        refreshed = _refresh_token(
            f"{server}/auth/device/token",
            _OPENCODE_CLIENT_ID,
            str(value.get("refresh", "")),
            timeout,
            json_body=True,
        )
        org_id = refreshed.get("org_id")
        if isinstance(org_id, str) and org_id:
            if metadata.get("orgID") != org_id:
                metadata["orgName"] = org_id
            metadata["orgID"] = org_id
        expires_in = float(refreshed.get("expires_in", 0))
        _write_console_credential(
            credential,
            {
                **value,
                "access": refreshed["access_token"],
                "refresh": refreshed.get("refresh_token") or value.get("refresh", ""),
                "expires": (
                    int((datetime.now(UTC).timestamp() + expires_in) * 1000)
                    if expires_in > 0
                    else 0
                ),
                "metadata": metadata,
            },
        )
        token = str(refreshed["access_token"])
    return token


def _opencode_console_headers(credential: _ConsoleCredential) -> dict[str, str]:
    metadata = credential.value.get("metadata")
    org_id = metadata.get("orgID") if isinstance(metadata, dict) else None
    return {"x-org-id": org_id} if isinstance(org_id, str) and org_id else {}


def _opencode_go_usage(timeout: float) -> dict:
    """Fetch Go usage, preferring an OpenCode Console login over the legacy API key.

    ``OPENCODE_GO_API_KEY`` wins. Otherwise the console OAuth credential is used,
    falling back to the ``opencode-go`` key in auth.json when that fails.
    """
    if os.environ.get("OPENCODE_GO_API_KEY", "").strip():
        return _request_json(_OPENCODE_GO_USAGE_URL, _opencode_go_key(), timeout)
    console = _opencode_console_credential()
    if console is None:
        return _request_json(_OPENCODE_GO_USAGE_URL, _opencode_go_key(), timeout)
    try:
        return _request_json_retry_unauthorized(
            _OPENCODE_GO_CONSOLE_USAGE_URL,
            _opencode_console_access_token(console, timeout),
            timeout,
            lambda: _opencode_console_access_token(console, timeout, force_refresh=True),
            extra_headers=_opencode_console_headers(console),
        )
    except RuntimeError as exc:
        try:
            key = _opencode_go_key()
        except RuntimeError:
            raise exc from None
        log.warning("OpenCode Console usage fetch failed, using API key: %s", exc)
        return _request_json(_OPENCODE_GO_USAGE_URL, key, timeout)


def _fetch_opencode_go(timeout: float) -> dict:
    try:
        usage = _opencode_go_usage(timeout)
        windows = usage.get("usage")
        if not isinstance(windows, dict):
            raise RuntimeError("opencode-go usage response missing usage object")
        limits: dict[str, dict] = {}
        for key in ("rolling", "weekly", "monthly"):
            window = windows.get(key)
            if (
                not isinstance(window, dict)
                or window.get("percent") is None
                or window.get("resetsAt") is None
            ):
                continue
            limits[key] = _limit(float(window["percent"]), window["resetsAt"])
        if not limits:
            raise RuntimeError("opencode-go usage response has no recognized windows")
        return {"accounts": [_account("", limits)]}
    except (RuntimeError, TypeError, ValueError) as exc:
        log.warning("OpenCode Go usage fetch failed: %s", exc)
        return _provider_error(str(exc))


def _moonshot_credential() -> tuple[str, str, str]:
    """Resolve the Kimi API key to (key, balance URL, currency).

    ``MOONSHOT_API_KEY`` wins and targets the international platform
    (api.moonshot.ai, USD); set ``MOONSHOT_BASE_URL`` (including ``/v1``) for
    the China platform. Otherwise the key is read from OpenCode's auth.json,
    which keeps separate ``moonshotai`` (USD) and ``moonshotai-cn`` (CNY)
    entries for the two platforms.
    """
    key = os.environ.get("MOONSHOT_API_KEY", "").strip()
    if key:
        base = os.environ.get("MOONSHOT_BASE_URL", "").strip()
        if not base:
            return key, _MOONSHOT_BALANCE_URL_AI, "USD"
        currency = "CNY" if ".cn" in base else "USD"
        return key, f"{base.rstrip('/')}/users/me/balance", currency

    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    root = Path(data_home).expanduser() if data_home else Path.home() / ".local" / "share"
    path = root / "opencode" / "auth.json"
    auth = _read_json(path)
    for provider_id, url, currency in (
        ("moonshotai", _MOONSHOT_BALANCE_URL_AI, "USD"),
        ("moonshotai-cn", _MOONSHOT_BALANCE_URL_CN, "CNY"),
    ):
        credential = auth.get(provider_id)
        if not isinstance(credential, dict):
            continue
        stored_key = credential.get("key")
        if credential.get("type") == "api" and isinstance(stored_key, str) and stored_key:
            return stored_key, url, currency
    raise RuntimeError(
        "moonshot API key not found — set MOONSHOT_API_KEY or `/connect` Moonshot AI in `opencode`"
    )


def _fetch_moonshot(timeout: float) -> dict:
    try:
        key, url, currency = _moonshot_credential()
        response = _request_json(url, key, timeout)
        data = response.get("data")
        if response.get("code") != 0 or not isinstance(data, dict):
            raise RuntimeError("moonshot balance response missing data object")
        available = data.get("available_balance")
        if not isinstance(available, (int, float)):
            raise RuntimeError("moonshot balance response missing available_balance")
        limit = {
            "remaining_amount": float(available),
            "currency": currency,
        }
        return {"accounts": [_account("", {"balance": limit})]}
    except (RuntimeError, TypeError, ValueError) as exc:
        log.warning("Moonshot balance fetch failed: %s", exc)
        return _provider_error(str(exc))


def _grok_credentials_path() -> Path:
    override = os.environ.get("ULANZI_GROK_CREDENTIALS", "").strip()
    if override:
        return Path(override).expanduser()
    home = os.environ.get("GROK_HOME", "").strip()
    root = Path(home).expanduser() if home else Path.home() / ".grok"
    return root / "auth.json"


def _grok_session(credential: dict) -> dict:
    for entry in credential.values():
        if isinstance(entry, dict) and isinstance(entry.get("key"), str) and entry["key"]:
            return entry
    raise RuntimeError("grok token not found — run `grok login`")


def _grok_limits(data: dict) -> dict:
    config = data["config"] if isinstance(data.get("config"), dict) else data
    period = config.get("currentPeriod") if isinstance(config.get("currentPeriod"), dict) else None
    used = config.get("creditUsagePercent", 0)
    if not isinstance(used, (int, float)):
        used = 0
    resets_at = period.get("end") if period else None
    if resets_at is None:
        resets_at = config.get("billingPeriodEnd")
    if resets_at is None:
        return {}
    try:
        return {"weekly": _limit(float(used), resets_at)}
    except (TypeError, ValueError):
        return {}


def _grok_access_token(
    path: Path, credential: dict, timeout: float, *, force_refresh: bool = False
) -> str:
    session = _grok_session(credential)
    token = str(session["key"])
    expires_at = 0.0
    raw_expires = session.get("expires_at")
    if isinstance(raw_expires, str) and raw_expires:
        try:
            expires_at = datetime.fromisoformat(raw_expires.replace("Z", "+00:00")).timestamp()
        except ValueError:
            expires_at = 0.0
    if not expires_at:
        exp = _jwt_claim(token, "exp")
        if isinstance(exp, (int, float)):
            expires_at = float(exp)
    if force_refresh or (
        expires_at and expires_at <= datetime.now(UTC).timestamp() + _REFRESH_SKEW_SECONDS
    ):
        original = copy.deepcopy(credential)
        refresh_token = session.get("refresh_token", "")
        client_id = session.get("oidc_client_id", "")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise RuntimeError("credential expired and no refresh token is available; log in again")
        if not isinstance(client_id, str) or not client_id:
            raise RuntimeError("credential expired and no refresh token is available; log in again")
        refreshed = _refresh_token(_XAI_TOKEN_URL, client_id, refresh_token, timeout)
        session["key"] = refreshed["access_token"]
        if isinstance(refreshed.get("refresh_token"), str) and refreshed["refresh_token"]:
            session["refresh_token"] = refreshed["refresh_token"]
        expires_in = float(refreshed.get("expires_in", 0) or 0)
        if expires_in > 0:
            session["expires_at"] = (
                datetime.fromtimestamp(datetime.now(UTC).timestamp() + expires_in, UTC)
                .isoformat()
                .replace("+00:00", "Z")
            )
        _write_json_atomic(path, credential, expected=original)
        token = str(session["key"])
    return token


def _fetch_xai(timeout: float) -> dict:
    try:
        path = _grok_credentials_path()
        raw_credential = _read_json(path)
        token = _grok_access_token(path, raw_credential, timeout)
        usage = _request_json_retry_unauthorized(
            _XAI_USAGE_URL,
            token,
            timeout,
            lambda: _grok_access_token(path, raw_credential, timeout, force_refresh=True),
        )
        limits = _grok_limits(usage)
        if not limits:
            raise RuntimeError("xai usage response has no recognized windows")
        email = _grok_session(raw_credential).get("email", "")
        return {"accounts": [_account(email if isinstance(email, str) else "", limits)]}
    except (RuntimeError, TypeError, ValueError) as exc:
        log.warning("xAI usage fetch failed: %s", exc)
        return _provider_error(str(exc))


def _kimi_share_dir() -> Path:
    override = os.environ.get("KIMI_SHARE_DIR", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".kimi"


def _kimi_cli_credentials_path() -> Path:
    override = os.environ.get("ULANZI_KIMI_CODE_CREDENTIALS", "").strip()
    if override:
        return Path(override).expanduser()
    return _kimi_share_dir() / "credentials" / "kimi-code.json"


def _pi_auth_path() -> Path:
    override = os.environ.get("ULANZI_PI_AUTH", "").strip()
    if override:
        return Path(override).expanduser()
    agent_dir = os.environ.get("PI_CODING_AGENT_DIR", "").strip()
    root = Path(agent_dir).expanduser() if agent_dir else Path.home() / ".pi" / "agent"
    return root / "auth.json"


def _kimi_cli_headers() -> dict[str, str]:
    """Platform headers expected by the Kimi auth endpoint for CLI credentials."""
    headers = {"X-Msh-Platform": "kimi_cli"}
    try:
        device_id = (_kimi_share_dir() / "device_id").read_text().strip()
    except OSError:
        device_id = ""
    if device_id:
        headers["X-Msh-Device-Id"] = device_id
    return headers


def _kimi_cli_access_token(
    path: Path, credential: dict, timeout: float, *, force_refresh: bool = False
) -> str:
    token = credential.get("access_token")
    if not isinstance(token, str) or not token:
        raise RuntimeError("kimi code token not found — run `/login` inside Kimi CLI")
    expires_at = credential.get("expires_at")
    if not isinstance(expires_at, (int, float)):
        expires_at = 0
    if force_refresh or (
        expires_at and expires_at <= datetime.now(UTC).timestamp() + _REFRESH_SKEW_SECONDS
    ):
        original = copy.deepcopy(credential)
        refreshed = _refresh_token(
            _KIMI_CODE_TOKEN_URL,
            _KIMI_CODE_CLIENT_ID,
            str(credential.get("refresh_token", "")),
            timeout,
            extra_headers=_kimi_cli_headers(),
        )
        credential["access_token"] = refreshed["access_token"]
        if isinstance(refreshed.get("refresh_token"), str) and refreshed["refresh_token"]:
            credential["refresh_token"] = refreshed["refresh_token"]
        expires_in = float(refreshed.get("expires_in", 0) or 0)
        credential["expires_in"] = expires_in
        credential["expires_at"] = (
            datetime.now(UTC).timestamp() + expires_in if expires_in > 0 else 0
        )
        _write_json_atomic(path, credential, expected=original)
        token = str(credential["access_token"])
    return token


def _kimi_pi_access_token(
    path: Path, credential: dict, timeout: float, *, force_refresh: bool = False
) -> str:
    entry = credential.get("kimi-coding")
    if not isinstance(entry, dict) or entry.get("type") != "oauth":
        raise RuntimeError("kimi-coding OAuth token not found — log in to Kimi for Coding in pi")
    token = entry.get("access")
    if not isinstance(token, str) or not token:
        raise RuntimeError("kimi-coding OAuth token not found — log in to Kimi for Coding in pi")
    expires = entry.get("expires")
    if not isinstance(expires, (int, float)):
        expires = 0
    now_ms = datetime.now(UTC).timestamp() * 1000
    if force_refresh or (expires and expires <= now_ms + _REFRESH_SKEW_SECONDS * 1000):
        original = copy.deepcopy(credential)
        refreshed = _refresh_token(
            _KIMI_CODE_TOKEN_URL, _KIMI_CODE_CLIENT_ID, str(entry.get("refresh", "")), timeout
        )
        entry["access"] = refreshed["access_token"]
        if isinstance(refreshed.get("refresh_token"), str) and refreshed["refresh_token"]:
            entry["refresh"] = refreshed["refresh_token"]
        expires_in = float(refreshed.get("expires_in", 0) or 0)
        if expires_in > 0:
            entry["expires"] = int(now_ms + expires_in * 1000)
        _write_json_atomic(path, credential, expected=original)
        token = str(entry["access"])
    return token


def _kimi_code_api_key() -> tuple[str, str]:
    """Resolve a Kimi Code API key saved by OpenCode `/connect` to (key, base URL)."""
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    root = Path(data_home).expanduser() if data_home else Path.home() / ".local" / "share"
    auth = _read_json(root / "opencode" / "auth.json")
    for name, base in (
        ("kimi-code-plan-cn", _KIMI_CODE_BASE_URL),
        ("kimi-code-plan-global", _KIMI_CODE_GLOBAL_BASE_URL),
    ):
        credential = auth.get(name)
        if not isinstance(credential, dict):
            continue
        key = credential.get("key")
        if credential.get("type") == "api" and isinstance(key, str) and key:
            return key, base
    raise RuntimeError(
        "kimi code token not found — run `/login` inside Kimi CLI or `/connect` in `opencode`"
    )


def _kimi_code_usages_url() -> str:
    base = os.environ.get("KIMI_CODE_BASE_URL", "").strip() or _KIMI_CODE_BASE_URL
    return f"{base.rstrip('/')}/usages"


def _kimi_code_oauth_usage(path: Path, resolve_token: Callable[..., str], timeout: float) -> dict:
    credential = _read_json(path)
    token = resolve_token(path, credential, timeout)
    return _request_json_retry_unauthorized(
        _kimi_code_usages_url(),
        token,
        timeout,
        lambda: resolve_token(path, credential, timeout, force_refresh=True),
    )


def _kimi_code_usage(timeout: float) -> dict:
    """Fetch Kimi Code usage, trying Kimi CLI, pi, then OpenCode credentials."""
    for resolve_path, resolve_token in (
        (_kimi_cli_credentials_path, _kimi_cli_access_token),
        (_pi_auth_path, _kimi_pi_access_token),
    ):
        try:
            return _kimi_code_oauth_usage(resolve_path(), resolve_token, timeout)
        except RuntimeError as exc:
            if "token not found" not in str(exc):
                raise
    key, base = _kimi_code_api_key()
    return _request_json(f"{base}/usages", key, timeout)


def _kimi_number(value: object) -> float | None:
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        try:
            value = float(value)
        except ValueError:
            return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _kimi_code_reset(data: dict) -> float | None:
    """Reset time as epoch seconds, from an absolute timestamp or a countdown."""
    for key in ("reset_at", "resetAt", "reset_time", "resetTime"):
        value = data.get(key)
        if value is None:
            continue
        timestamp: float | None = None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            timestamp = float(value)
        elif isinstance(value, str):
            try:
                timestamp = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            except ValueError:
                timestamp = None
        if timestamp is not None:
            return timestamp
        break
    for key in ("reset_in", "resetIn", "ttl"):
        seconds = _kimi_number(data.get(key))
        if seconds is not None and seconds > 0:
            return datetime.now(UTC).timestamp() + seconds
    return None


def _kimi_code_window_seconds(*sources: dict) -> float:
    for source in sources:
        duration = _kimi_number(source.get("duration"))
        if duration is None or duration <= 0:
            continue
        unit = str(source.get("timeUnit", "")).upper()
        factor = (
            60 if "MINUTE" in unit else 3600 if "HOUR" in unit else 86400 if "DAY" in unit else 1
        )
        return duration * factor
    return 0


def _kimi_code_limits(data: dict) -> dict:
    """Normalize a Kimi Code usages response into usage windows.

    Plan quotas live under ``usages`` as ``{used_ratio, reset_time}`` entries;
    additional windowed quotas are rows in ``limits`` with a ``window``
    duration and a ``detail`` of ``{limit, used | remaining, resetTime}``.
    """
    limits: dict[str, dict] = {}
    usages = data.get("usages")
    if isinstance(usages, dict):
        for name, key in _KIMI_USAGE_KEYS.items():
            entry = usages.get(name)
            if not isinstance(entry, dict):
                continue
            ratio = _kimi_number(entry.get("used_ratio"))
            reset = _kimi_code_reset(entry)
            if ratio is None or reset is None:
                continue
            limits[key] = _limit(ratio * 100, reset)
    rows = data.get("limits")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            detail = row.get("detail")
            if not isinstance(detail, dict):
                detail = row
            limit_value = _kimi_number(detail.get("limit"))
            used = _kimi_number(detail.get("used"))
            if used is None and limit_value is not None:
                remaining = _kimi_number(detail.get("remaining"))
                if remaining is not None:
                    used = limit_value - remaining
            reset = _kimi_code_reset(detail)
            if used is None or limit_value is None or limit_value <= 0 or reset is None:
                continue
            window = row.get("window")
            seconds = _kimi_code_window_seconds(
                window if isinstance(window, dict) else {}, row, detail
            )
            if seconds <= 0:
                continue
            key = _codex_window_key(int(seconds))
            if key not in limits:
                limits[key] = _limit(used / limit_value * 100, reset)
    return limits


def _fetch_kimi_code(timeout: float) -> dict:
    try:
        limits = _kimi_code_limits(_kimi_code_usage(timeout))
        if not limits:
            raise RuntimeError("kimi code usage response has no recognized windows")
        return {"accounts": [_account("", limits)]}
    except (RuntimeError, TypeError, ValueError) as exc:
        log.warning("Kimi Code usage fetch failed: %s", exc)
        return _provider_error(str(exc))


_AGY_WINDOWS = {"5h": "five_hour", "weekly": "weekly"}


def _agy_limits(payload: object) -> dict:
    """Limits of the first ``agy usage --json`` group with quota (the Gemini models)."""
    try:
        groups = payload["command"]["data"]["groups"]  # type: ignore[index]
        for group in groups:
            limits = {
                _AGY_WINDOWS[bucket["window"]]: _limit(
                    100 - 100 * float(bucket["remaining_fraction"]), bucket["reset_time"]
                )
                for bucket in group["buckets"]
                if bucket.get("window") in _AGY_WINDOWS
            }
            if limits:
                return limits
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("agy returned an unrecognized usage report") from exc
    raise RuntimeError("agy usage report has no recognized windows")


def _fetch_agy(timeout: float) -> dict:
    try:
        output = _run_cli(["agy", "usage", "--json"], timeout)
        return {"accounts": [_account("", _agy_limits(json.loads(output)))]}
    except (RuntimeError, ValueError) as exc:
        log.warning("Antigravity usage fetch failed: %s", exc)
        return _provider_error(str(exc))


def _radius_gateway() -> str:
    gateway = os.environ.get("PI_RADIUS_GATEWAY", "").strip() or _RADIUS_GATEWAY
    if "://" not in gateway:
        gateway = f"https://{gateway}"
    return gateway.rstrip("/")


def _radius_membership_limit(data: dict, principal_id: str) -> dict | None:
    """The signed-in member's share of monthly membership credit, if they have a seat."""
    membership, seats = data.get("membership"), data.get("seats")
    if not isinstance(membership, dict) or not isinstance(seats, list):
        return None
    for seat in seats:
        if not isinstance(seat, dict) or seat.get("principal_id") != principal_id:
            continue
        allowance = float(seat.get("allowance", 0))
        if allowance <= 0:
            return None
        used = float(seat.get("used", 0))
        return _limit(100 * used / allowance, membership["current_period_end"])
    return None


def _fetch_radius(timeout: float) -> dict:
    try:
        gateway = _radius_gateway()
        token = _pi_source("radius", timeout).get(False)
        context = _request_json(f"{gateway}/v1/context", token, timeout)
        billing = f"{gateway}/v1/organizations/{context['organization']['id']}/billing"
        balance = _request_json(f"{billing}/balance", token, timeout)
        membership = _request_json(f"{billing}/membership", token, timeout)
        limits = {
            "balance": {
                "remaining_amount": float(balance["balance"]["available"]),
                "currency": str(balance.get("currency", "USD")),
            }
        }
        monthly = _radius_membership_limit(membership, context["actor"]["principal_id"])
        if monthly is not None:
            limits["monthly"] = monthly
        return {"accounts": [_account("", limits)]}
    except KeyError as exc:
        log.warning("Radius usage fetch failed: missing %s", exc)
        return _provider_error(f"radius response missing {exc}")
    except (RuntimeError, TypeError, ValueError) as exc:
        log.warning("Radius usage fetch failed: %s", exc)
        return _provider_error(str(exc))


_AUTH_ERROR_MARKERS = (
    "auth denied",
    "auth missing",
    "credential expired",
    "token not found",
    "tokens revoked",
    "token_invalidated",
    "token_revoked",
)


def _is_auth_error(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _AUTH_ERROR_MARKERS)


def resolve_account(providers: dict, provider: str, account: str) -> dict | None:
    """Resolve a provider's account dict from usage's ``providers`` object.

    ``account`` matches an entry's email; when empty the provider's ``active``
    account is used (falling back to the first entry).
    """
    p = providers.get(provider)
    if not isinstance(p, dict):
        return None
    accounts = p.get("accounts")
    if not isinstance(accounts, list):
        return None
    if account:
        for a in accounts:
            if isinstance(a, dict) and a.get("email") == account:
                return a
        # Claude's usage response has no email. Direct integration has one
        # active credential, so keep existing email-based configs working.
        anonymous = [a for a in accounts if isinstance(a, dict) and not a.get("email")]
        if len(accounts) == 1 and anonymous:
            return anonymous[0]
        return None
    for a in accounts:
        if isinstance(a, dict) and a.get("active"):
            return a
    if accounts and isinstance(accounts[0], dict):
        return accounts[0]
    return None


def resolve_limit(providers: dict, provider: str, account: str, limit: str) -> UsageLimit | None:
    """Pick a limit out of usage's ``providers`` object for a provider/account."""
    target = resolve_account(providers, provider, account)
    if target is None:
        return None
    limits = target.get("limits")
    if not isinstance(limits, dict):
        return None
    lim = limits.get(limit)
    if not isinstance(lim, dict):
        return None
    percent = lim.get("remaining_percent")
    amount = lim.get("remaining_amount")
    credits = target.get("reset_credits")
    expiries = target.get("reset_expiries")
    return UsageLimit(
        remaining_percent=float(percent) if percent is not None else None,
        resets_at=str(lim.get("resets_at", "")),
        reset_after_seconds=float(lim.get("reset_after_seconds", 0.0)),
        remaining_amount=float(amount) if amount is not None else None,
        currency=str(lim.get("currency", "")),
        reset_credits=(
            credits
            if isinstance(credits, int) and not isinstance(credits, bool) and credits > 0
            else 0
        ),
        reset_expiries=(
            tuple(value for value in expiries if isinstance(value, str))
            if isinstance(expiries, list)
            else ()
        ),
    )


def resolve_auth_error(providers: dict, provider: str, account: str) -> str | None:
    """Return the auth error message for a provider/account, else ``None``.

    Checks the provider-level ``error`` first (e.g. ``auth missing``), then the
    resolved account's ``error`` (e.g. an expired token needing re-login).
    """
    p = providers.get(provider)
    if isinstance(p, dict):
        err = p.get("error")
        if isinstance(err, str) and err and _is_auth_error(err):
            return err
    target = resolve_account(providers, provider, account)
    if target is not None:
        err = target.get("error")
        if isinstance(err, str) and err and _is_auth_error(err):
            return err
    return None


def _is_timeout_provider(value: dict) -> bool:
    error = value.get("error")
    return isinstance(error, str) and error.startswith("timeout:")


def resolve_timeout(providers: dict, provider: str, account: str) -> bool:
    """Return whether a provider/account reported a timeout."""
    p = providers.get(provider)
    if isinstance(p, dict) and _is_timeout_provider(p):
        return True
    target = resolve_account(providers, provider, account)
    return target is not None and _is_timeout_provider(target)


_HTTP_STATUS_RE = re.compile(r"HTTP (\d{3})")


def resolve_http_status(providers: dict, provider: str, account: str) -> int | None:
    """Return the HTTP status code from a provider/account error, else ``None``.

    usage embeds failed status codes in its error text (e.g. ``"HTTP 401"``,
    ``"HTTP 429"``); this surfaces the code for a single widget's provider and
    account so one failing provider does not affect the others.
    """
    p = providers.get(provider)
    if isinstance(p, dict):
        err = p.get("error")
        if isinstance(err, str):
            m = _HTTP_STATUS_RE.search(err)
            if m is not None:
                return int(m.group(1))
    target = resolve_account(providers, provider, account)
    if target is not None:
        err = target.get("error")
        if isinstance(err, str):
            m = _HTTP_STATUS_RE.search(err)
            if m is not None:
                return int(m.group(1))
    return None


def result_auth_denied(data: dict | None) -> bool:
    """True when any provider/account in an usage result reports an auth error."""
    if not isinstance(data, dict):
        return False
    providers = data.get("providers")
    if not isinstance(providers, dict):
        return False
    for p in providers.values():
        if not isinstance(p, dict):
            continue
        err = p.get("error")
        if isinstance(err, str) and err and _is_auth_error(err):
            return True
        accounts = p.get("accounts")
        if isinstance(accounts, list):
            for a in accounts:
                if isinstance(a, dict):
                    err = a.get("error")
                    if isinstance(err, str) and err and _is_auth_error(err):
                        return True
    return False


def result_rate_limited(data: dict | None) -> bool:
    """True when a provider asks us to stop making usage requests for now."""
    if not isinstance(data, dict):
        return False
    providers = data.get("providers")
    if not isinstance(providers, dict):
        return False
    for provider in providers.values():
        if not isinstance(provider, dict):
            continue
        error = provider.get("error")
        if isinstance(error, str) and "rate limited: HTTP 429" in error:
            return True
        accounts = provider.get("accounts")
        if isinstance(accounts, list):
            for account in accounts:
                if isinstance(account, dict):
                    error = account.get("error")
                    if isinstance(error, str) and "rate limited: HTTP 429" in error:
                        return True
    return False


def result_retryable(data: dict | None) -> bool:
    """True when a failed provider may recover without user action."""
    if data is None:
        return True
    providers = data.get("providers")
    if not isinstance(providers, dict):
        return False
    for provider in providers.values():
        if not isinstance(provider, dict):
            continue
        errors = [provider.get("error")]
        accounts = provider.get("accounts")
        if isinstance(accounts, list):
            errors.extend(a.get("error") for a in accounts if isinstance(a, dict))
        for error in errors:
            if not isinstance(error, str) or not error:
                continue
            if _is_auth_error(error) or "rate limited: HTTP 429" in error:
                continue
            return True
    return False


def format_reset(seconds: float) -> str:
    """Humanize a reset countdown with two units, e.g. ``"1h2m"``, ``"3d4h"``."""
    s = int(seconds)
    if s <= 0:
        return "now"
    if s < 60:
        return "<1m"
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h{minutes}m"
    return f"{minutes}m"


def format_balance(amount: float, currency: str) -> str:
    """Render a pay-as-you-go balance with its currency symbol, e.g. ``"$4.96"``."""
    symbol = _CURRENCY_SYMBOLS.get(currency)
    if symbol is None:
        return f"{currency} {amount:.2f}".lstrip()
    return f"{symbol}{amount:.2f}"


_COMPACT_SUFFIXES = ("K", "M", "B", "T")


def _balance_prefix(currency: str) -> str:
    symbol = _CURRENCY_SYMBOLS.get(currency)
    return symbol if symbol is not None else f"{currency} ".lstrip()


def _balance_parts(amount: float, currency: str) -> tuple[str, str]:
    """Split a balance into a short center text and a decimal-part footer.

    The widget renders the center large and the footer in the reset-time row,
    so the center stays short enough for a large font: at most 3 integer
    digits with 2 decimals in the footer (``"¥123"`` / ``".45"``), or a
    compact suffix with 3 decimals (``"¥12K"`` / ``".345"``) above 999.
    Negative amounts clamp to 0. All math is done in integer cents so decimal
    digits are exact.
    """
    prefix = _balance_prefix(currency)
    cents = round(max(0.0, amount) * 100)
    integer, frac = divmod(cents, 100)
    if integer <= 999:
        return f"{prefix}{integer}", f".{frac:02d}"
    divisor = 100
    suffix = _COMPACT_SUFFIXES[-1]
    for candidate in _COMPACT_SUFFIXES:
        divisor *= 1000
        suffix = candidate
        if cents // divisor < 1000:
            break
    frac3 = (cents % divisor) * 1000 // divisor
    return f"{prefix}{cents // divisor}{suffix}", f".{frac3:03d}"


def _balance_color(amount: float, currency: str) -> tuple[int, int, int]:
    green_min, yellow_min = _MOONSHOT_BALANCE_THRESHOLDS.get(
        currency, _MOONSHOT_BALANCE_THRESHOLDS["USD"]
    )
    if amount < yellow_min:
        return _COLOR_RED
    if amount < green_min:
        return _COLOR_YELLOW
    return _COLOR_GREEN


# Windows measured in days; the reset gauge needs the full period to compare against.
_LIMIT_DAYS = {"seven_day": 7, "seven_day_fable": 7, "weekly": 7, "monthly": 30}


def gauges(info: UsageLimit | None, limit: str) -> tuple[float, float | None] | None:
    """Usage-left and window-time-left shares for day-based windows, else ``None``.

    The time share is ``None`` when the window has no reset timestamp.
    """
    days = _LIMIT_DAYS.get(limit)
    if days is None or info is None or info.remaining_percent is None:
        return None
    time = max(0.0, min(1.0, info.reset_after_seconds / (days * 86400))) if info.resets_at else None
    return (info.remaining_percent / 100, time)


def _default_label(widget: UsageWidget) -> str:
    return {
        "five_hour": "5H",
        "seven_day": "7D",
        "seven_day_fable": "FABLE",
        "rolling": "5H",
        "weekly": "7D",
        "monthly": "30D",
        "balance": "BAL",
    }[widget.limit]


def _draw_centered(
    draw: ImageDraw.ImageDraw, center: tuple[int, int], text: str, font, fill
) -> None:
    """Draw ``text`` centered (horizontally and vertically) on ``center``."""
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    draw.text(
        (center[0] - w // 2 - bbox[0], center[1] - h // 2 - bbox[1]),
        text,
        font=font,
        fill=fill,
    )


def _draw_fit(
    draw: ImageDraw.ImageDraw,
    center: tuple[int, int],
    text: str,
    font_size: int,
    fill: tuple[int, int, int],
    max_width: int,
    *,
    min_size: int = 10,
    reference: str | None = None,
) -> None:
    """Center ``text`` at ``center``, shrinking the font to fit ``max_width``.

    With ``reference``, the font size is chosen to fit the reference instead
    and ``text`` only shrinks further when wider than the reference, so short
    values render at the same size as reference-length ones.
    """
    target = reference if reference is not None else text
    size = font_size
    while size > min_size:
        bbox = draw.textbbox((0, 0), target, font=load_font(size))
        if bbox[2] - bbox[0] <= max_width:
            break
        size -= 2
    while size > min_size:
        font = load_font(size)
        bbox = draw.textbbox((0, 0), text, font=font)
        if bbox[2] - bbox[0] <= max_width:
            _draw_centered(draw, center, text, font, fill)
            return
        size -= 2
    _draw_centered(draw, center, text, load_font(min_size), fill)


def _draw_fit_bottom(
    draw: ImageDraw.ImageDraw,
    cx: int,
    bottom: int,
    text: str,
    font_size: int,
    fill: tuple[int, int, int],
    max_width: int,
    *,
    min_size: int = 10,
) -> None:
    """Draw ``text`` bottom-aligned at ``bottom``, shrinking to fit ``max_width``."""
    size = font_size
    while size >= min_size:
        font = load_font(size)
        bbox = draw.textbbox((0, 0), text, font=font)
        if bbox[2] - bbox[0] <= max_width:
            break
        size -= 2
    font = load_font(size)
    bbox = draw.textbbox((0, 0), text, font=font)
    draw.text(
        (cx - (bbox[2] - bbox[0]) // 2 - bbox[0], bottom - (bbox[3] - bbox[1]) - bbox[1]),
        text,
        font=font,
        fill=fill,
    )


def _load_corner_icon(name: str, size: int) -> Image.Image | None:
    """Resolve and scale an app icon to fit in a ``size``x``size`` corner."""
    path = resolve_icon_path(name)
    if path is None:
        log.warning("widget icon %r not found in any search path", name)
        return None
    try:
        icon = _load_icon_image(str(path), size, "#FFFFFF")
    except (OSError, ValueError, ImportError) as exc:
        log.warning("failed to load widget icon %s: %s", path, exc)
        return None
    scale = min(size / icon.width, size / icon.height)
    w = max(1, round(icon.width * scale))
    h = max(1, round(icon.height * scale))
    return icon.resize((w, h), Image.Resampling.LANCZOS)


_COLOR_GRAY = (160, 160, 160)
_COLOR_GREEN = (0, 200, 80)
_COLOR_YELLOW = (240, 190, 0)
_COLOR_RED = (230, 60, 50)
_COLOR_BLUE = (90, 160, 220)
_COLOR_WHITE = (255, 255, 255)
_COLOR_TRACK = (50, 50, 50)


def _parse_time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _reset_color(expiry: datetime | None, now: datetime) -> tuple[int, int, int]:
    """Pip color for a banked reset expiry: red ≤ 3 days out, yellow ≤ 7, else white."""
    if expiry is None:
        return _COLOR_WHITE
    days = (expiry - now).total_seconds() / 86400
    if days <= 3:
        return _COLOR_RED
    if days <= 7:
        return _COLOR_YELLOW
    return _COLOR_WHITE


def _draw_reset_pips(
    draw: ImageDraw.ImageDraw,
    cx: int,
    y: int,
    count: int,
    expiries: list[datetime | None],
    now: datetime,
) -> None:
    """One pip per banked reset, colored by its expiry; more than three collapse to `×N`."""
    radius, gap = 5, 16
    shown = 1 if count > 3 else count
    label = f"×{count}" if count > 3 else ""
    font = load_font(18)
    label_width = 0
    if label:
        bbox = draw.textbbox((0, 0), label, font=font)
        label_width = int(bbox[2] - bbox[0]) + 6
    width = (shown - 1) * gap + 2 * radius + label_width
    x = cx - width // 2 + radius
    for index in range(shown):
        expiry = expiries[index] if index < len(expiries) else None
        draw.ellipse(
            [x - radius, y - radius, x + radius, y + radius],
            fill=_reset_color(expiry, now),
        )
        x += gap
    if label:
        bbox = draw.textbbox((0, 0), label, font=font)
        draw.text(
            (x - radius + 6 - bbox[0], y - (bbox[3] - bbox[1]) // 2 - bbox[1]),
            label,
            font=font,
            fill=_COLOR_WHITE,
        )


def _draw_bar(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    width: int,
    height: int,
    fraction: float,
    color: tuple[int, int, int],
) -> None:
    """Draw a vertical gauge filled from the bottom over a dark track."""
    draw.rectangle([x, y, x + width - 1, y + height - 1], fill=_COLOR_TRACK)
    filled = round(height * max(0.0, min(1.0, fraction)))
    if filled > 0:
        draw.rectangle([x, y + height - filled, x + width - 1, y + height - 1], fill=color)


def render_widget(
    widget: UsageWidget,
    providers: dict,
    *,
    status: FetchStatus = FetchStatus.OK,
    size: int = WIDGET_SIZE[0],
    padding: int = 20,
) -> bytes:
    """Render a single usage widget to a square PNG (default 196x196)."""
    img = Image.new("RGB", (size, size), (0, 0, 0))
    draw = ImageDraw.Draw(img)

    info = resolve_limit(providers, widget.provider, widget.account, widget.limit)
    http_status = resolve_http_status(providers, widget.provider, widget.account)
    auth_error = resolve_auth_error(providers, widget.provider, widget.account)
    timeout_error = resolve_timeout(providers, widget.provider, widget.account)
    label = widget.label or _default_label(widget)
    cx = size // 2
    max_width = size - 2 * padding

    icon = None
    if widget.icon:
        icon = _load_corner_icon(widget.icon, 40)

    label_width = max_width - (icon.width + 8 if icon is not None else 0)
    label_size = 28
    while label_size > 12 and draw.textlength(label, font=load_font(label_size)) > label_width:
        label_size -= 2
    font = load_font(label_size)
    bbox = draw.textbbox((0, 0), label, font=font)
    label_h = bbox[3] - bbox[1]
    icon_center = padding + icon.height // 2 if icon is not None else None
    label_y = icon_center - label_h // 2 - bbox[1] if icon_center is not None else padding - 4
    draw.text((padding, label_y), label, font=font, fill=(255, 255, 255))

    if icon is not None:
        img.paste(icon, (size - padding - icon.width, padding), icon)

    footer: str | None = None
    reference: str | None = None
    dials: tuple[float, float | None] | None = None
    pips: tuple[int, list[datetime | None]] | None = None
    if status is FetchStatus.TIMEOUT:
        pct = "TO"
        color = _COLOR_RED
    elif http_status is not None:
        pct = str(http_status)
        color = _COLOR_RED
    elif auth_error is not None:
        pct = "401"
        color = _COLOR_RED
    elif timeout_error:
        pct = "TO"
        color = _COLOR_RED
    elif info is None:
        if status is FetchStatus.ERROR:
            pct = "Err"
            color = _COLOR_RED
        else:
            pct = "n/a"
            color = _COLOR_GRAY
    elif info.remaining_amount is not None:
        pct, footer = _balance_parts(info.remaining_amount, info.currency)
        # "00M" is the widest 4-glyph form (2 digits + suffix), so any balance
        # of up to 3 glyphs after the symbol renders at the same font size.
        reference = f"{_balance_prefix(info.currency)}00M"
        color = _balance_color(info.remaining_amount, info.currency)
    else:
        percent = info.remaining_percent or 0.0
        pct = f"{percent:.0f}%"
        if percent >= 60:
            color = _COLOR_GREEN
        elif percent >= 30:
            color = _COLOR_YELLOW
        else:
            color = _COLOR_RED
        if widget.gauge != "none":
            dials = gauges(info, widget.limit)
        if widget.limit == "seven_day" and info.reset_credits > 0:
            parsed = [_parse_time(value) for value in info.reset_expiries]
            known = sorted(expiry for expiry in parsed if expiry is not None)
            pips = (info.reset_credits, known + [None] * (len(parsed) - len(known)))
    _draw_fit(draw, (cx, size // 2), pct, 56, color, max_width, reference=reference)

    if footer is None and info is not None and info.remaining_amount is None:
        footer = format_reset(info.reset_after_seconds)
    if footer is not None:
        _draw_fit_bottom(
            draw,
            cx,
            size - LABEL_BOTTOM_PADDING,
            footer,
            28,
            (180, 180, 180),
            max_width,
        )

    if dials is not None:
        usage_share, time_share = dials
        # Start below the label/icon row so the bars never crowd it.
        _draw_bar(draw, 5, 71, 11, 114, usage_share, color)
        if time_share is not None:
            _draw_bar(draw, size - 16, 71, 11, 114, time_share, _COLOR_BLUE)

    if pips is not None:
        _draw_reset_pips(draw, cx, round(size * 0.72), pips[0], pips[1], datetime.now(UTC))

    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
