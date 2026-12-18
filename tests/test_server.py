"""Tests for FastAPI Web Auth API and Range-capable /stream proxy."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from amarok_ytmusic.config import SettingsStore
from amarok_ytmusic.server import create_app
from amarok_ytmusic.stream_resolver import ResolvedStream


def test_web_ui_and_status_endpoints(tmp_path: Path) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    app.state.catalog.rate_track = MagicMock(return_value={"ok": True, "videoId": "5gXrbaDHMrM", "rating": "LIKE"})
    app.state.catalog.get_track_lyrics = MagicMock(
        return_value={"videoId": "5gXrbaDHMrM", "found": True, "lyrics": "La la la", "source": "Musixmatch"}
    )

    with TestClient(app) as client:
        r_html = client.get("/")
        assert r_html.status_code == 200
        assert "Amarok × YouTube Music" in r_html.text

        r_status = client.get("/api/status")
        assert r_status.status_code == 200
        body = r_status.json()
        assert body["authenticated"] is False
        assert body["audioQuality"] == "best"
        assert body["scrobbleHistory"] is True

        r_set = client.post("/api/settings", json={"audio_quality": "m4a", "scrobble_history": False})
        assert r_set.status_code == 200
        assert store.load().audio_quality == "m4a"
        assert store.load().scrobble_history is False

        r_rate = client.post("/api/tracks/5gXrbaDHMrM/rate", json={"rating": "LIKE"})
        assert r_rate.status_code == 200
        assert r_rate.json()["rating"] == "LIKE"

        r_lyrics = client.get("/api/tracks/5gXrbaDHMrM/lyrics")
        assert r_lyrics.status_code == 200
        assert r_lyrics.json()["found"] is True
        assert r_lyrics.json()["lyrics"] == "La la la"


def test_stream_proxy_supports_range_and_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    settings = store.load()
    settings.auto_import_metadata = False
    settings.auto_import_collection = False
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    fake_audio = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

    async def fake_resolve(video_id: str, force_refresh: bool = False) -> ResolvedStream:
        return ResolvedStream(
            video_id=video_id,
            url="https://mock-googlevideo.local/audio.webm",
            content_type="audio/webm",
            content_length=len(fake_audio),
            http_headers={"User-Agent": "TestAgent"},
            expires_at=9999999999.0,
        )

    app.state.resolver.resolve = AsyncMock(side_effect=fake_resolve)

    # Patch httpx.AsyncClient.send to serve fake_audio with HTTP Range support
    async def mock_send(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs
    ) -> httpx.Response:
        rng = request.headers.get("range")
        if rng and rng.startswith("bytes="):
            start_s, end_s = rng.replace("bytes=", "").split("-")
            start = int(start_s)
            end = int(end_s) if end_s else len(fake_audio) - 1
            chunk = fake_audio[start : end + 1]
            return httpx.Response(
                206,
                content=b"" if request.method == "HEAD" else chunk,
                headers={
                    "Content-Type": "audio/webm",
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {start}-{end}/{len(fake_audio)}",
                    "Content-Length": str(len(chunk)),
                },
                request=request,
            )
        return httpx.Response(
            200,
            content=b"" if request.method == "HEAD" else fake_audio,
            headers={
                "Content-Type": "audio/webm",
                "Accept-Ranges": "bytes",
                "Content-Length": str(len(fake_audio)),
            },
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", mock_send)

    with TestClient(app) as client:
        # HEAD probe (used by GStreamer souphttpsrc)
        r_head = client.head("/stream/dQw4w9WgXcQ")
        assert r_head.status_code == 200
        assert r_head.headers["accept-ranges"] == "bytes"
        assert r_head.headers["content-length"] == str(len(fake_audio))

        # Full GET
        r_full = client.get("/stream/dQw4w9WgXcQ")
        assert r_full.status_code == 200
        assert r_full.content == fake_audio

        # Byte-Range GET (seeking in Amarok)
        r_range = client.get("/stream/dQw4w9WgXcQ", headers={"Range": "bytes=10-19"})
        assert r_range.status_code == 206
        assert r_range.content == fake_audio[10:20]
        assert r_range.headers["content-range"] == f"bytes 10-19/{len(fake_audio)}"


def test_stream_proxy_retries_on_upstream_403(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    settings = store.load()
    settings.auto_import_metadata = False
    settings.auto_import_collection = False
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    resolve_calls: list[bool] = []

    async def fake_resolve(video_id: str, force_refresh: bool = False) -> ResolvedStream:
        resolve_calls.append(force_refresh)
        url = (
            "https://mock-googlevideo.local/fresh.webm"
            if force_refresh
            else "https://mock-googlevideo.local/expired.webm"
        )
        return ResolvedStream(
            video_id=video_id,
            url=url,
            content_type="audio/webm",
            content_length=4,
            expires_at=9999999999.0,
        )

    app.state.resolver.resolve = AsyncMock(side_effect=fake_resolve)

    async def mock_send(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs
    ) -> httpx.Response:
        if "expired.webm" in str(request.url):
            return httpx.Response(403, content=b"", request=request)
        return httpx.Response(
            200,
            content=b"OK!!",
            headers={"Content-Type": "audio/webm", "Content-Length": "4"},
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", mock_send)

    with TestClient(app) as client:
        r = client.get("/stream/dQw4w9WgXcQ")
        assert r.status_code == 200
        assert r.content == b"OK!!"
        assert resolve_calls[-1] is True
        assert False in resolve_calls


def test_stream_proxy_assembles_multiple_upstream_range_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import amarok_ytmusic.server as server_mod

    monkeypatch.setattr(server_mod, "UPSTREAM_RANGE_CHUNK", 10)
    store = SettingsStore(config_dir=tmp_path / "cfg")
    settings = store.load()
    settings.auto_import_metadata = False
    settings.auto_import_collection = False
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    fake_audio = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

    async def fake_resolve(video_id: str, force_refresh: bool = False) -> ResolvedStream:
        return ResolvedStream(
            video_id=video_id,
            url="https://mock-googlevideo.local/chunked.webm",
            content_type="audio/webm",
            content_length=len(fake_audio),
            expires_at=9999999999.0,
        )

    app.state.resolver.resolve = AsyncMock(side_effect=fake_resolve)
    seen_ranges: list[str] = []

    async def mock_send(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs
    ) -> httpx.Response:
        rng = request.headers.get("range", "")
        seen_ranges.append(rng)
        start_s, end_s = rng.replace("bytes=", "").split("-")
        start, end = int(start_s), int(end_s)
        chunk = fake_audio[start : end + 1]
        return httpx.Response(
            206,
            content=chunk,
            headers={
                "Content-Type": "audio/webm",
                "Content-Range": f"bytes {start}-{end}/{len(fake_audio)}",
                "Content-Length": str(len(chunk)),
            },
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", mock_send)

    with TestClient(app) as client:
        r = client.get("/stream/dQw4w9WgXcQ")
        assert r.status_code == 200
        assert r.content == fake_audio
        assert seen_ranges == ["bytes=0-9", "bytes=10-19", "bytes=20-29", "bytes=30-35"]


def test_stream_proxy_returns_silent_wav_for_amarok_on_unavailable_track(tmp_path: Path) -> None:
    from amarok_ytmusic.stream_resolver import StreamResolutionError

    store = SettingsStore(config_dir=tmp_path / "cfg")
    settings = store.load()
    settings.auto_import_metadata = False
    settings.auto_import_collection = False
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)
    app.state.resolver.resolve = AsyncMock(side_effect=StreamResolutionError("Region blocked"))

    with TestClient(app) as client:
        # Normal HTTP clients still get 404
        r_curl = client.get("/stream/hhWxbqD45EM", headers={"User-Agent": "curl/8.0"})
        assert r_curl.status_code == 404

        # Amarok / GStreamer gets a valid 120ms silent WAV so GStreamer hits clean EOS and skips without wedging
        r_amarok = client.get("/stream/hhWxbqD45EM", headers={"User-Agent": "Amarok/3.3.3"})
        assert r_amarok.status_code == 200
        assert r_amarok.headers["content-type"] == "audio/wav"
        assert r_amarok.content[:4] == b"RIFF"
        assert r_amarok.content[8:12] == b"WAVE"

        r_gst = client.get(
            "/stream/hhWxbqD45EM",
            headers={"User-Agent": "GStreamer souphttpsrc 1.24.0", "Range": "bytes=0-11"},
        )
        assert r_gst.status_code == 206
        assert r_gst.content == r_amarok.content[:12]


def test_rate_track_with_amarok_star_scale_updates_cache_and_now_playing(tmp_path: Path) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)
    app.state.catalog.rate_track = MagicMock(return_value={"ok": True, "videoId": "RJRl5zKyEls", "rating": "LIKE"})

    with TestClient(app) as client:
        # Rate 4 stars (8/10) from the Amarok Current Track applet
        r = client.post("/api/tracks/RJRl5zKyEls/rate", json={"amarok_rating": 8})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["amarokRating"] == 8
        assert body["rating"] == "LIKE"

        cached = app.state.metadata_store.get_track("RJRl5zKyEls")
        assert cached is not None
        assert cached.effective_amarok_rating() == 8
        assert cached.like_status == "LIKE"

        # Rate 3 stars (6/10) -> preserves 6/10 locally and maps to INDIFFERENT on YT Music
        r2 = client.post("/api/tracks/RJRl5zKyEls/rate", json={"amarok_rating": 6})
        assert r2.status_code == 200
        assert r2.json()["amarokRating"] == 6
        assert r2.json()["rating"] == "INDIFFERENT"


def _make_synthetic_m4a(path: Path, video_id: str = "Ki7GrRTNYfU", title: str = "Engaña") -> Path:
    """Create a valid minimal MP4/M4A file tagged with mutagen (contains moov/udta/meta/ilst)."""
    import struct
    from mutagen.mp4 import MP4

    def box(btype: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), btype) + payload

    ftyp = box(b"ftyp", b"M4A \x00\x00\x00\x00M4A isommp42")
    mvhd = box(b"mvhd", b"\x00" * 100)
    mdhd = box(b"mdhd", b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, 44100, 44100 * 180) + b"\x00\x00\x00\x00")
    hdlr = box(b"hdlr", b"\x00" * 8 + b"soun" + b"\x00" * 12 + b"SoundHandler\x00")
    esds = box(
        b"esds",
        b"\x00\x00\x00\x00\x03\x19\x00\x01\x00\x04\x11\x40\x15\x00\x00\x00\x00\x01\xf4\x00\x00\x01\xf4\x00\x05\x02\x12\x10\x06\x01\x02",
    )
    mp4a = box(
        b"mp4a",
        b"\x00" * 6
        + struct.pack(">H", 1)
        + b"\x00" * 8
        + struct.pack(">HH", 2, 16)
        + b"\x00" * 4
        + struct.pack(">I", 44100 << 16)
        + esds,
    )
    stsd = box(b"stsd", b"\x00\x00\x00\x00" + struct.pack(">I", 1) + mp4a)
    stco = box(b"stco", b"\x00\x00\x00\x00" + struct.pack(">I", 0))
    stbl = box(b"stbl", stsd + stco)
    minf = box(b"minf", stbl)
    mdia = box(b"mdia", mdhd + hdlr + minf)
    trak = box(b"trak", mdia)
    moov = box(b"moov", mvhd + trak)
    mdat = box(b"mdat", b"\x00" * 2048)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(ftyp + moov + mdat)
    m = MP4(str(path))
    m.add_tags()
    m.tags["\xa9nam"] = [title]
    m.tags["\xa9ART"] = ["Gustavo Cerati"]
    m.tags["\xa9alb"] = ["Bocanada"]
    m.tags["\xa9cmt"] = [f"ytmusic:{video_id}"]
    m.save()
    return path


def test_stream_serves_local_offline_cache_first_with_mp4_tag_masking(tmp_path: Path) -> None:
    from mutagen.mp4 import MP4
    from amarok_ytmusic.metadata_store import CachedTrack
    from amarok_ytmusic.server import _find_mp4_tag_box_type_offsets
    from amarok_ytmusic.stream_resolver import StreamResolutionError

    store = SettingsStore(config_dir=tmp_path / "cfg")
    cache_dir = tmp_path / "offline_cache"
    settings = store.load()
    settings.collection_dir = str(cache_dir)
    store.save(settings)

    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)
    # Simulate completely offline environment: resolver must NEVER be called for cached tracks
    app.state.resolver.resolve = AsyncMock(side_effect=StreamResolutionError("Offline — no network"))

    m4a_path = _make_synthetic_m4a(cache_dir / "Gustavo Cerati" / "Bocanada" / "Engaña.m4a", "Ki7GrRTNYfU", "Engaña")
    raw_disk_bytes = m4a_path.read_bytes()
    udta_offsets = _find_mp4_tag_box_type_offsets(m4a_path)
    assert len(udta_offsets) >= 1
    udta_off = udta_offsets[0]
    assert raw_disk_bytes[udta_off : udta_off + 4] == b"udta"

    app.state.metadata_store.upsert_metadata(
        CachedTrack(
            video_id="Ki7GrRTNYfU",
            title="Engaña",
            artist="Gustavo Cerati",
            album="Bocanada",
            local_file_path=str(m4a_path),
        )
    )

    with TestClient(app) as client:
        # HEAD works offline with exact file length and cache HIT header
        r_head = client.head("/stream/Ki7GrRTNYfU")
        assert r_head.status_code == 200
        assert r_head.headers["x-amarok-ytmusic-cache"] == "HIT"
        assert r_head.headers["content-type"] == "audio/mp4"
        assert int(r_head.headers["content-length"]) == len(raw_disk_bytes)

        # Full GET serves local file with udta masked as 'free' (no tags emitted to GStreamer!)
        r_full = client.get("/stream/Ki7GrRTNYfU")
        assert r_full.status_code == 200
        assert r_full.headers["x-amarok-ytmusic-cache"] == "HIT"
        assert len(r_full.content) == len(raw_disk_bytes)
        assert r_full.content[udta_off : udta_off + 4] == b"free"

        # Verify streamed M4A is valid MP4 with 0 embedded tags while disk file still keeps full tags
        streamed_tmp = tmp_path / "streamed.m4a"
        streamed_tmp.write_bytes(r_full.content)
        streamed_mp4 = MP4(str(streamed_tmp))
        assert streamed_mp4.info.length == pytest.approx(180.0, abs=0.5)
        assert streamed_mp4.tags is None
        assert MP4(str(m4a_path)).tags["\xa9nam"] == ["Engaña"]

        # Partial Range request slicing directly across the middle of the 4-byte udta box type
        r_slice = client.get(
            "/stream/Ki7GrRTNYfU",
            headers={"Range": f"bytes={udta_off + 1}-{udta_off + 2}"},
        )
        assert r_slice.status_code == 206
        assert r_slice.content == b"re"

        # Invalid range returns 416
        r_bad = client.get("/stream/Ki7GrRTNYfU", headers={"Range": f"bytes={len(raw_disk_bytes) + 10}-"})
        assert r_bad.status_code == 416

        # Upstream resolver was never touched
        app.state.resolver.resolve.assert_not_called()


def test_settings_validates_and_migrates_collection_dir(tmp_path: Path) -> None:
    from amarok_ytmusic.metadata_store import CachedTrack

    store = SettingsStore(config_dir=tmp_path / "cfg")
    old_dir = tmp_path / "cache_old"
    new_dir = tmp_path / "cache_new"
    settings = store.load()
    settings.collection_dir = str(old_dir)
    store.save(settings)

    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)
    old_file = _make_synthetic_m4a(old_dir / "Artist A" / "Album B" / "Song C.m4a", "VidMigrate01", "Song C")
    app.state.metadata_store.upsert_metadata(
        CachedTrack(
            video_id="VidMigrate01",
            title="Song C",
            artist="Artist A",
            album="Album B",
            local_file_path=str(old_file),
        )
    )

    # Reject a regular file path as collection_dir
    not_a_dir = tmp_path / "regular_file.txt"
    not_a_dir.write_text("hi", encoding="utf-8")

    with TestClient(app) as client:
        r_err = client.post("/api/settings", json={"collection_dir": str(not_a_dir)})
        assert r_err.status_code == 400

        # Migrate to new_dir
        r_mig = client.post(
            "/api/settings",
            json={"collection_dir": str(new_dir), "migrate_collection": True, "max_collection_cache_mb": 0},
        )
        assert r_mig.status_code == 200
        body = r_mig.json()
        assert body["collectionDir"] == str(new_dir)
        assert body["maxCollectionCacheMb"] == 0
        assert body["migration"]["moved"] == 1
        assert body["migration"]["errors"] == 0

        expected_new = new_dir / "Artist A" / "Album B" / "Song C.m4a"
        assert expected_new.is_file()
        assert not old_file.exists()
        # Empty artist/album subdirs cleaned up
        assert not (old_dir / "Artist A").exists()

        updated = app.state.metadata_store.get_track("VidMigrate01")
        assert updated is not None
        assert updated.local_file_path == str(expected_new)

        # Streaming immediately serves from migrated path offline
        r_stream = client.head("/stream/VidMigrate01")
        assert r_stream.status_code == 200
        assert r_stream.headers["x-amarok-ytmusic-cache"] == "HIT"


def test_stream_proxy_retries_same_fresh_url_on_transient_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    import amarok_ytmusic.server as server_mod

    monkeypatch.setattr(server_mod, "SAME_URL_403_RETRY_DELAYS", (0.01,))
    store = SettingsStore(config_dir=tmp_path / "cfg")
    settings = store.load()
    settings.auto_import_metadata = False
    settings.auto_import_collection = False
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    resolve_calls: list[bool] = []

    async def fake_resolve(video_id: str, force_refresh: bool = False) -> ResolvedStream:
        resolve_calls.append(force_refresh)
        return ResolvedStream(
            video_id=video_id,
            url="https://mock-googlevideo.local/cold-edge.webm",
            content_type="audio/webm",
            content_length=10,
            resolved_at=time.time(),
            expires_at=9999999999.0,
        )

    app.state.resolver.resolve = AsyncMock(side_effect=fake_resolve)
    get_attempts = 0

    async def mock_send(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs
    ) -> httpx.Response:
        nonlocal get_attempts
        get_attempts += 1
        if get_attempts == 1:
            return httpx.Response(403, content=b"", request=request)
        return httpx.Response(
            206,
            content=b"0123456789",
            headers={
                "Content-Type": "audio/webm",
                "Content-Range": "bytes 0-9/10",
                "Content-Length": "10",
            },
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", mock_send)

    with TestClient(app) as client:
        r = client.get("/stream/dQw4w9WgXcQ")
        assert r.status_code == 200
        assert r.content == b"0123456789"
        assert get_attempts == 2
        assert resolve_calls == [False, False]
        assert True not in resolve_calls


def test_stream_proxy_enforces_startup_deadline_for_amarok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import time
    import amarok_ytmusic.server as server_mod

    monkeypatch.setattr(server_mod, "STREAM_START_DEADLINE_SECONDS", 0.25)
    store = SettingsStore(config_dir=tmp_path / "cfg")
    settings = store.load()
    settings.auto_import_metadata = False
    settings.auto_import_collection = False
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    async def slow_resolve(video_id: str, force_refresh: bool = False) -> ResolvedStream:
        await asyncio.sleep(1.0)
        return ResolvedStream(
            video_id=video_id,
            url="https://mock-googlevideo.local/too-late.webm",
            content_type="audio/webm",
            content_length=10,
            expires_at=9999999999.0,
        )

    app.state.resolver.resolve = AsyncMock(side_effect=slow_resolve)

    with TestClient(app) as client:
        t0 = time.monotonic()
        r = client.get(
            "/stream/hhWxbqD45EM",
            headers={"User-Agent": "GStreamer souphttpsrc 1.28.7"},
        )
        elapsed = time.monotonic() - t0
        assert r.status_code == 200
        assert r.headers["content-type"] == "audio/wav"
        assert r.content[:4] == b"RIFF"
        assert elapsed < 0.8


def test_stream_proxy_fast_skips_uncached_offline_and_plays_cached_track(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mutagen.mp4 import MP4
    from amarok_ytmusic.metadata_store import CachedTrack

    store = SettingsStore(config_dir=tmp_path / "cfg")
    cache_dir = tmp_path / "offline_cache"
    settings = store.load()
    settings.collection_dir = str(cache_dir)
    settings.auto_import_metadata = False
    settings.auto_import_collection = False
    store.save(settings)

    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    m4a_path = _make_synthetic_m4a(
        cache_dir / "Gustavo Cerati" / "Bocanada" / "Engaña.m4a",
        "Ki7GrRTNYfU",
        "Engaña",
    )
    app.state.metadata_store.upsert_metadata(
        CachedTrack(
            video_id="Ki7GrRTNYfU",
            title="Engaña",
            artist="Gustavo Cerati",
            album="Bocanada",
            local_file_path=str(m4a_path),
        )
    )

    ydl_calls = 0

    class OfflineYDL:
        def __init__(self, opts: dict) -> None:
            pass

        def __enter__(self) -> OfflineYDL:
            return self

        def __exit__(self, *args) -> None:
            pass

        def extract_info(self, url: str, download: bool = False) -> dict:
            nonlocal ydl_calls
            ydl_calls += 1
            raise RuntimeError("ERROR: Temporary failure in name resolution")

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", OfflineYDL)

    with TestClient(app) as client:
        # 1st uncached track trips offline cooldown and returns 120ms silent skip WAV
        r1 = client.get("/stream/OffTrack001", headers={"User-Agent": "GStreamer souphttpsrc 1.28.7"})
        assert r1.status_code == 200
        assert r1.headers["content-type"] == "audio/wav"
        assert r1.content[:4] == b"RIFF"
        assert ydl_calls == 1

        # 2nd uncached track fast-skips without calling YoutubeDL again
        r2 = client.get("/stream/OffTrack002", headers={"User-Agent": "GStreamer souphttpsrc 1.28.7"})
        assert r2.status_code == 200
        assert r2.headers["content-type"] == "audio/wav"
        assert r2.content[:4] == b"RIFF"
        assert ydl_calls == 1

        # Cached local track still plays immediately from disk while offline cooldown is active
        r_cached = client.get("/stream/Ki7GrRTNYfU", headers={"User-Agent": "GStreamer souphttpsrc 1.28.7"})
        assert r_cached.status_code == 200
        assert r_cached.headers["x-amarok-ytmusic-cache"] == "HIT"
        assert r_cached.headers["content-type"] == "audio/mp4"
        streamed = tmp_path / "cached_offline.m4a"
        streamed.write_bytes(r_cached.content)
        assert MP4(str(streamed)).tags is None
        assert ydl_calls == 1


def test_api_amarok_restart_rotates_ampache_session(tmp_path: Path) -> None:
    from amarok_ytmusic.mpris_monitor import NowPlayingState

    store = SettingsStore(config_dir=tmp_path / "cfg")
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)
    old_token = app.state.ampache.session_token

    app.state.mpris.restart_amarok_sync = MagicMock(
        return_value={
            "ok": True,
            "wasRunning": True,
            "oldPid": 1234,
            "newPid": 5678,
            "amarokRunning": True,
            "launchMethod": "dbus",
            "forcedTerm": False,
        }
    )
    app.state.mpris.refresh_once = AsyncMock(
        return_value=NowPlayingState(amarok_running=True, playback_status="Stopped")
    )

    with TestClient(app) as client:
        r = client.post("/api/amarok/restart")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["oldPid"] == 1234
        assert body["newPid"] == 5678
        assert body["amarokRunning"] is True
        assert body["launchMethod"] == "dbus"
        assert body["nowPlaying"]["amarok_running"] is True
        assert app.state.ampache.session_token != old_token
        app.state.mpris.restart_amarok_sync.assert_called_once_with()
        app.state.mpris.refresh_once.assert_awaited_once_with(force=True)


def test_api_status_reports_current_browser_from_headers(tmp_path: Path) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    with TestClient(app) as client:
        r_html = client.get("/")
        assert r_html.status_code == 200
        assert "detectCurrentBrowser" in r_html.text
        assert "browserManuallySelected" in r_html.text

        cases = [
            (
                {
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:136.0) Gecko/20100101 Firefox/136.0",
                },
                "firefox",
            ),
            (
                {
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36 Edg/134.0.0.0",
                },
                "edge",
            ),
            (
                {
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36",
                    "Sec-CH-UA": '"Chromium";v="134", "Not:A-Brand";v="24"',
                },
                "chromium",
            ),
            (
                {
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/134.0.0.0 Safari/537.36",
                    "Sec-CH-UA": '"Chromium";v="134", "Google Chrome";v="134"',
                },
                "chrome",
            ),
        ]
        for hdrs, expected in cases:
            resp = client.get("/api/status", headers=hdrs)
            assert resp.status_code == 200
            assert resp.json()["currentBrowser"] == expected


def test_session_issue_callback_status_now_playing_clear_and_open_ui(tmp_path: Path) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    fake_yt = MagicMock()
    fake_yt.get_library_playlists.side_effect = KeyError(
        "Unable to find 'header' using path ['actions', 0]"
    )
    fake_yt.get_account_info.side_effect = KeyError(
        "Unable to find 'header' using path ['actions', 0]"
    )
    fake_yt.get_library_albums.return_value = []
    app.state.auth.is_authenticated = MagicMock(return_value=True)
    app.state.auth.create_ytmusic = MagicMock(return_value=fake_yt)
    app.state.auth.authenticate_from_browser = MagicMock(
        return_value={"authenticated": True, "accountName": "Tester", "browser": "firefox"}
    )

    with TestClient(app) as client:
        # Expanding playlists hits ytmusic_client.get_root_folders("") and trips notifier
        r_amp = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artist_albums", "filter": "2"},
        )
        assert r_amp.status_code == 200

        r_status = client.get("/api/status")
        assert r_status.status_code == 200
        assert r_status.json()["sessionIssue"]["active"] is True
        assert "expired" in r_status.json()["sessionIssue"]["reason"].lower()

        r_np = client.get("/api/now-playing")
        assert r_np.status_code == 200
        assert r_np.json()["sessionIssue"]["active"] is True

        r_open = client.post("/api/open-ui")
        assert r_open.status_code == 200
        assert r_open.json()["ok"] is True
        assert r_open.json()["url"].endswith("/?session_expired=1")

        # Re-authenticating clears sessionIssue across both status and now-playing
        r_auth = client.post("/api/auth/browser-extract", json={"browser": "firefox"})
        assert r_auth.status_code == 200
        assert client.get("/api/status").json()["sessionIssue"]["active"] is False
        assert client.get("/api/now-playing").json()["sessionIssue"]["active"] is False

        # Web UI handles ?session_expired=1 and Current Track QML exposes in-Amarok config & warning controls
        r_html = client.get("/")
        assert r_html.status_code == 200
        assert "session_expired" in r_html.text

    qml_path = (
        Path(__file__).resolve().parent.parent
        / "amarok_kpackage"
        / "org.kde.amarok.currenttrack"
        / "contents"
        / "ui"
        / "main.qml"
    )
    qml_text = qml_path.read_text(encoding="utf-8")
    assert "openYtConfig" in qml_text
    assert "ytSessionIssue" in qml_text
    assert "Qt.openUrlExternally" in qml_text
    assert "parent: applet" in qml_text
    assert "applet.appletHeader" in qml_text
    assert "ToolButton" in qml_text


async def test_stream_proxy_holds_gapless_eof_tail_until_mpris_enters_track(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import time
    import amarok_ytmusic.server as server_mod
    from amarok_ytmusic.mpris_monitor import NowPlayingState

    monkeypatch.setattr(server_mod, "GAPLESS_MIN_HOLD_FILE_BYTES", 1024)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_HOLD_BYTES", 256)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_DRIP_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_SETTLE_SECONDS", 0.02)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_MAX_HOLD_SECONDS", 5.0)
    monkeypatch.setattr(server_mod, "UPSTREAM_PACED_BYTES_PER_SEC", 0)
    monkeypatch.setattr(server_mod, "UPSTREAM_RANGE_CHUNK", 1024)

    store = SettingsStore(config_dir=tmp_path / "cfg")
    settings = store.load()
    settings.auto_import_metadata = False
    settings.auto_import_collection = False
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    fake_audio = bytes(i % 251 for i in range(4096))

    async def fake_resolve(video_id: str, force_refresh: bool = False) -> ResolvedStream:
        return ResolvedStream(
            video_id=video_id,
            url="https://mock-googlevideo.local/gapless.webm",
            content_type="audio/webm",
            content_length=len(fake_audio),
            expires_at=9999999999.0,
        )

    app.state.resolver.resolve = AsyncMock(side_effect=fake_resolve)
    app.state.mpris.state = NowPlayingState(
        amarok_running=True,
        playback_status="Playing",
        video_id="PrevTrack01",
        position_sec=145.0,
    )

    orig_send = httpx.AsyncClient.send

    async def mock_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
        if request.url.host == "test":
            return await orig_send(self, request, **kwargs)
        rng = request.headers.get("range", "")
        start_s, end_s = rng.replace("bytes=", "").split("-")
        start, end = int(start_s), int(end_s)
        chunk = fake_audio[start : end + 1]
        return httpx.Response(
            206,
            content=chunk,
            headers={
                "Content-Type": "audio/webm",
                "Content-Range": f"bytes {start}-{end}/{len(fake_audio)}",
                "Content-Length": str(len(chunk)),
            },
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", mock_send)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Non-Amarok client is NEVER held
            t0 = time.monotonic()
            r_curl = await client.get("/stream/NextTrack02", headers={"User-Agent": "curl/8.0"})
            assert r_curl.status_code == 200
            assert r_curl.content == fake_audio
            assert (time.monotonic() - t0) < 0.2

            # 2. Mid-track Range seek from Amarok is NEVER held
            t0 = time.monotonic()
            r_seek = await client.get(
                "/stream/NextTrack02",
                headers={"User-Agent": "Amarok/3.3.3", "Range": "bytes=1024-"},
            )
            assert r_seek.status_code == 206
            assert r_seek.content == fake_audio[1024:]
            assert (time.monotonic() - t0) < 0.2

            # 3. Full gapless pre-fetch from Amarok holds final bytes until MPRIS enters NextTrack02.
            # Invoke the ASGI app directly so we observe incremental http.response.body frames
            # (httpx.ASGITransport buffers the full response before returning).
            async def flip_mpris_later() -> None:
                await asyncio.sleep(0.18)
                app.state.mpris.state = NowPlayingState(
                    amarok_running=True,
                    playback_status="Playing",
                    video_id="NextTrack02",
                    position_sec=0.2,
                )

            flip_task = asyncio.create_task(flip_mpris_later())
            t0 = time.monotonic()
            received = bytearray()
            body_arrived_at = 0.0
            eof_at = 0.0
            status_code = 0
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/stream/NextTrack02",
                "raw_path": b"/stream/NextTrack02",
                "query_string": b"",
                "headers": [(b"user-agent", b"Amarok/3.3.3")],
                "client": ("127.0.0.1", 12345),
                "server": ("127.0.0.1", 18732),
            }

            async def receive() -> dict:
                await asyncio.sleep(3600)
                return {"type": "http.disconnect"}

            async def send(message: dict) -> None:
                nonlocal body_arrived_at, eof_at, status_code
                if message["type"] == "http.response.start":
                    status_code = message["status"]
                elif message["type"] == "http.response.body":
                    chunk = message.get("body", b"")
                    if chunk:
                        received.extend(chunk)
                    now_rel = time.monotonic() - t0
                    if body_arrived_at == 0.0 and len(received) >= (len(fake_audio) - 256):
                        body_arrived_at = now_rel
                    if not message.get("more_body", False):
                        eof_at = now_rel

            await app(scope, receive, send)
            await flip_task

            assert status_code == 200
            assert bytes(received) == fake_audio
            assert body_arrived_at < 0.12  # Main body delivered immediately
            assert eof_at >= 0.18  # EOF withheld until MPRIS transitioned to NextTrack02


async def test_stream_proxy_paces_post_burst_upstream_chunks_for_amarok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    import amarok_ytmusic.server as server_mod
    from amarok_ytmusic.mpris_monitor import NowPlayingState

    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_HOLD_BYTES", 0)
    monkeypatch.setattr(server_mod, "CHUNK_SIZE", 1024)
    monkeypatch.setattr(server_mod, "UPSTREAM_RANGE_CHUNK", 2048)
    monkeypatch.setattr(server_mod, "UPSTREAM_INITIAL_BURST_BYTES", 2048)
    monkeypatch.setattr(server_mod, "UPSTREAM_PACED_BYTES_PER_SEC", 16384)
    monkeypatch.setattr(server_mod, "UPSTREAM_PACED_MIN_BYTES_PER_SEC", 8192)
    monkeypatch.setattr(server_mod, "UPSTREAM_PACED_MAX_BYTES_PER_SEC", 32768)

    store = SettingsStore(config_dir=tmp_path / "cfg")
    settings = store.load()
    settings.auto_import_metadata = False
    settings.auto_import_collection = False
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)
    app.state.mpris.state = NowPlayingState(amarok_running=True, playback_status="Playing", video_id="Prev01")

    fake_audio = bytes((i * 7) % 256 for i in range(6144))  # 2048 burst + 4096 paced @ 16384 B/s ≈ 0.25s

    async def fake_resolve(video_id: str, force_refresh: bool = False) -> ResolvedStream:
        return ResolvedStream(
            video_id=video_id,
            url="https://mock-googlevideo.local/paced.webm",
            content_type="audio/webm",
            content_length=len(fake_audio),
            expires_at=9999999999.0,
        )

    app.state.resolver.resolve = AsyncMock(side_effect=fake_resolve)
    orig_send = httpx.AsyncClient.send

    async def mock_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs) -> httpx.Response:
        if request.url.host == "test":
            return await orig_send(self, request, **kwargs)
        rng = request.headers.get("range", "")
        start_s, end_s = rng.replace("bytes=", "").split("-")
        start, end = int(start_s), int(end_s)
        chunk = fake_audio[start : end + 1]
        return httpx.Response(
            206,
            content=chunk,
            headers={
                "Content-Type": "audio/webm",
                "Content-Range": f"bytes {start}-{end}/{len(fake_audio)}",
                "Content-Length": str(len(chunk)),
            },
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", mock_send)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            t0 = time.monotonic()
            r_amarok = await client.get("/stream/PacedVid01", headers={"User-Agent": "Amarok/3.3.3"})
            amarok_elapsed = time.monotonic() - t0
            assert r_amarok.status_code == 200
            assert r_amarok.content == fake_audio
            assert amarok_elapsed >= 0.18

            # Range seek bypasses pacing completely
            t0 = time.monotonic()
            r_seek = await client.get(
                "/stream/PacedVid01",
                headers={"User-Agent": "Amarok/3.3.3", "Range": "bytes=1024-"},
            )
            seek_elapsed = time.monotonic() - t0
            assert r_seek.status_code == 206
            assert r_seek.content == fake_audio[1024:]
            assert seek_elapsed < 0.12


async def test_stream_local_cache_holds_gapless_eof_tail_for_faststart_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import struct
    import time
    import amarok_ytmusic.server as server_mod
    from amarok_ytmusic.metadata_store import CachedTrack
    from amarok_ytmusic.mpris_monitor import NowPlayingState

    monkeypatch.setattr(server_mod, "GAPLESS_MIN_HOLD_FILE_BYTES", 1024)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_HOLD_BYTES", 256)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_DRIP_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_SETTLE_SECONDS", 0.02)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_MAX_HOLD_SECONDS", 5.0)

    store = SettingsStore(config_dir=tmp_path / "cfg")
    cache_dir = tmp_path / "offline_cache"
    settings = store.load()
    settings.collection_dir = str(cache_dir)
    store.save(settings)

    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    # Faststart M4A (ftyp -> moov -> mdat): safe to hold tail
    faststart_path = _make_synthetic_m4a(
        cache_dir / "Artist" / "Album" / "Faststart.m4a", "FastVid001", "Faststart"
    )
    app.state.metadata_store.upsert_metadata(
        CachedTrack(video_id="FastVid001", title="Faststart", local_file_path=str(faststart_path))
    )

    # Non-faststart MP4 (ftyp -> mdat -> moov at very end): must NOT hold tail
    def box(btype: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), btype) + payload

    non_faststart_path = cache_dir / "Artist" / "Album" / "NonFaststart.m4a"
    non_faststart_bytes = (
        box(b"ftyp", b"M4A \x00\x00\x00\x00M4A isommp42")
        + box(b"mdat", b"\x00" * 2048)
        + box(b"moov", b"\x00" * 128)
    )
    non_faststart_path.write_bytes(non_faststart_bytes)
    app.state.metadata_store.upsert_metadata(
        CachedTrack(video_id="SlowMoov01", title="NonFaststart", local_file_path=str(non_faststart_path))
    )

    app.state.mpris.state = NowPlayingState(
        amarok_running=True, playback_status="Playing", video_id="OtherTrack1", position_sec=90.0
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Non-faststart MP4 is never held (moov lives in the tail!)
            t0 = time.monotonic()
            r_nonfast = await client.get("/stream/SlowMoov01", headers={"User-Agent": "Amarok/3.3.3"})
            assert r_nonfast.status_code == 200
            assert r_nonfast.content == non_faststart_bytes
            assert (time.monotonic() - t0) < 0.12

            # Faststart M4A holds final tail until MPRIS enters FastVid001, preserving MP4 tag masking
            async def enter_fast() -> None:
                await asyncio.sleep(0.18)
                app.state.mpris.state = NowPlayingState(
                    amarok_running=True, playback_status="Playing", video_id="FastVid001", position_sec=0.1
                )

            task = asyncio.create_task(enter_fast())
            t0 = time.monotonic()
            r_fast = await client.get("/stream/FastVid001", headers={"User-Agent": "Amarok/3.3.3"})
            elapsed = time.monotonic() - t0
            await task

            assert r_fast.status_code == 200
            assert len(r_fast.content) == faststart_path.stat().st_size
            assert elapsed >= 0.18


async def test_stream_gapless_tail_hold_supports_repeat_track_and_stop_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import time
    import amarok_ytmusic.server as server_mod
    from amarok_ytmusic.metadata_store import CachedTrack
    from amarok_ytmusic.mpris_monitor import NowPlayingState

    monkeypatch.setattr(server_mod, "GAPLESS_MIN_HOLD_FILE_BYTES", 1024)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_HOLD_BYTES", 256)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_DRIP_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_SETTLE_SECONDS", 0.02)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_MAX_HOLD_SECONDS", 5.0)

    store = SettingsStore(config_dir=tmp_path / "cfg")
    cache_dir = tmp_path / "offline_cache"
    settings = store.load()
    settings.collection_dir = str(cache_dir)
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    m4a_path = _make_synthetic_m4a(cache_dir / "Artist" / "Album" / "Repeat.m4a", "RepVid0001", "Repeat")
    app.state.metadata_store.upsert_metadata(
        CachedTrack(video_id="RepVid0001", title="Repeat", local_file_path=str(m4a_path))
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Repeat-track: same video_id near end (pos=172s) holds until position wraps back near 0s
            app.state.mpris.state = NowPlayingState(
                amarok_running=True, playback_status="Playing", video_id="RepVid0001", position_sec=172.0
            )

            async def wrap_position() -> None:
                await asyncio.sleep(0.18)
                app.state.mpris.state = NowPlayingState(
                    amarok_running=True, playback_status="Playing", video_id="RepVid0001", position_sec=0.3
                )

            t_wrap = asyncio.create_task(wrap_position())
            t0 = time.monotonic()
            r_rep = await client.get("/stream/RepVid0001", headers={"User-Agent": "Amarok/3.3.3"})
            elapsed_rep = time.monotonic() - t0
            await t_wrap
            assert r_rep.status_code == 200
            assert len(r_rep.content) == m4a_path.stat().st_size
            assert elapsed_rep >= 0.18

            # Stopped releases immediately without waiting for timeout
            app.state.mpris.state = NowPlayingState(
                amarok_running=True, playback_status="Playing", video_id="OtherVid99", position_sec=50.0
            )

            async def stop_playback() -> None:
                await asyncio.sleep(0.12)
                app.state.mpris.state = NowPlayingState(
                    amarok_running=True, playback_status="Stopped", video_id="", position_sec=0.0
                )

            t_stop = asyncio.create_task(stop_playback())
            t0 = time.monotonic()
            r_stop = await client.get("/stream/RepVid0001", headers={"User-Agent": "Amarok/3.3.3"})
            elapsed_stop = time.monotonic() - t0
            await t_stop
            assert r_stop.status_code == 200
            assert len(r_stop.content) == m4a_path.stat().st_size
            assert 0.10 <= elapsed_stop < 1.0


async def test_stream_gapless_auto_nudges_cb_buffering_pause_freeze_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import time
    import amarok_ytmusic.server as server_mod
    from amarok_ytmusic.metadata_store import CachedTrack
    from amarok_ytmusic.mpris_monitor import NowPlayingState

    monkeypatch.setattr(server_mod, "GAPLESS_MIN_HOLD_FILE_BYTES", 1024)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_HOLD_BYTES", 256)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_DRIP_INTERVAL_SECONDS", 0.03)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_KEEPALIVE_INTERVAL_SECONDS", 0.5)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_MAX_HOLD_SECONDS", 5.0)
    monkeypatch.setattr(server_mod, "GAPLESS_FREEZE_NUDGE_DELAY_SECONDS", 0.08)
    monkeypatch.setattr(server_mod, "GAPLESS_FREEZE_END_WINDOW_SECONDS", 20.0)

    store = SettingsStore(config_dir=tmp_path / "cfg")
    cache_dir = tmp_path / "offline_cache"
    settings = store.load()
    settings.collection_dir = str(cache_dir)
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    m4a_path = _make_synthetic_m4a(
        cache_dir / "Artist" / "Album" / "NextTrack02.m4a", "NextTrack02", "NextTrack02"
    )
    app.state.metadata_store.upsert_metadata(
        CachedTrack(video_id="NextTrack02", title="NextTrack02", local_file_path=str(m4a_path))
    )
    app.state.mpris.state = NowPlayingState(
        amarok_running=True,
        playback_status="Playing",
        video_id="PrevTrack01",
        position_sec=195.0,
        duration_sec=200.0,
        can_go_next=True,
    )

    loop = asyncio.get_running_loop()

    def fake_control(cmd: str) -> bool:
        if cmd == "Next":
            def _advance() -> None:
                app.state.mpris.state = NowPlayingState(
                    amarok_running=True,
                    playback_status="Playing",
                    video_id="NextTrack02",
                    position_sec=0.2,
                    duration_sec=180.0,
                )

            loop.call_later(0.05, _advance)
        return True

    app.state.mpris.control_sync = MagicMock(side_effect=fake_control)

    async def freeze_soon() -> None:
        await asyncio.sleep(0.05)
        app.state.mpris.state = NowPlayingState(
            amarok_running=True,
            playback_status="Paused",
            video_id="PrevTrack01",
            position_sec=198.0,
            duration_sec=200.0,
            can_go_next=True,
        )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            freeze_task = asyncio.create_task(freeze_soon())
            t0 = time.monotonic()
            resp = await client.get("/stream/NextTrack02", headers={"User-Agent": "Amarok/3.3.3"})
            elapsed = time.monotonic() - t0
            await freeze_task

            assert resp.status_code == 200
            assert len(resp.content) == m4a_path.stat().st_size
            assert elapsed < 2.0
            app.state.mpris.control_sync.assert_called_once_with("Next")
            assert not app.state.mpris.is_gapless_poisoned("NextTrack02")


async def test_stream_gapless_respects_manual_pause_and_marks_poisoned_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import amarok_ytmusic.server as server_mod
    from amarok_ytmusic.metadata_store import CachedTrack
    from amarok_ytmusic.mpris_monitor import NowPlayingState

    monkeypatch.setattr(server_mod, "GAPLESS_MIN_HOLD_FILE_BYTES", 1024)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_HOLD_BYTES", 256)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_DRIP_INTERVAL_SECONDS", 0.03)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_KEEPALIVE_INTERVAL_SECONDS", 0.5)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_MAX_HOLD_SECONDS", 0.20)
    monkeypatch.setattr(server_mod, "GAPLESS_PAUSED_MAX_HOLD_SECONDS", 0.25)
    monkeypatch.setattr(server_mod, "GAPLESS_FREEZE_NUDGE_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(server_mod, "GAPLESS_FREEZE_END_WINDOW_SECONDS", 20.0)

    store = SettingsStore(config_dir=tmp_path / "cfg")
    cache_dir = tmp_path / "offline_cache"
    settings = store.load()
    settings.collection_dir = str(cache_dir)
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    for vid in ("NextTrack02", "NextTrack03"):
        p = _make_synthetic_m4a(cache_dir / "Artist" / "Album" / f"{vid}.m4a", vid, vid)
        app.state.metadata_store.upsert_metadata(
            CachedTrack(video_id=vid, title=vid, local_file_path=str(p))
        )

    app.state.mpris.control_sync = MagicMock(return_value=True)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Explicit manual Pause via control endpoint -> never auto-resumes; marks poisoned on timeout
            app.state.mpris.state = NowPlayingState(
                amarok_running=True,
                playback_status="Playing",
                video_id="PrevTrack01",
                position_sec=195.0,
                duration_sec=200.0,
            )
            app.state.mpris.note_manual_control("Pause")

            async def pause_prev() -> None:
                await asyncio.sleep(0.03)
                app.state.mpris.state = NowPlayingState(
                    amarok_running=True,
                    playback_status="Paused",
                    video_id="PrevTrack01",
                    position_sec=198.0,
                    duration_sec=200.0,
                    can_go_next=True,
                )

            t_pause = asyncio.create_task(pause_prev())
            r1 = await client.get("/stream/NextTrack02", headers={"User-Agent": "Amarok/3.3.3"})
            await t_pause
            assert r1.status_code == 200
            app.state.mpris.control_sync.assert_not_called()
            assert app.state.mpris.is_gapless_poisoned("NextTrack02")

            # 2. Without manual Pause, sends Next nudge at most ONCE even if Amarok stays Paused
            app.state.mpris._last_user_pause_at = 0.0
            app.state.mpris.state = NowPlayingState(
                amarok_running=True,
                playback_status="Playing",
                video_id="PrevTrack01",
                position_sec=195.0,
                duration_sec=200.0,
                can_go_next=True,
            )
            t_pause2 = asyncio.create_task(pause_prev())
            r2 = await client.get("/stream/NextTrack03", headers={"User-Agent": "Amarok/3.3.3"})
            await t_pause2
            assert r2.status_code == 200
            app.state.mpris.control_sync.assert_called_once_with("Next")
            assert app.state.mpris.is_gapless_poisoned("NextTrack03")


async def test_stream_gapless_releases_immediately_on_third_track_and_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import time
    import amarok_ytmusic.server as server_mod
    from amarok_ytmusic.metadata_store import CachedTrack
    from amarok_ytmusic.mpris_monitor import NowPlayingState

    monkeypatch.setattr(server_mod, "GAPLESS_MIN_HOLD_FILE_BYTES", 1024)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_HOLD_BYTES", 256)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_DRIP_INTERVAL_SECONDS", 0.03)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_KEEPALIVE_INTERVAL_SECONDS", 0.5)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_MAX_HOLD_SECONDS", 10.0)

    store = SettingsStore(config_dir=tmp_path / "cfg")
    cache_dir = tmp_path / "offline_cache"
    settings = store.load()
    settings.collection_dir = str(cache_dir)
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    m4a_path = _make_synthetic_m4a(
        cache_dir / "Artist" / "Album" / "NextTrack02.m4a", "NextTrack02", "NextTrack02"
    )
    app.state.metadata_store.upsert_metadata(
        CachedTrack(video_id="NextTrack02", title="NextTrack02", local_file_path=str(m4a_path))
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Switching to a third track releases immediately without poisoning
            app.state.mpris.state = NowPlayingState(
                amarok_running=True,
                playback_status="Playing",
                video_id="PrevTrack01",
                position_sec=190.0,
                duration_sec=200.0,
            )

            async def switch_to_third() -> None:
                await asyncio.sleep(0.08)
                app.state.mpris.state = NowPlayingState(
                    amarok_running=True,
                    playback_status="Playing",
                    video_id="ThirdTrack03",
                    position_sec=1.0,
                    duration_sec=180.0,
                )

            t_third = asyncio.create_task(switch_to_third())
            t0 = time.monotonic()
            r_third = await client.get("/stream/NextTrack02", headers={"User-Agent": "Amarok/3.3.3"})
            elapsed_third = time.monotonic() - t0
            await t_third
            assert r_third.status_code == 200
            assert len(r_third.content) == m4a_path.stat().st_size
            assert elapsed_third < 1.0
            assert not app.state.mpris.is_gapless_poisoned("NextTrack02")

            # 2. Server shutdown_event releases an active tail hold immediately
            app.state.mpris.state = NowPlayingState(
                amarok_running=True,
                playback_status="Playing",
                video_id="PrevTrack01",
                position_sec=190.0,
                duration_sec=200.0,
            )

            async def trigger_shutdown() -> None:
                await asyncio.sleep(0.08)
                app.state.shutdown_event.set()

            t_shut = asyncio.create_task(trigger_shutdown())
            t0 = time.monotonic()
            r_shut = await client.get("/stream/NextTrack02", headers={"User-Agent": "Amarok/3.3.3"})
            elapsed_shut = time.monotonic() - t0
            await t_shut
            assert r_shut.status_code == 200
            assert len(r_shut.content) == m4a_path.stat().st_size
            assert elapsed_shut < 1.0
            assert not app.state.mpris.is_gapless_poisoned("NextTrack02")


async def test_stream_gapless_decoupled_keepalive_drips_without_exhausting_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import time
    import amarok_ytmusic.server as server_mod
    from amarok_ytmusic.metadata_store import CachedTrack
    from amarok_ytmusic.mpris_monitor import NowPlayingState

    monkeypatch.setattr(server_mod, "GAPLESS_MIN_HOLD_FILE_BYTES", 1024)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_HOLD_BYTES", 256)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_DRIP_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_KEEPALIVE_INTERVAL_SECONDS", 0.06)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_KEEPALIVE_BYTES", 8)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_MAX_HOLD_SECONDS", 5.0)

    store = SettingsStore(config_dir=tmp_path / "cfg")
    cache_dir = tmp_path / "offline_cache"
    settings = store.load()
    settings.collection_dir = str(cache_dir)
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    m4a_path = _make_synthetic_m4a(
        cache_dir / "Artist" / "Album" / "DripTrack02.m4a", "DripTrack02", "DripTrack02"
    )
    app.state.metadata_store.upsert_metadata(
        CachedTrack(video_id="DripTrack02", title="DripTrack02", local_file_path=str(m4a_path))
    )
    app.state.mpris.state = NowPlayingState(
        amarok_running=True,
        playback_status="Playing",
        video_id="PrevTrack01",
        position_sec=190.0,
        duration_sec=200.0,
    )

    async def enter_later() -> None:
        await asyncio.sleep(0.24)
        app.state.mpris.state = NowPlayingState(
            amarok_running=True,
            playback_status="Playing",
            video_id="DripTrack02",
            position_sec=0.1,
            duration_sec=180.0,
        )

    async with app.router.lifespan_context(app):
        enter_task = asyncio.create_task(enter_later())
        received = bytearray()
        keepalive_chunks: list[int] = []
        status_code = 0
        t0 = time.monotonic()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/stream/DripTrack02",
            "raw_path": b"/stream/DripTrack02",
            "query_string": b"",
            "headers": [(b"user-agent", b"Amarok/3.3.3")],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 18732),
        }

        async def receive() -> dict:
            await asyncio.sleep(3600)
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if chunk:
                    received.extend(chunk)
                    if len(chunk) == 8:
                        keepalive_chunks.append(len(chunk))

        await app(scope, receive, send)
        elapsed = time.monotonic() - t0
        await enter_task

        assert status_code == 200
        assert elapsed >= 0.24
        assert len(keepalive_chunks) >= 2
        assert len(received) == m4a_path.stat().st_size


async def test_silent_skip_wav_holds_tail_when_amarok_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import time
    import amarok_ytmusic.server as server_mod
    from amarok_ytmusic.mpris_monitor import NowPlayingState
    from amarok_ytmusic.stream_resolver import StreamResolutionError

    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_DRIP_INTERVAL_SECONDS", 0.03)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_KEEPALIVE_INTERVAL_SECONDS", 0.5)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_SETTLE_SECONDS", 0.02)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_MAX_HOLD_SECONDS", 5.0)
    monkeypatch.setattr(server_mod, "SILENT_SKIP_DIRECT_HOLD_SECONDS", 0.16)

    store = SettingsStore(config_dir=tmp_path / "cfg")
    settings = store.load()
    settings.auto_import_metadata = False
    settings.auto_import_collection = False
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)
    app.state.resolver.resolve = AsyncMock(side_effect=StreamResolutionError("Region blocked"))

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Pre-fetched unavailable track holds final bytes until MPRIS enters it
            app.state.mpris.state = NowPlayingState(
                amarok_running=True,
                playback_status="Playing",
                video_id="PrevTrack01",
                position_sec=190.0,
                duration_sec=200.0,
            )

            async def enter_unavail() -> None:
                await asyncio.sleep(0.15)
                app.state.mpris.state = NowPlayingState(
                    amarok_running=True,
                    playback_status="Playing",
                    video_id="Unavail0001",
                    position_sec=0.1,
                    duration_sec=0.7,
                )

            t_enter = asyncio.create_task(enter_unavail())
            t0 = time.monotonic()
            r_pre = await client.get("/stream/Unavail0001", headers={"User-Agent": "Amarok/3.3.3"})
            elapsed_pre = time.monotonic() - t0
            await t_enter

            assert r_pre.status_code == 200
            assert r_pre.headers["content-type"] == "audio/wav"
            assert r_pre.content[:4] == b"RIFF"
            assert len(r_pre.content) >= 8044  # >= 500ms at 8kHz 16-bit mono
            assert elapsed_pre >= 0.15

            # 2. Direct play (non-prefetched) while Amarok is running holds SILENT_SKIP_DIRECT_HOLD_SECONDS
            app.state.mpris.state = NowPlayingState(
                amarok_running=True,
                playback_status="Stopped",
                video_id="",
                position_sec=0.0,
            )
            t0 = time.monotonic()
            r_dir = await client.get("/stream/Unavail0002", headers={"User-Agent": "Amarok/3.3.3"})
            elapsed_dir = time.monotonic() - t0
            assert r_dir.status_code == 200
            assert r_dir.headers["content-type"] == "audio/wav"
            assert len(r_dir.content) == len(server_mod.SILENT_SKIP_WAV)
            assert elapsed_dir >= 0.14

            # 3. Partial Range request returns 206 immediately
            t0 = time.monotonic()
            r_rng = await client.get(
                "/stream/Unavail0002",
                headers={"User-Agent": "Amarok/3.3.3", "Range": "bytes=0-11"},
            )
            assert r_rng.status_code == 206
            assert (time.monotonic() - t0) < 0.08


async def test_stream_gapless_ignores_brief_normal_about_to_finish_pause_and_skips_http_play_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import amarok_ytmusic.server as server_mod
    from amarok_ytmusic.metadata_store import CachedTrack
    from amarok_ytmusic.mpris_monitor import NowPlayingState

    monkeypatch.setattr(server_mod, "GAPLESS_MIN_HOLD_FILE_BYTES", 1024)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_HOLD_BYTES", 256)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_DRIP_INTERVAL_SECONDS", 0.03)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_KEEPALIVE_INTERVAL_SECONDS", 0.5)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(server_mod, "GAPLESS_TAIL_MAX_HOLD_SECONDS", 0.30)
    monkeypatch.setattr(server_mod, "GAPLESS_FREEZE_NUDGE_DELAY_SECONDS", 0.18)
    monkeypatch.setattr(server_mod, "GAPLESS_FREEZE_END_WINDOW_SECONDS", 10.0)

    store = SettingsStore(config_dir=tmp_path / "cfg")
    cache_dir = tmp_path / "offline_cache"
    settings = store.load()
    settings.collection_dir = str(cache_dir)
    store.save(settings)
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    m4a_path = _make_synthetic_m4a(
        cache_dir / "Artist" / "Album" / "NextTrack02.m4a", "NextTrack02", "NextTrack02"
    )
    app.state.metadata_store.upsert_metadata(
        CachedTrack(video_id="NextTrack02", title="NextTrack02", local_file_path=str(m4a_path))
    )
    app.state.mpris.control_sync = MagicMock(return_value=True)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Brief normal pause (< GAPLESS_FREEZE_NUDGE_DELAY_SECONDS) followed by clean transition -> NO nudge
            app.state.mpris.state = NowPlayingState(
                amarok_running=True,
                playback_status="Playing",
                video_id="PrevTrack01",
                url="http://127.0.0.1:18732/stream/PrevTrack01",
                position_sec=193.0,
                duration_sec=200.0,
                can_go_next=True,
            )

            async def brief_pause_then_advance() -> None:
                await asyncio.sleep(0.04)
                app.state.mpris.state = NowPlayingState(
                    amarok_running=True,
                    playback_status="Paused",
                    video_id="PrevTrack01",
                    url="http://127.0.0.1:18732/stream/PrevTrack01",
                    position_sec=197.0,
                    duration_sec=200.0,
                    can_go_next=True,
                )
                await asyncio.sleep(0.08)
                app.state.mpris.state = NowPlayingState(
                    amarok_running=True,
                    playback_status="Playing",
                    video_id="NextTrack02",
                    url="http://127.0.0.1:18732/stream/NextTrack02",
                    position_sec=0.1,
                    duration_sec=180.0,
                    can_go_next=True,
                )

            t_brief = asyncio.create_task(brief_pause_then_advance())
            r1 = await client.get("/stream/NextTrack02", headers={"User-Agent": "Amarok/3.3.3"})
            await t_brief
            assert r1.status_code == 200
            assert len(r1.content) == m4a_path.stat().st_size
            app.state.mpris.control_sync.assert_not_called()

            # 2. HTTP stream with can_go_next=False -> never falls back to Play (would restart stream)
            monkeypatch.setattr(server_mod, "GAPLESS_FREEZE_NUDGE_DELAY_SECONDS", 0.06)
            app.state.mpris.state = NowPlayingState(
                amarok_running=True,
                playback_status="Playing",
                video_id="PrevTrack01",
                url="http://127.0.0.1:18732/stream/PrevTrack01",
                position_sec=193.0,
                duration_sec=200.0,
                can_go_next=False,
            )

            async def stall_last_http_track() -> None:
                await asyncio.sleep(0.04)
                app.state.mpris.state = NowPlayingState(
                    amarok_running=True,
                    playback_status="Paused",
                    video_id="PrevTrack01",
                    url="http://127.0.0.1:18732/stream/PrevTrack01",
                    position_sec=197.0,
                    duration_sec=200.0,
                    can_go_next=False,
                )

            t_stall = asyncio.create_task(stall_last_http_track())
            r2 = await client.get("/stream/NextTrack02", headers={"User-Agent": "Amarok/3.3.3"})
            await t_stall
            assert r2.status_code == 200
            app.state.mpris.control_sync.assert_not_called()


def test_search_settings_and_api_search_sorting(tmp_path: Path) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)
    app.state.catalog.search_songs_direct = MagicMock(
        return_value=[
            {"videoId": "v1", "itemName": "Zulu", "artist": "A", "album": "X"},
            {"videoId": "v2", "itemName": "Alpha", "artist": "B", "album": "Y"},
            {"videoId": "v3", "itemName": "Mike", "artist": "C", "album": "Z"},
        ]
    )

    with TestClient(app) as client:
        # 1. Default status exposes search defaults
        r_status = client.get("/api/status")
        assert r_status.status_code == 200
        st = r_status.json()
        assert st["searchGroupLevel1"] == "default"
        assert st["searchGroupLevel2"] == "album"
        assert st["searchSort"] == "relevance"
        assert st["searchScope"] == "songs"

        # 2. Invalid search option returns HTTP 400
        for bad_payload in (
            {"search_group_level1": "bogus"},
            {"search_group_level2": "bogus"},
            {"search_sort": "bogus"},
            {"search_scope": "bogus"},
        ):
            r_bad = client.post("/api/settings", json=bad_payload)
            assert r_bad.status_code == 400

        # 3. Valid update persists and rotates Ampache session
        old_token = app.state.ampache.session_token
        r_ok = client.post(
            "/api/settings",
            json={
                "search_group_level1": "artist",
                "search_group_level2": "year",
                "search_sort": "title_asc",
                "search_scope": "all",
            },
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["searchGroupLevel1"] == "artist"
        assert body["searchGroupLevel2"] == "year"
        assert body["searchSort"] == "title_asc"
        assert body["searchScope"] == "all"
        assert body["ampacheSessionRotated"] is True
        assert app.state.ampache.session_token != old_token

        persisted = store.load()
        assert persisted.search_group_level1 == "artist"
        assert persisted.search_group_level2 == "year"
        assert persisted.search_sort == "title_asc"
        assert persisted.search_scope == "all"

        # 4. /api/search respects default search_sort and inline sort override
        r_s1 = client.get("/api/search", params={"q": "enigma"})
        assert r_s1.status_code == 200
        assert [t["itemName"] for t in r_s1.json()["items"]] == ["Alpha", "Mike", "Zulu"]

        r_s2 = client.get("/api/search", params={"q": "enigma sort:za"})
        assert r_s2.status_code == 200
        assert [t["itemName"] for t in r_s2.json()["items"]] == ["Zulu", "Mike", "Alpha"]

        r_s3 = client.get("/api/search", params={"q": "enigma sort:rel"})
        assert r_s3.status_code == 200
        assert [t["itemName"] for t in r_s3.json()["items"]] == ["Zulu", "Alpha", "Mike"]
