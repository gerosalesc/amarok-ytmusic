"""Unit tests for StreamResolver (caching, deduplication, format validation, and cookie fallback)."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from typing import Any

import pytest

from amarok_ytmusic.auth import AuthManager
from amarok_ytmusic.config import SettingsStore
from amarok_ytmusic.stream_resolver import StreamResolutionError, StreamResolver


async def test_stream_resolver_rejects_invalid_video_id(tmp_path: Path) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    resolver = StreamResolver(AuthManager(store))

    with pytest.raises(StreamResolutionError, match="Invalid YouTube video ID"):
        await resolver.resolve("bad id/../../etc")


async def test_stream_resolver_falls_back_when_first_attempt_returns_storyboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    store.cookies_txt_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    resolver = StreamResolver(AuthManager(store))

    # Pretend a JS runtime exists so it tries cookies=True first, then cookies=False
    monkeypatch.setattr(StreamResolver, "_has_js_runtime", staticmethod(lambda: True))

    calls: list[bool] = []

    class FakeYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.use_cookies = "cookiefile" in opts

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            calls.append(self.use_cookies)
            if self.use_cookies:
                # Simulate EJS failure returning only storyboard images
                return {
                    "id": "c3UzLS2eDzI",
                    "url": "https://i.ytimg.com/sb/c3UzLS2eDzI/storyboard.mhtml",
                    "ext": "mhtml",
                    "acodec": "none",
                }
            return {
                "id": "c3UzLS2eDzI",
                "title": "Lounge Jungle",
                "url": "https://googlevideo.example/audio.webm",
                "ext": "webm",
                "acodec": "opus",
                "filesize": 2574017,
                "abr": 128.0,
                "http_headers": {"User-Agent": "TestUA"},
            }

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)

    resolved = await resolver.resolve("c3UzLS2eDzI")
    assert calls == [True, False]
    assert resolved.video_id == "c3UzLS2eDzI"
    assert resolved.content_type == "audio/webm"
    assert resolved.content_length == 2574017

    # Second call should hit cache without invoking YoutubeDL again
    resolved_cached = await resolver.resolve("c3UzLS2eDzI")
    assert resolved_cached.url == resolved.url
    assert len(calls) == 2

    # force_refresh=True should re-extract
    await resolver.resolve("c3UzLS2eDzI", force_refresh=True)
    assert len(calls) == 4


async def test_stream_resolver_deduplicates_concurrent_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    resolver = StreamResolver(AuthManager(store))

    extract_count = 0

    def slow_resolve_sync(video_id: str):
        nonlocal extract_count
        extract_count += 1
        import time

        time.sleep(0.05)
        from amarok_ytmusic.stream_resolver import ResolvedStream

        return ResolvedStream(
            video_id=video_id,
            url="https://googlevideo.example/dedup.webm",
            content_type="audio/webm",
            expires_at=time.time() + 3600,
        )

    monkeypatch.setattr(resolver, "_resolve_sync", slow_resolve_sync)

    r1, r2, r3 = await asyncio.gather(
        resolver.resolve("dQw4w9WgXcQ"),
        resolver.resolve("dQw4w9WgXcQ"),
        resolver.resolve("dQw4w9WgXcQ"),
    )
    assert extract_count == 1
    assert r1.url == r2.url == r3.url


async def test_stream_resolver_forces_ipv4_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    resolver = StreamResolver(AuthManager(store))
    seen_opts: list[dict[str, Any]] = []

    class FakeYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            seen_opts.append(dict(opts))

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            return {
                "id": "dQw4w9WgXcQ",
                "title": "Test",
                "url": "https://googlevideo.example/audio.webm",
                "ext": "webm",
                "acodec": "opus",
            }

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.delenv("AMAROK_YTMUSIC_ALLOW_IPV6", raising=False)

    await resolver.resolve("dQw4w9WgXcQ")
    assert seen_opts[-1].get("source_address") == "0.0.0.0"

    monkeypatch.setenv("AMAROK_YTMUSIC_ALLOW_IPV6", "1")
    await resolver.resolve("dQw4w9WgXcQ", force_refresh=True)
    assert "source_address" not in seen_opts[-1]


async def test_stream_resolver_does_not_overwrite_cookies_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    original_cookies = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1893456000\tSID\ttest_sid\n"
    store.cookies_txt_path.write_text(original_cookies, encoding="utf-8")
    resolver = StreamResolver(AuthManager(store))
    monkeypatch.setattr(StreamResolver, "_has_js_runtime", staticmethod(lambda: True))

    seen_cookiefiles: list[Any] = []

    class FakeYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.opts = opts
            seen_cookiefiles.append(opts.get("cookiefile"))

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, *args: Any) -> None:
            cf = self.opts.get("cookiefile")
            if isinstance(cf, io.StringIO):
                cf.seek(0)
                cf.write("# MUTATED BY YT-DLP\n")
                cf.truncate()

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            return {
                "id": "dQw4w9WgXcQ",
                "title": "Test",
                "url": "https://googlevideo.example/audio.webm",
                "ext": "webm",
                "acodec": "opus",
            }

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)

    await resolver.resolve("dQw4w9WgXcQ")
    assert len(seen_cookiefiles) == 1
    assert isinstance(seen_cookiefiles[0], io.StringIO)
    assert store.cookies_txt_path.read_text(encoding="utf-8") == original_cookies


async def test_stream_resolver_cools_down_cookies_after_bot_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    store.cookies_txt_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    resolver = StreamResolver(AuthManager(store))
    monkeypatch.setattr(StreamResolver, "_has_js_runtime", staticmethod(lambda: True))

    calls: list[tuple[bool, bool]] = []

    class FakeYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.use_cookies = "cookiefile" in opts
            self.fast_tv = "extractor_args" in opts

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            calls.append((self.use_cookies, self.fast_tv))
            if self.use_cookies:
                raise RuntimeError("ERROR: [youtube] xyz: Sign in to confirm you’re not a bot.")
            return {
                "id": "dQw4w9WgXcQ",
                "title": "Test",
                "url": "https://googlevideo.example/audio.webm",
                "ext": "webm",
                "acodec": "opus",
            }

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)

    # First track hits bot check on (True, True), skips (True, False), and succeeds on (False, False)
    await resolver.resolve("dQw4w9WgXcQ")
    assert calls == [(True, True), (False, False)]

    # Next track skips cookies immediately during cooldown
    calls.clear()
    await resolver.resolve("5gXrbaDHMrM")
    assert calls == [(False, False)]

    # Clearing cache resets cooldown and retries cookies again
    resolver.clear_cache()
    calls.clear()
    await resolver.resolve("UztXN2rKQNc")
    assert calls == [(True, True), (False, False)]


async def test_stream_resolver_offline_cooldown_fast_skips_subsequent_tracks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    store.cookies_txt_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    resolver = StreamResolver(AuthManager(store))
    monkeypatch.setattr(StreamResolver, "_has_js_runtime", staticmethod(lambda: True))

    ydl_calls = 0

    class OfflineYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> OfflineYDL:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            nonlocal ydl_calls
            ydl_calls += 1
            raise RuntimeError("ERROR: Unable to download webpage: <urlopen error [Errno -3] Temporary failure in name resolution>")

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", OfflineYDL)

    # First track breaks immediately after 1 attempt and activates offline fast-skip
    with pytest.raises(StreamResolutionError):
        await resolver.resolve("OffVid00001")
    assert ydl_calls == 1

    # Second track fast-skips immediately without invoking YoutubeDL at all
    with pytest.raises(StreamResolutionError, match="offline fast-skip active"):
        await resolver.resolve("OffVid00002")
    assert ydl_calls == 1

    # Clearing cache resets offline cooldown
    resolver.clear_cache()
    with pytest.raises(StreamResolutionError):
        await resolver.resolve("OffVid00003")
    assert ydl_calls == 2


async def test_stream_resolver_unplayable_negative_cache_and_short_circuit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    store.cookies_txt_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    resolver = StreamResolver(AuthManager(store))
    monkeypatch.setattr(StreamResolver, "_has_js_runtime", staticmethod(lambda: True))

    calls: list[tuple[bool, bool]] = []

    class UnavailableYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.use_cookies = "cookiefile" in opts
            self.fast_tv = "extractor_args" in opts

        def __enter__(self) -> UnavailableYDL:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            calls.append((self.use_cookies, self.fast_tv))
            raise RuntimeError("ERROR: [youtube] BadTrackId1: This video is unavailable")

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", UnavailableYDL)

    # Tries (True, True) and (False, False), then short-circuits before redundant (True, False)
    with pytest.raises(StreamResolutionError):
        await resolver.resolve("BadTrackId1")
    assert calls == [(True, True), (False, False)]

    # Second resolve hits negative cache without calling YoutubeDL
    calls.clear()
    with pytest.raises(StreamResolutionError, match="fast-skipping"):
        await resolver.resolve("BadTrackId1")
    assert calls == []

    # force_refresh=True bypasses negative cache
    with pytest.raises(StreamResolutionError):
        await resolver.resolve("BadTrackId1", force_refresh=True)
    assert calls == [(True, True), (False, False)]

    # clear_cache() clears negative cache too
    resolver.clear_cache()
    calls.clear()
    with pytest.raises(StreamResolutionError):
        await resolver.resolve("BadTrackId1")
    assert calls == [(True, True), (False, False)]


async def test_stream_resolver_reports_session_issue_only_on_cookie_bot_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    store.cookies_txt_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    auth = AuthManager(store)
    auth.is_authenticated = lambda: True  # type: ignore[method-assign]

    reported: list[str] = []
    resolver = StreamResolver(auth, on_session_issue=reported.append)
    monkeypatch.setattr(StreamResolver, "_has_js_runtime", staticmethod(lambda: True))

    mode = "offline"

    class SelectiveYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.use_cookies = "cookiefile" in opts

        def __enter__(self) -> SelectiveYDL:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            if mode == "offline":
                raise RuntimeError("ERROR: Temporary failure in name resolution")
            if mode == "unavailable":
                raise RuntimeError("ERROR: [youtube] deadbeef123: This video is unavailable")
            if self.use_cookies:
                raise RuntimeError("ERROR: [youtube] bot123456: Sign in to confirm you’re not a bot.")
            return {
                "id": "bot123456",
                "title": "Fallback Audio",
                "url": "https://googlevideo.example/fallback.webm",
                "ext": "webm",
                "acodec": "opus",
            }

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", SelectiveYDL)

    with pytest.raises(StreamResolutionError):
        await resolver.resolve("off111111")
    assert reported == []

    resolver.clear_cache()
    mode = "unavailable"
    with pytest.raises(StreamResolutionError):
        await resolver.resolve("deadbeef123")
    assert reported == []

    resolver.clear_cache()
    mode = "bot"
    resolved = await resolver.resolve("bot123456")
    assert resolved.video_id == "bot123456"
    assert len(reported) == 1
    assert "not a bot" in reported[0].lower()
