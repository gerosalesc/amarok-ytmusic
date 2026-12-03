"""Tests for browser cookie conversion and header generation."""

from __future__ import annotations

import http.cookiejar

import pytest
from requests.structures import CaseInsensitiveDict
from ytmusicapi.auth.browser import is_browser

from amarok_ytmusic.auth import (
    AuthError,
    build_browser_headers_from_cookies,
    cookies_to_netscape,
    detect_browser_from_user_agent,
    detect_browsers,
    raw_cookie_header_to_netscape,
)


def test_build_browser_headers_passes_ytmusicapi_validation() -> None:
    headers = build_browser_headers_from_cookies(
        {"__Secure-3PAPISID": "abc123/test", "SID": "sidval"},
        authuser="0",
    )
    assert is_browser(CaseInsensitiveDict(headers))
    assert headers["authorization"].startswith("SAPISIDHASH ")
    assert "__Secure-3PAPISID=abc123/test" in headers["cookie"]
    assert headers["x-goog-authuser"] == "0"


def test_build_browser_headers_falls_back_from_sapisid() -> None:
    headers = build_browser_headers_from_cookies({"SAPISID": "legacy_sapisid"})
    assert is_browser(CaseInsensitiveDict(headers))
    assert "__Secure-3PAPISID=legacy_sapisid" in headers["cookie"]


def test_build_browser_headers_raises_without_session_cookie() -> None:
    with pytest.raises(AuthError):
        build_browser_headers_from_cookies({"CONSENT": "YES+1"})


def test_cookies_to_netscape_format() -> None:
    c = http.cookiejar.Cookie(
        version=0,
        name="__Secure-3PAPISID",
        value="tok123",
        port=None,
        port_specified=False,
        domain=".youtube.com",
        domain_specified=True,
        domain_initial_dot=True,
        path="/",
        path_specified=True,
        secure=True,
        expires=1893456000,
        discard=False,
        comment=None,
        comment_url=None,
        rest={},
    )
    txt = cookies_to_netscape([c])
    assert "# Netscape HTTP Cookie File" in txt
    assert ".youtube.com\tTRUE\t/\tTRUE\t1893456000\t__Secure-3PAPISID\ttok123" in txt


def test_raw_cookie_header_to_netscape() -> None:
    txt = raw_cookie_header_to_netscape("__Secure-3PAPISID=abc; SID=xyz")
    assert "__Secure-3PAPISID\tabc" in txt
    assert "SID\txyz" in txt


def test_verify_account_translates_logged_out_header_error(tmp_path) -> None:
    from unittest.mock import MagicMock
    from amarok_ytmusic.auth import AuthManager
    from amarok_ytmusic.config import SettingsStore

    store = SettingsStore(config_dir=tmp_path / "cfg")
    store.browser_auth_path.write_text('{"cookie": "x"}', encoding="utf-8")
    settings = store.load()
    settings.auth_mode = "browser"
    store.save(settings)

    auth = AuthManager(store)
    fake_yt = MagicMock()
    fake_yt.get_account_info.side_effect = KeyError(
        "Unable to find 'header' using path ['actions', 0, ...]"
    )
    auth.create_ytmusic = MagicMock(return_value=fake_yt)

    with pytest.raises(AuthError, match="session has expired"):
        auth.verify_account()


def test_detect_browser_from_user_agent() -> None:
    assert (
        detect_browser_from_user_agent(
            "Mozilla/5.0 (X11; Linux x86_64; rv:136.0) Gecko/20100101 Firefox/136.0"
        )
        == "firefox"
    )
    assert (
        detect_browser_from_user_agent(
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36",
            '"Chromium";v="134", "Not:A-Brand";v="24", "Google Chrome";v="134"',
        )
        == "chrome"
    )
    assert (
        detect_browser_from_user_agent(
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36",
            '"Chromium";v="134", "Not:A-Brand";v="24"',
        )
        == "chromium"
    )
    assert (
        detect_browser_from_user_agent(
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36 Edg/134.0.0.0"
        )
        == "edge"
    )
    assert (
        detect_browser_from_user_agent(
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36",
            '"Brave";v="134", "Chromium";v="134"',
        )
        == "brave"
    )
    assert (
        detect_browser_from_user_agent(
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36 Vivaldi/7.2"
        )
        == "vivaldi"
    )
    assert (
        detect_browser_from_user_agent(
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36 OPR/118.0.0.0"
        )
        == "opera"
    )
    assert detect_browser_from_user_agent("curl/8.12.1") == ""


def test_detect_browsers_finds_xdg_firefox_profile(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import amarok_ytmusic.auth as auth_mod

    xdg_firefox = tmp_path / ".config" / "mozilla" / "firefox"
    xdg_firefox.mkdir(parents=True)
    monkeypatch.setattr(auth_mod.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(auth_mod.shutil, "which", lambda _cmd: None)

    found = {b.id: b for b in detect_browsers()}
    assert "firefox" in found
    assert found["firefox"].available is True
    assert found["firefox"].profile_hint == str(xdg_firefox)
