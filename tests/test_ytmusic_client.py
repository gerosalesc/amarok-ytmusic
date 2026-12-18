"""Unit tests for YTMusicCatalogClient folder and track normalization."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from amarok_ytmusic.auth import AuthManager
from amarok_ytmusic.config import SettingsStore
from amarok_ytmusic.ytmusic_client import (
    YTMusicCatalogClient,
    _best_thumbnail,
    _extract_album_name,
    _join_artists,
    _safe_year,
)


def test_metadata_helpers() -> None:
    assert (
        _best_thumbnail(
            {
                "thumbnails": [
                    {"url": "https://img/small.jpg", "width": 60, "height": 60},
                    {"url": "https://img/large.jpg", "width": 544, "height": 544},
                ]
            }
        )
        == "https://img/large.jpg"
    )
    assert _best_thumbnail({}) == ""
    assert _join_artists([{"name": "Daft Punk"}, {"name": "Pharrell Williams"}]) == "Daft Punk, Pharrell Williams"
    assert _join_artists([]) == "Unknown Artist"
    assert _extract_album_name({"name": "Random Access Memories"}) == "Random Access Memories"
    assert _extract_album_name(None, fallback="Single") == "Single"
    assert _safe_year("2013") == 2013
    assert _safe_year("invalid") == 0


def test_catalog_root_folders_and_tracks(tmp_path: Path) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    auth = AuthManager(store)
    auth.is_authenticated = MagicMock(return_value=True)

    fake_yt = MagicMock()
    fake_yt.get_library_playlists.return_value = [
        {"playlistId": "LM", "title": "Liked Music"},
        {"playlistId": "PL_TEST", "title": "Chill Coding", "count": "12", "thumbnails": [{"url": "https://img/pl.jpg", "width": 200, "height": 200}]},
    ]
    fake_yt.get_library_albums.return_value = [
        {"browseId": "MPREb_ALB", "title": "Discovery", "artists": [{"name": "Daft Punk"}], "thumbnails": []},
    ]
    fake_yt.get_liked_songs.return_value = {
        "tracks": [
            {
                "videoId": "vid_liked_1",
                "title": "Digital Love",
                "artists": [{"name": "Daft Punk"}],
                "album": {"name": "Discovery"},
                "duration_seconds": 301,
                "year": "2001",
            }
        ]
    }
    fake_yt.get_album.return_value = {
        "title": "Discovery",
        "year": "2001",
        "thumbnails": [{"url": "https://img/discovery.jpg", "width": 544, "height": 544}],
        "tracks": [
            {
                "videoId": "vid_alb_1",
                "title": "One More Time",
                "artists": [{"name": "Daft Punk"}],
                "duration": "5:20",
            }
        ],
    }
    fake_yt.get_home.side_effect = RuntimeError("Simulated timeout")

    auth.create_ytmusic = MagicMock(return_value=fake_yt)
    catalog = YTMusicCatalogClient(auth)

    # 1. Root folders (authenticated)
    folders = catalog.get_root_folders("")
    callbacks = [f["callbackData"] for f in folders]
    assert "liked" in callbacks
    assert "library_songs" in callbacks
    assert "home" in callbacks
    assert "playlist:PL_TEST" in callbacks
    assert "album:MPREb_ALB" in callbacks
    assert "playlist:LM" not in callbacks  # Deduplicated against Liked Music

    # 2. Liked tracks with duration_seconds fallback
    liked_tracks = catalog.get_tracks_for_folder("liked")
    assert len(liked_tracks) == 1
    assert liked_tracks[0]["itemName"] == "Digital Love"
    assert liked_tracks[0]["duration"] == "5:01"
    assert liked_tracks[0]["year"] == 2001
    assert liked_tracks[0]["playableUrl"].endswith("/stream/vid_liked_1")

    # 3. Album tracks inherit album cover and year
    album_tracks = catalog.get_tracks_for_folder("album:MPREb_ALB")
    assert len(album_tracks) == 1
    assert album_tracks[0]["coverUrl"] == "https://img/discovery.jpg"
    assert album_tracks[0]["year"] == 2001

    # 4. Home feed gracefully handles timeout without raising
    home_tracks = catalog.get_tracks_for_folder("home")
    assert home_tracks == []


def test_root_folders_and_search_artists_do_not_cache_errors(tmp_path: Path) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    auth = AuthManager(store)
    auth.is_authenticated = MagicMock(return_value=True)

    fake_yt = MagicMock()
    # First attempt raises exceptions; second attempt succeeds
    fake_yt.get_library_playlists.side_effect = [
        RuntimeError("Expired cookies"),
        [{"playlistId": "PL_OK", "title": "Recovered Playlist", "thumbnails": []}],
    ]
    fake_yt.get_library_albums.side_effect = [
        RuntimeError("Expired cookies"),
        [{"browseId": "MPREb_OK", "title": "Recovered Album", "artists": [{"name": "Band"}], "thumbnails": []}],
    ]
    fake_yt.search.side_effect = [
        RuntimeError("Transient artist search error"),
        [{"browseId": "UC_OK", "artist": "Recovered Artist", "thumbnails": []}],
    ]

    auth.create_ytmusic = MagicMock(return_value=fake_yt)
    catalog = YTMusicCatalogClient(auth)

    first_folders = catalog.get_root_folders("")
    assert any(f["callbackData"] == "info:auth_error" for f in first_folders)

    # Not cached because playlists/albums raised: next call retries live and succeeds
    second_folders = catalog.get_root_folders("")
    callbacks = [f["callbackData"] for f in second_folders]
    assert "info:auth_error" not in callbacks
    assert "playlist:PL_OK" in callbacks
    assert "album:MPREb_OK" in callbacks
    assert fake_yt.get_library_playlists.call_count == 2

    # Subsequent call hits cache (count stays 2)
    catalog.get_root_folders("")
    assert fake_yt.get_library_playlists.call_count == 2

    # Artist search errors are also not cached, so immediate recovery works
    assert catalog.search_artists("band") == []
    recovered_artists = catalog.search_artists("band")
    assert len(recovered_artists) == 1
    assert recovered_artists[0]["browseId"] == "UC_OK"
    assert fake_yt.search.call_count == 2


def test_search_albums_playlists_and_resolve_track_years(tmp_path: Path) -> None:
    from amarok_ytmusic.metadata_store import CachedTrack, MetadataStore

    store = SettingsStore(config_dir=tmp_path / "cfg")
    auth = AuthManager(store)
    auth.is_authenticated = MagicMock(return_value=True)
    meta_store = MetadataStore(store.metadata_db_path)
    meta_store.upsert_metadata(
        CachedTrack(
            video_id="vid_meta_hit",
            title="Cached Year Track",
            artist="Enigma",
            album="MCMXC a.D.",
            year=1990,
        )
    )

    fake_yt = MagicMock()

    def _fake_search(q: str, *, filter: str = "", limit: int = 20) -> list[dict[str, Any]]:
        if filter == "songs":
            return [
                {
                    "videoId": "vid_meta_hit",
                    "title": "Sadeness",
                    "artists": [{"name": "Enigma"}],
                    "album": {"name": "MCMXC a.D.", "id": "MPREb_MCMXC"},
                    "duration": "4:15",
                },
                {
                    "videoId": "vid_alb_search_hit",
                    "title": "Modern Crusaders",
                    "artists": [{"name": "Enigma"}],
                    "album": {"name": "The Screen Behind The Mirror", "id": "MPREb_SCREEN"},
                    "duration": "3:51",
                },
                {
                    "videoId": "vid_get_album_hit",
                    "title": "Return to Innocence",
                    "artists": [{"name": "Enigma"}],
                    "album": {"name": "The Cross Of Changes", "id": "MPREb_CROSS"},
                    "duration": "4:17",
                },
                {
                    "videoId": "vid_no_album",
                    "title": "Unknown Year Song",
                    "artists": [{"name": "Someone"}],
                    "duration": "3:00",
                },
            ]
        if filter == "albums":
            return [
                {
                    "browseId": "MPREb_SCREEN",
                    "title": "The Screen Behind The Mirror",
                    "artists": [{"name": "Enigma"}],
                    "year": "1999",
                    "type": "Album",
                    "thumbnails": [{"url": "https://img/screen.jpg", "width": 544, "height": 544}],
                }
            ]
        if filter == "community_playlists":
            return [
                {
                    "browseId": "VLPL_CRUSADERS",
                    "title": "Enigma Essentials",
                    "author": "Fan",
                    "thumbnails": [{"url": "https://img/pl.jpg", "width": 226, "height": 226}],
                }
            ]
        return []

    fake_yt.search.side_effect = _fake_search
    fake_yt.get_album.side_effect = lambda aid: (
        {"year": "1993"} if aid == "MPREb_CROSS" else (_ for _ in ()).throw(RuntimeError("not found"))
    )
    auth.create_ytmusic = MagicMock(return_value=fake_yt)
    catalog = YTMusicCatalogClient(auth)

    # 1. _to_track populates albumId and resultType
    songs = catalog.get_tracks_for_folder("search_songs:enigma")
    assert songs[1]["albumId"] == "MPREb_SCREEN"
    assert songs[1]["resultType"] == "song"
    assert songs[1]["year"] == 0

    # 2. search_albums and search_playlists normalize metadata cleanly
    albs = catalog.search_albums("enigma")
    assert len(albs) == 1
    assert albs[0]["year"] == 1999
    assert albs[0]["browseId"] == "MPREb_SCREEN"

    pls = catalog.search_playlists("enigma")
    assert len(pls) == 1
    assert pls[0]["playlistId"] == "PL_CRUSADERS"

    # 3. resolve_track_years enriches without mutating base cached songs
    enriched = catalog.resolve_track_years("enigma", songs, metadata_store=meta_store)
    by_vid = {t["videoId"]: t for t in enriched}
    assert by_vid["vid_meta_hit"]["year"] == 1990
    assert by_vid["vid_alb_search_hit"]["year"] == 1999
    assert by_vid["vid_get_album_hit"]["year"] == 1993
    assert by_vid["vid_no_album"]["year"] == 0
    assert songs[1]["year"] == 0  # Base cached list was not mutated

    # 4. Error handling on search_albums / search_playlists does not cache failures
    fake_yt.search.side_effect = RuntimeError("Network error")
    assert catalog.search_albums("broken") == []
    assert catalog.search_playlists("broken") == []


def test_discover_folders_and_daily_discover_tracks(tmp_path: Path) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    auth = AuthManager(store)
    auth.is_authenticated = MagicMock(return_value=True)

    fake_yt = MagicMock()
    home_sections = [
        {
            "title": "Listen again",
            "contents": [
                {"title": "Replay Mix", "playlistId": "RDTMAK5uy_REPLAY", "thumbnails": []},
                {"title": "Some Track", "videoId": "vid_la", "playlistId": "RDAMVM_SKIP"},
            ],
        },
        {
            "title": "Mixed for you",
            "contents": [
                {"title": "Midnight Groove", "playlistId": "RDTMAK5uy_GROOVE", "thumbnails": []},
                {"title": "Replay Mix", "playlistId": "RDTMAK5uy_REPLAY", "thumbnails": []},  # duplicate
            ],
        },
        {
            "title": "Your daily discover",
            "contents": [
                {
                    "title": "Discover Mix",
                    "playlistId": "RDTMAK5uy_DISCOVER",
                    "thumbnails": [{"url": "https://img/dm.jpg", "width": 226, "height": 226}],
                },
                {
                    "title": "Blood Like Lemonade",
                    "videoId": "FCFirtSvhnk",
                    "artists": [{"name": "Morcheeba"}],
                    "thumbnails": [{"url": "https://img/dd.jpg", "width": 226, "height": 226}],
                },
                {
                    "title": "Blood Like Lemonade",
                    "videoId": "FCFirtSvhnk",
                    "artists": [{"name": "Morcheeba"}],
                },
            ],
        },
        {
            "title": "New releases",
            "contents": [
                {"title": "New Release Mix", "playlistId": "RDTMAK5uy_NEWREL", "thumbnails": []},
                {"title": "Some Album", "browseId": "MPREb_ALB"},  # album card, no playlistId
            ],
        },
    ]
    fake_yt.get_home.side_effect = [RuntimeError("Transient"), home_sections, home_sections]
    auth.create_ytmusic = MagicMock(return_value=fake_yt)
    catalog = YTMusicCatalogClient(auth)

    # 1. Transient error is not cached and returns []
    assert catalog.get_discover_folders() == []

    # 2. Subsequent call succeeds, deduplicates, and prioritizes core mixes
    folders = catalog.get_discover_folders()
    assert [(f["itemName"], f["callbackData"]) for f in folders] == [
        ("★ Your Daily Discover", "daily_discover"),
        ("Discover Mix", "playlist:RDTMAK5uy_DISCOVER"),
        ("New Release Mix", "playlist:RDTMAK5uy_NEWREL"),
        ("Replay Mix", "playlist:RDTMAK5uy_REPLAY"),
        ("Midnight Groove", "playlist:RDTMAK5uy_GROOVE"),
    ]
    assert folders[0]["coverUrl"] == "https://img/dd.jpg"

    # 3. Cached on repeat call (get_home call_count stays 2)
    catalog.get_discover_folders()
    assert fake_yt.get_home.call_count == 2

    # 4. daily_discover folder fetches deduplicated tracks from Your daily discover section
    tracks = catalog.get_tracks_for_folder("daily_discover")
    assert len(tracks) == 1
    assert tracks[0]["videoId"] == "FCFirtSvhnk"
    assert tracks[0]["itemName"] == "Blood Like Lemonade"
    assert tracks[0]["album"] == "Your Daily Discover"
