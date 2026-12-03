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


def _make_cookie(name: str, value: str, expires: int | None) -> http.cookiejar.Cookie:
    return http.cookiejar.Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=".youtube.com",
        domain_specified=True,
        domain_initial_dot=True,
        path="/",
        path_specified=True,
        secure=True,
        expires=expires,
        discard=False,
        comment=None,
        comment_url=None,
        rest={},
    )


def test_build_browser_headers_and_netscape_strip_st_cookies() -> None:
    headers = build_browser_headers_from_cookies(
        {
            "__Secure-3PAPISID": "abc123/test",
            "SID": "sidval",
            "ST-deadbeef": "x" * 3000,
        }
    )
    assert "ST-deadbeef" not in headers["cookie"]
    assert "__Secure-3PAPISID=abc123/test" in headers["cookie"]
    assert "SID=sidval" in headers["cookie"]

    txt = raw_cookie_header_to_netscape("__Secure-3PAPISID=abc; ST-12345=huge; SID=xyz")
    assert "ST-12345" not in txt
    assert "__Secure-3PAPISID\tabc" in txt
    assert "SID\txyz" in txt


def test_authenticate_from_browser_filters_expired_and_st_and_verifies_before_saving(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import time
    from unittest.mock import MagicMock
    import amarok_ytmusic.auth as auth_mod
    from amarok_ytmusic.auth import AuthManager
    from amarok_ytmusic.config import SettingsStore

    now = int(time.time())
    jar = http.cookiejar.CookieJar()
    jar.set_cookie(_make_cookie("__Secure-3PAPISID", "sapisid_ok", now + 3600))
    jar.set_cookie(_make_cookie("SID", "session_zero", 0))
    jar.set_cookie(_make_cookie("LOGIN_INFO", "session_none", None))
    jar.set_cookie(_make_cookie("OLD_COOKIE", "expired_val", now - 60))
    jar.set_cookie(_make_cookie("ST-99999", "bloat_valid", now + 3600))
    jar.set_cookie(_make_cookie("ST-11111", "bloat_expired", now - 60))

    store = SettingsStore(config_dir=tmp_path / "cfg")
    auth = AuthManager(store)
    monkeypatch.setattr(auth, "_extract_browser_jar", lambda *a, **kw: jar)

    seen_auth_payloads: list[str] = []

    # 1. Failed verification must NOT persist files or set auth_mode="browser"
    def failing_ytmusic(auth: str = "", **_kwargs):
        seen_auth_payloads.append(auth)
        m = MagicMock()
        m.get_account_info.side_effect = RuntimeError("Connection reset by peer")
        return m

    monkeypatch.setattr(auth_mod, "YTMusic", failing_ytmusic)
    with pytest.raises(AuthError, match="Browser credentials could not be verified"):
        auth.authenticate_from_browser("firefox")

    assert not store.browser_auth_path.exists()
    assert not store.cookies_txt_path.exists()
    assert store.load().auth_mode == "none"

    # 2. Successful verification writes clean filtered browser.json and cookies.txt
    def ok_ytmusic(auth: str = "", **_kwargs):
        seen_auth_payloads.append(auth)
        m = MagicMock()
        m.get_account_info.return_value = {"accountName": "Test User", "channelHandle": "@test"}
        return m

    monkeypatch.setattr(auth_mod, "YTMusic", ok_ytmusic)
    info = auth.authenticate_from_browser("firefox")
    assert info["authenticated"] is True
    assert info["accountName"] == "Test User"
    assert store.load().auth_mode == "browser"

    saved_headers = json.loads(store.browser_auth_path.read_text(encoding="utf-8"))
    cookie_hdr = saved_headers["cookie"]
    assert "__Secure-3PAPISID=sapisid_ok" in cookie_hdr
    assert "SID=session_zero" in cookie_hdr
    assert "LOGIN_INFO=session_none" in cookie_hdr
    assert "OLD_COOKIE" not in cookie_hdr
    assert "ST-99999" not in cookie_hdr
    assert "ST-11111" not in cookie_hdr

    cookies_txt = store.cookies_txt_path.read_text(encoding="utf-8")
    assert "OLD_COOKIE" not in cookies_txt
    assert "ST-99999" not in cookies_txt
    assert "__Secure-3PAPISID" in cookies_txt
    assert "SID\tsession_zero" in cookies_txt


def test_create_ytmusic_self_heals_bloated_browser_json(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import amarok_ytmusic.auth as auth_mod
    from amarok_ytmusic.auth import AuthManager
    from amarok_ytmusic.config import SettingsStore

    store = SettingsStore(config_dir=tmp_path / "cfg")
    store.browser_auth_path.write_text(
        json.dumps(
            {
                "cookie": "__Secure-3PAPISID=ok; ST-abc=big; SID=yes; ST-def=huge",
                "authorization": "SAPISIDHASH 1_deadbeef",
            }
        ),
        encoding="utf-8",
    )
    settings = store.load()
    settings.auth_mode = "browser"
    store.save(settings)

    called_with: list[str] = []
    monkeypatch.setattr(auth_mod, "YTMusic", lambda path: called_with.append(path) or object())

    auth = AuthManager(store)
    auth.create_ytmusic()

    assert called_with == [str(store.browser_auth_path)]
    healed = json.loads(store.browser_auth_path.read_text(encoding="utf-8"))
    assert healed["cookie"] == "__Secure-3PAPISID=ok; SID=yes"
