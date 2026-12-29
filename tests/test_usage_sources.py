import json
import time

import pytest

from ulanzi_niri import ai_usage
from ulanzi_niri.ai_usage import _HTTPStatusError

REAL_RUN_CLI = ai_usage._run_cli  # captured before conftest replaces it
FUTURE = "2099-01-01T00:00:00Z"
CLAUDE_USAGE = {"five_hour": {"utilization": 25, "resets_at": FUTURE}}


@pytest.fixture
def api(monkeypatch, tmp_path):
    """Answer by bearer token; tokens not listed are rejected with 401."""
    monkeypatch.setattr(ai_usage.Path, "home", lambda: tmp_path)
    accepted: dict[str, dict] = {}
    seen: list[str] = []

    def request(url, token, _timeout, *, extra_headers=None):
        seen.append(token)
        if token not in accepted:
            raise _HTTPStatusError(401, f"HTTP 401 from {url}: denied")
        return accepted[token]

    monkeypatch.setattr(ai_usage, "_request_json", request)
    return accepted, seen


def _claude_file(home, token):
    path = home / ".claude" / ".credentials.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"claudeAiOauth": {"accessToken": token}}))


def _keychain(token, expires_at):
    return json.dumps({"claudeAiOauth": {"accessToken": token, "expiresAt": expires_at * 1000}})


def test_claude_prefers_cli_then_pi_then_omp(api, cli_calls, tmp_path):
    accepted, seen = api
    accepted.update(dict.fromkeys(("cli", "pi", "omp"), CLAUDE_USAGE))
    cli_calls["omp", "token", "anthropic"] = "omp"
    ai_usage._fetch_claude(5)
    cli_calls["pi", "auth", "print-bearer-token", "--provider", "anthropic"] = "pi"
    ai_usage._fetch_claude(5)
    _claude_file(tmp_path, "cli")
    ai_usage._fetch_claude(5)
    assert seen == ["omp", "pi", "cli"]


def test_rejected_pi_token_falls_back_to_omp(api, cli_calls):
    accepted, seen = api
    accepted["omp"] = CLAUDE_USAGE
    cli_calls["pi",] = "revoked"
    cli_calls["omp",] = "omp"
    result = ai_usage._fetch_claude(5)
    assert result["accounts"][0]["limits"]["five_hour"]["remaining_percent"] == 75
    assert seen == ["revoked", "omp"]


def test_rate_limit_does_not_try_other_logins(monkeypatch, api, cli_calls):
    cli_calls["pi",] = "pi"
    cli_calls["omp",] = "omp"
    tokens = []

    def limited(url, token, _timeout, *, extra_headers=None):
        tokens.append(token)
        raise _HTTPStatusError(429, f"rate limited: HTTP 429 from {url}")

    monkeypatch.setattr(ai_usage, "_request_json", limited)
    assert "HTTP 429" in ai_usage._fetch_claude(5)["error"]
    assert tokens == ["pi"]


def test_no_login_is_reported_as_auth_missing(api):
    assert ai_usage._fetch_claude(5)["error"].startswith("auth missing")
    assert ai_usage._fetch_codex(5)["error"].startswith("auth missing")


def test_claude_reads_macos_keychain(macos_host, api, cli_calls):
    accepted, seen = api
    accepted["keychain"] = CLAUDE_USAGE
    cli_calls["security",] = _keychain("keychain", time.time() + 3600)
    assert "accounts" in ai_usage._fetch_claude(5)
    assert seen == ["keychain"]


def test_expired_keychain_login_falls_back_to_pi(macos_host, api, cli_calls):
    accepted, seen = api
    accepted["pi"] = CLAUDE_USAGE
    cli_calls["security",] = _keychain("keychain", time.time() - 1)
    cli_calls["pi",] = "pi"
    assert "accounts" in ai_usage._fetch_claude(5)
    assert seen == ["pi"]


def test_codex_from_pi(api, cli_calls):
    accepted, _ = api
    accepted["pi"] = {
        "rate_limit": {
            "primary_window": {
                "limit_window_seconds": 604800, "used_percent": 12, "reset_at": 4070908800,
            }
        }
    }
    cli_calls["pi", "auth", "print-bearer-token", "--provider", "openai-codex"] = "pi"
    limits = ai_usage._fetch_codex(5)["accounts"][0]["limits"]
    assert limits["seven_day"]["remaining_percent"] == 88


def test_agy_usage(cli_calls):
    buckets = [
        {"window": "weekly", "remaining_fraction": 0.84, "reset_time": FUTURE},
        {"window": "5h", "remaining_fraction": 0.5, "reset_time": FUTURE},
    ]
    groups = [{"name": "Third-Party", "buckets": []}, {"name": "Gemini", "buckets": buckets}]
    cli_calls["agy", "usage"] = json.dumps({"command": {"data": {"groups": groups}}})
    limits = ai_usage._fetch_agy(5)["accounts"][0]["limits"]
    assert limits["weekly"]["remaining_percent"] == pytest.approx(84)
    assert limits["five_hour"]["remaining_percent"] == pytest.approx(50)


@pytest.mark.parametrize("output", ["not json", "[]", '{"command": null}'])
def test_agy_unrecognized_output(cli_calls, output):
    cli_calls["agy",] = output
    assert ai_usage._fetch_agy(5)["error"].startswith("request failed")


@pytest.mark.parametrize("has_seat", [True, False])
def test_radius_usage(monkeypatch, cli_calls, has_seat):
    cli_calls["pi", "auth", "print-bearer-token", "--provider", "radius"] = "radius-token"
    seats = [{"principal_id": "other", "allowance": 10, "used": 9}]
    if has_seat:
        seats.append({"principal_id": "me", "allowance": 40, "used": 10})
    billing = f"{ai_usage._RADIUS_GATEWAY}/v1/organizations/org/billing"
    responses = {
        f"{ai_usage._RADIUS_GATEWAY}/v1/context": {
            "actor": {"principal_id": "me"}, "organization": {"id": "org"},
        },
        f"{billing}/balance": {"currency": "USD", "balance": {"available": 15.5}},
        f"{billing}/membership": {
            "membership": {"current_period_end": FUTURE}, "seats": seats,
        },
    }
    monkeypatch.setattr(ai_usage, "_request_json", lambda url, _token, _timeout: responses[url])
    limits = ai_usage._fetch_radius(5)["accounts"][0]["limits"]
    assert limits["balance"] == {"remaining_amount": 15.5, "currency": "USD"}
    assert ("monthly" in limits) == has_seat
    if has_seat:
        assert limits["monthly"]["remaining_percent"] == 75


def test_cli_gets_configured_proxy(monkeypatch, tmp_path):
    tool = tmp_path / "tool"
    tool.write_text('#!/bin/sh\necho "$HTTPS_PROXY|$NO_PROXY"\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("NO_PROXY", "*")
    token = ai_usage._http_proxy.set("http://127.0.0.1:7890")
    try:
        assert REAL_RUN_CLI(["tool"], 5) == "http://127.0.0.1:7890|"
    finally:
        ai_usage._http_proxy.reset(token)
