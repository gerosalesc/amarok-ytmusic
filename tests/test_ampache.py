"""Tests for the Amarok Ampache XML bridge."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from amarok_ytmusic.ampache_bridge import (
    AmpacheBridge,
    normalize_search_query,
    parse_duration_seconds,
    parse_search_query,
)
from amarok_ytmusic.auth import AuthManager
from amarok_ytmusic.config import SettingsStore
from amarok_ytmusic.server import create_app
from amarok_ytmusic.ytmusic_client import YTMusicCatalogClient


def test_parse_duration_seconds() -> None:
    assert parse_duration_seconds("3:45") == 225
    assert parse_duration_seconds("1:02:10") == 3730
    assert parse_duration_seconds("") == 0
    assert parse_duration_seconds("invalid") == 0


def test_ampache_ping_handshake_and_browse(tmp_path: Path) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False)

    # Simulate authenticated state & mocked catalog responses
    app.state.auth.is_authenticated = MagicMock(return_value=True)
    app.state.catalog.get_root_folders = MagicMock(
        side_effect=lambda q="": (
            [
                {
                    "level": 1,
                    "itemName": "Playlist: Synthwave Chill",
                    "callbackData": "playlist:PL_SYNTH",
                    "coverUrl": "https://img.example/synth.jpg",
                }
            ]
            if not q
            else [
                {
                    "level": 1,
                    "itemName": f"Songs matching '{q}'",
                    "callbackData": f"search_songs:{q}",
                    "coverUrl": "",
                }
            ]
        )
    )
    app.state.catalog.search_artists = MagicMock(return_value=[])
    app.state.catalog.get_tracks_for_folder = MagicMock(
        return_value=[
            {
                "level": 0,
                "videoId": "dQw4w9WgXcQ",
                "itemName": "Test Song",
                "artist": "Test Artist",
                "album": "Synthwave Chill",
                "playableUrl": "http://127.0.0.1:18732/stream/dQw4w9WgXcQ",
                "coverUrl": "https://img.example/track.jpg",
                "duration": "3:32",
                "year": 2024,
            }
        ]
    )

    with TestClient(app) as client:
        # 1. Ping
        r_ping = client.get("/ampache/server/xml.server.php", params={"action": "ping"})
        assert r_ping.status_code == 200
        root = ET.fromstring(r_ping.text)
        assert root.findtext("compatible") == "350001"

        # 2. Handshake
        r_hs = client.get("/ampache/server/xml.server.php", params={"action": "handshake"})
        assert r_hs.status_code == 200
        assert ET.fromstring(r_hs.text).findtext("auth")

        # 3. Root artists
        r_art = client.get("/ampache/server/xml.server.php", params={"action": "artists"})
        art_root = ET.fromstring(r_art.text)
        artist_ids = [el.attrib["id"] for el in art_root.findall("artist")]
        assert artist_ids == ["1", "2", "3", "5"]

        # 4. Expand My Playlists (artist id=2)
        r_alb = client.get("/ampache/server/xml.server.php", params={"action": "artist_albums", "filter": "2"})
        alb_root = ET.fromstring(r_alb.text)
        albums = alb_root.findall("album")
        assert len(albums) == 1
        assert albums[0].findtext("name") == "Synthwave Chill"
        playlist_album_id = albums[0].attrib["id"]

        # 5. Expand Playlist tracks
        r_songs = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "album_songs", "filter": playlist_album_id},
        )
        songs_root = ET.fromstring(r_songs.text)
        songs = songs_root.findall("song")
        assert len(songs) == 1
        assert songs[0].findtext("title") == "Test Song — Test Artist"
        assert songs[0].findtext("time") == "212"
        assert songs[0].findtext("url") == "http://127.0.0.1:18732/stream/dQw4w9WgXcQ"
        assert songs[0].find("album").attrib["id"] == playlist_album_id
        assert songs[0].find("artist").attrib["id"] == "2"

        # 6. Search filter on artists
        r_search = client.get("/ampache/server/xml.server.php", params={"action": "artists", "filter": "daft punk"})
        s_root = ET.fromstring(r_search.text)
        s_artists = s_root.findall("artist")
        assert len(s_artists) == 1
        assert "daft punk" in (s_artists[0].findtext("name") or "")

        # 7. Flat albums, artist_songs, and songs endpoints + POST support
        r_all_albums = client.post("/ampache/server/xml.server.php", params={"action": "albums", "limit": 2})
        assert r_all_albums.status_code == 200
        assert len(ET.fromstring(r_all_albums.text).findall("album")) == 2

        r_artist_songs = client.get("/ampache/server/xml.server.php", params={"action": "artist_songs", "filter": "2"})
        assert r_artist_songs.status_code == 200
        assert len(ET.fromstring(r_artist_songs.text).findall("song")) == 1

        r_flat_songs = client.get("/ampache/server/xml.server.php", params={"action": "songs", "limit": 1})
        assert r_flat_songs.status_code == 200
        flat_song = ET.fromstring(r_flat_songs.text).find("song")
        assert flat_song is not None
        assert flat_song.findtext("rating") == "5"
        song_id = int(flat_song.attrib["id"])

        # 8. Rating action via Ampache XML API
        app.state.catalog.rate_track = MagicMock(return_value={"ok": True, "videoId": "dQw4w9WgXcQ", "rating": "LIKE"})
        r_rate = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "rate", "id": song_id, "rating": 5},
        )
        assert r_rate.status_code == 200
        app.state.catalog.rate_track.assert_called_once_with("dQw4w9WgXcQ", "LIKE")


def test_ampache_bridge_persists_state_across_restarts(tmp_path: Path) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    auth = AuthManager(store)
    auth.is_authenticated = MagicMock(return_value=True)
    catalog = YTMusicCatalogClient(auth)
    catalog.get_root_folders = MagicMock(
        return_value=[
            {
                "level": 1,
                "itemName": "Playlist: Focus",
                "callbackData": "playlist:PL_FOCUS",
                "coverUrl": "",
            }
        ]
    )
    catalog.get_tracks_for_folder = MagicMock(
        return_value=[
            {
                "level": 0,
                "videoId": "vid_persist_1",
                "itemName": "Deep Work",
                "artist": "Synth",
                "album": "Focus",
                "playableUrl": "http://127.0.0.1:18732/stream/vid_persist_1",
                "duration": "2:00",
            }
        ]
    )

    state_file = tmp_path / "ampache_state.json"
    bridge1 = AmpacheBridge(catalog, auth, state_path=state_file)
    xml_albums = bridge1.handle_action("artist_albums", filter_val="2")
    alb_id = int(ET.fromstring(xml_albums).find("album").attrib["id"])
    xml_songs = bridge1.handle_action("album_songs", filter_val=str(alb_id))
    song_id = int(ET.fromstring(xml_songs).find("song").attrib["id"])
    assert state_file.exists()

    # Re-create a new AmpacheBridge from the saved state file and verify IDs are preserved
    bridge2 = AmpacheBridge(catalog, auth, state_path=state_file)
    assert bridge2.get_video_id_for_song_id(song_id) == "vid_persist_1"
    xml_songs_after = bridge2.handle_action("album_songs", filter_val=str(alb_id))
    assert int(ET.fromstring(xml_songs_after).find("song").attrib["id"]) == song_id


def test_ampache_search_by_artist_and_query_normalization(tmp_path: Path) -> None:
    assert normalize_search_query('"gustavo cerati"') == "gustavo cerati"
    assert normalize_search_query("gustavo+cerati") == "gustavo cerati"
    assert normalize_search_query("gustavo_cerati") == "gustavo cerati"
    assert normalize_search_query("+ bien") == "+ bien"

    store = SettingsStore(config_dir=tmp_path / "cfg")
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)
    app.state.auth.is_authenticated = MagicMock(return_value=True)
    app.state.catalog.search_artists = MagicMock(
        return_value=[
            {"browseId": "UC_CERATI", "name": "Gustavo Cerati", "coverUrl": "https://img.example/cerati.jpg"},
            {"browseId": "UC_SODA", "name": "Soda Stereo", "coverUrl": "https://img.example/soda.jpg"},
        ]
    )
    app.state.catalog.get_artist_sections = MagicMock(
        return_value=[
            {
                "level": 1,
                "itemName": "★ Top Songs",
                "callbackData": "playlist:OLAK_TOP",
                "coverUrl": "https://img.example/cerati.jpg",
                "year": 0,
            },
            {
                "level": 1,
                "itemName": "Bocanada",
                "callbackData": "album:MPREb_BOC",
                "coverUrl": "https://img.example/bocanada.jpg",
                "year": 1999,
            },
        ]
    )
    app.state.catalog.get_tracks_for_folder = MagicMock(
        return_value=[
            {
                "level": 0,
                "videoId": "4F-5KEN3Ljg",
                "itemName": "Puente",
                "artist": "Gustavo Cerati",
                "album": "Bocanada",
                "playableUrl": "http://127.0.0.1:18732/stream/4F-5KEN3Ljg",
                "coverUrl": "https://img.example/bocanada.jpg",
                "duration": "4:34",
                "year": 1999,
            }
        ]
    )

    with TestClient(app) as client:
        # Multi-word search using '+' separator normalizes cleanly and returns both Search bucket and real Artists
        r_art = client.get("/ampache/server/xml.server.php", params={"action": "artists", "filter": "gustavo+cerati"})
        assert r_art.status_code == 200
        artists = ET.fromstring(r_art.text).findall("artist")
        names = [a.findtext("name") for a in artists]
        assert names == ["★ Search: gustavo cerati", "Gustavo Cerati", "Soda Stereo"]
        app.state.catalog.search_artists.assert_called_once_with("gustavo cerati", limit=8)

        # Expanding Gustavo Cerati returns Top Songs and real Albums with years
        cerati_id = artists[1].attrib["id"]
        r_albs = client.get("/ampache/server/xml.server.php", params={"action": "artist_albums", "filter": cerati_id})
        albs = ET.fromstring(r_albs.text).findall("album")
        assert [(a.findtext("name"), a.findtext("year")) for a in albs] == [
            ("★ Top Songs", "0"),
            ("Bocanada", "1999"),
        ]

        # Expanding Bocanada returns clean track title without redundant artist suffix
        boc_id = albs[1].attrib["id"]
        r_songs = client.get("/ampache/server/xml.server.php", params={"action": "album_songs", "filter": boc_id})
        songs = ET.fromstring(r_songs.text).findall("song")
        assert len(songs) == 1
        assert songs[0].findtext("title") == "Puente"
        assert songs[0].findtext("artist") == "Gustavo Cerati"


def test_ampache_offline_cache_browsing_and_search_fallback(tmp_path: Path) -> None:
    from amarok_ytmusic.metadata_store import CachedTrack

    store = SettingsStore(config_dir=tmp_path / "cfg")
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)

    f1 = tmp_path / "puente.m4a"
    f1.write_bytes(b"A" * 2048)
    f2 = tmp_path / "engania.m4a"
    f2.write_bytes(b"B" * 2048)

    app.state.metadata_store.upsert_metadata(
        CachedTrack(
            video_id="4F-5KEN3Ljg",
            title="Puente",
            artist="Gustavo Cerati",
            album="Bocanada",
            duration_sec=274,
            like_status="LIKE",
            local_file_path=str(f1),
        )
    )
    app.state.metadata_store.upsert_metadata(
        CachedTrack(
            video_id="Ki7GrRTNYfU",
            title="Engaña",
            artist="Gustavo Cerati",
            album="Bocanada",
            duration_sec=252,
            like_status="INDIFFERENT",
            local_file_path=str(f2),
        )
    )

    # Simulate completely offline mode (catalog raises errors / returns empty)
    app.state.auth.is_authenticated = MagicMock(return_value=True)
    app.state.catalog.search_artists = MagicMock(return_value=[])
    app.state.catalog.get_root_folders = MagicMock(side_effect=RuntimeError("Offline"))
    app.state.catalog.get_tracks_for_folder = MagicMock(side_effect=RuntimeError("Offline"))

    with TestClient(app) as client:
        # 1. Root artists includes Offline Cache (id=4) and cached artist Gustavo Cerati
        r_art = client.get("/ampache/server/xml.server.php", params={"action": "artists"})
        artists = ET.fromstring(r_art.text).findall("artist")
        by_id = {a.attrib["id"]: a.findtext("name") for a in artists}
        assert by_id["4"] == "⬇ YouTube Music — Offline Cache"
        cerati_id = next(a.attrib["id"] for a in artists if a.findtext("name") == "Gustavo Cerati")

        # 2. Expand Offline Cache -> All Offline Songs (104) & Offline Liked Songs (105)
        r_albs = client.get("/ampache/server/xml.server.php", params={"action": "artist_albums", "filter": "4"})
        albs = ET.fromstring(r_albs.text).findall("album")
        assert [(a.attrib["id"], a.findtext("name")) for a in albs] == [
            ("104", "All Offline Songs"),
            ("105", "Offline Liked Songs"),
        ]

        # 3. Expand All Offline Songs -> both tracks; Offline Liked Songs -> only Puente
        r_all = client.get("/ampache/server/xml.server.php", params={"action": "album_songs", "filter": "104"})
        all_titles = {s.findtext("title") for s in ET.fromstring(r_all.text).findall("song")}
        assert all_titles == {"Puente — Gustavo Cerati", "Engaña — Gustavo Cerati"}

        r_liked = client.get("/ampache/server/xml.server.php", params={"action": "album_songs", "filter": "105"})
        liked_songs = ET.fromstring(r_liked.text).findall("song")
        assert len(liked_songs) == 1
        assert liked_songs[0].findtext("title") == "Puente — Gustavo Cerati"

        # 3b. Library Songs (102) and Quick Picks & Home (103) fall back to offline tracks when online fails or returns []
        r_lib = client.get("/ampache/server/xml.server.php", params={"action": "album_songs", "filter": "102"})
        lib_titles = {s.findtext("title") for s in ET.fromstring(r_lib.text).findall("song")}
        assert lib_titles == {"Puente — Gustavo Cerati", "Engaña — Gustavo Cerati"}

        app.state.catalog.get_tracks_for_folder = MagicMock(return_value=[])
        r_home = client.get("/ampache/server/xml.server.php", params={"action": "album_songs", "filter": "103"})
        home_titles = {s.findtext("title") for s in ET.fromstring(r_home.text).findall("song")}
        assert home_titles == {"Puente — Gustavo Cerati", "Engaña — Gustavo Cerati"}

        # 4. Bulk artist_songs on a cached artist works cleanly offline
        r_art_songs = client.get("/ampache/server/xml.server.php", params={"action": "artist_songs", "filter": cerati_id})
        assert len(ET.fromstring(r_art_songs.text).findall("song")) == 2

        # 5. Offline search falls back to local cached tracks
        r_s_art = client.get("/ampache/server/xml.server.php", params={"action": "artists", "filter": "puente"})
        s_aid = ET.fromstring(r_s_art.text).find("artist").attrib["id"]
        r_s_albs = client.get("/ampache/server/xml.server.php", params={"action": "artist_albums", "filter": s_aid})
        s_albs = ET.fromstring(r_s_albs.text).findall("album")
        assert any("Offline Matches" in (a.findtext("name") or "") for a in s_albs)

        r_flat_search = client.get("/ampache/server/xml.server.php", params={"action": "songs", "filter": "puente"})
        flat_songs = ET.fromstring(r_flat_search.text).findall("song")
        assert len(flat_songs) == 1
        assert "Puente" in (flat_songs[0].findtext("title") or "")


def test_ampache_session_rotation_triggers_401_and_rehandshake(tmp_path: Path) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)
    app.state.auth.is_authenticated = MagicMock(return_value=True)
    app.state.auth.authenticate_from_browser = MagicMock(
        return_value={"authenticated": True, "accountName": "Tester", "browser": "chrome"}
    )
    app.state.catalog.get_root_folders = MagicMock(
        return_value=[
            {
                "level": 1,
                "itemName": "Playlist: Focus",
                "callbackData": "playlist:PL_FOCUS",
                "coverUrl": "",
            }
        ]
    )
    app.state.catalog.get_tracks_for_folder = MagicMock(
        return_value=[
            {
                "level": 0,
                "videoId": "vid_rot_1",
                "itemName": "Track One",
                "artist": "Artist One",
                "album": "Focus",
                "playableUrl": "http://127.0.0.1:18732/stream/vid_rot_1",
                "duration": "3:00",
            }
        ]
    )

    with TestClient(app) as client:
        # 1. Initial handshake returns dynamic UTC timestamp (not static 2026-11-19) and auth token
        r_hs1 = client.get("/ampache/server/xml.server.php", params={"action": "handshake"})
        hs1_root = ET.fromstring(r_hs1.text)
        token1 = hs1_root.findtext("auth")
        assert token1
        update1 = hs1_root.findtext("update") or ""
        assert update1 != "2026-11-19T00:00:00Z"
        assert update1.endswith("Z")

        # 2. Catalog queries with current token return normal XML
        r_art1 = client.get("/ampache/server/xml.server.php", params={"action": "artists", "auth": token1})
        art1_root = ET.fromstring(r_art1.text)
        assert art1_root.find("error") is None
        assert len(art1_root.findall("artist")) >= 3

        r_songs1 = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "album_songs", "filter": "101", "auth": token1},
        )
        assert ET.fromstring(r_songs1.text).find("error") is None

        # 3. Cache clear rotates session token
        r_clear = client.post("/api/cache/clear")
        assert r_clear.status_code == 200
        token2 = app.state.ampache.session_token
        assert token2 != token1

        # 4. Re-authenticating via /api/auth/browser-extract also rotates session token
        r_auth = client.post("/api/auth/browser-extract", json={"browser": "chrome"})
        assert r_auth.status_code == 200
        assert r_auth.json()["ampacheSessionRotated"] is True
        token3 = app.state.ampache.session_token
        assert token3 not in (token1, token2)

        # 5. Any catalog query using OLD token returns Ampache <error code="401"> inside <root>
        for action, filt in (("artists", ""), ("artist_albums", "2"), ("album_songs", "101")):
            r_stale = client.get(
                "/ampache/server/xml.server.php",
                params={"action": action, "filter": filt, "auth": token1},
            )
            assert r_stale.status_code == 200
            stale_root = ET.fromstring(r_stale.text)
            err_el = stale_root.find("error")
            assert err_el is not None
            assert err_el.attrib.get("code") == "401"

        # 6. Amarok reauthenticate() sends ping & handshake with OLD token -> MUST NOT return <error>
        r_ping = client.get("/ampache/server/xml.server.php", params={"action": "ping", "auth": token1})
        ping_root = ET.fromstring(r_ping.text)
        assert ping_root.find("error") is None
        assert ping_root.findtext("compatible") == "350001"

        r_hs2 = client.get("/ampache/server/xml.server.php", params={"action": "handshake", "auth": token1})
        hs2_root = ET.fromstring(r_hs2.text)
        assert hs2_root.find("error") is None
        assert hs2_root.findtext("auth") == token3

        # 7. Catalog queries with NEW token return normal XML again
        r_art_new = client.get("/ampache/server/xml.server.php", params={"action": "artists", "auth": token3})
        art_new_root = ET.fromstring(r_art_new.text)
        assert art_new_root.find("error") is None
        assert len(art_new_root.findall("artist")) >= 3

    # 8. Rotated session_token persists in ampache_state.json across AmpacheBridge restart
    reloaded = AmpacheBridge(app.state.catalog, app.state.auth, state_path=store.ampache_state_path)
    assert reloaded.session_token == token3


def test_parse_search_query_modifiers() -> None:
    # Backward-compatible query normalization
    assert normalize_search_query('"gustavo cerati"') == "gustavo cerati"
    assert normalize_search_query("gustavo+cerati") == "gustavo cerati"
    assert normalize_search_query("gustavo_cerati") == "gustavo cerati"
    assert normalize_search_query("+ bien") == "+ bien"

    # Quoted inline modifiers
    s1 = parse_search_query('"modern crusaders group:artist/album sort:title"')
    assert s1.query == "modern crusaders"
    assert s1.group_level1 == "artist"
    assert s1.group_level2 == "album"
    assert s1.sort == "title_asc"
    assert s1.scope == "songs"

    # Unquoted '+' and '=' modifiers (Amarok query-maker safe)
    s2 = parse_search_query("modern+crusaders+group=artist+sort=za+only=all")
    assert s2.query == "modern crusaders"
    assert s2.group_level1 == "artist"
    assert s2.group_level2 == "none"
    assert s2.sort == "title_desc"
    assert s2.scope == "all"

    # Single-level group overrides L2 to none; redundant g1 == g2 collapses L2 to none
    s3 = parse_search_query('"enigma group:year"')
    assert s3.group_level1 == "year"
    assert s3.group_level2 == "none"

    s4 = parse_search_query('"enigma g1:artist g2:artist"')
    assert s4.group_level1 == "artist"
    assert s4.group_level2 == "none"

    s5 = parse_search_query('"enigma group:flat"')
    assert s5.group_level1 == "none"
    assert s5.group_level2 == "none"

    # Unrecognized colon/equals tokens stay part of the search query
    s6 = parse_search_query('"2001:space oddity"')
    assert s6.query == "2001:space oddity"
    assert s6.group_level1 == "default"


def _setup_custom_search_app(tmp_path: Path):
    store = SettingsStore(config_dir=tmp_path / "cfg")
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)
    app.state.auth.is_authenticated = MagicMock(return_value=True)

    sample_songs = [
        {
            "level": 0,
            "videoId": "vid_mc",
            "itemName": "Modern Crusaders",
            "artist": "Enigma",
            "album": "The Screen Behind The Mirror",
            "albumId": "MPREb_SCREEN",
            "playableUrl": "http://127.0.0.1:18732/stream/vid_mc",
            "coverUrl": "https://img/screen.jpg",
            "duration": "3:51",
            "year": 1999,
            "resultType": "song",
        },
        {
            "level": 0,
            "videoId": "vid_sad",
            "itemName": "Sadeness",
            "artist": "Enigma",
            "album": "MCMXC a.D.",
            "albumId": "MPREb_MCMXC",
            "playableUrl": "http://127.0.0.1:18732/stream/vid_sad",
            "coverUrl": "https://img/mcmxc.jpg",
            "duration": "4:15",
            "year": 1990,
            "resultType": "song",
        },
        {
            "level": 0,
            "videoId": "vid_cs",
            "itemName": "Crusaders' Song",
            "artist": "Jordi Savall",
            "album": "Jerusalem",
            "albumId": "MPREb_JER",
            "playableUrl": "http://127.0.0.1:18732/stream/vid_cs",
            "coverUrl": "https://img/jer.jpg",
            "duration": "6:56",
            "year": 2008,
            "resultType": "song",
        },
    ]
    sample_videos = [
        {
            "level": 0,
            "videoId": "vid_live",
            "itemName": "Modern Crusaders (Live)",
            "artist": "Enigma",
            "album": "Videos",
            "albumId": "",
            "playableUrl": "http://127.0.0.1:18732/stream/vid_live",
            "coverUrl": "https://img/live.jpg",
            "duration": "4:10",
            "year": 2000,
            "resultType": "video",
        }
    ]
    sample_albums = [
        {
            "browseId": "MPREb_SCREEN",
            "title": "The Screen Behind The Mirror",
            "artist": "Enigma",
            "year": 1999,
            "albumType": "Album",
            "coverUrl": "https://img/screen.jpg",
        },
        {
            "browseId": "MPREb_JER",
            "title": "Jerusalem",
            "artist": "Jordi Savall",
            "year": 2008,
            "albumType": "Album",
            "coverUrl": "https://img/jer.jpg",
        },
    ]
    sample_playlists = [
        {
            "playlistId": "PL_CRU",
            "title": "Crusaders Mix",
            "author": "DJ Test",
            "coverUrl": "https://img/pl.jpg",
        }
    ]
    sample_artists = [
        {"browseId": "UC_ENIGMA", "name": "Enigma", "coverUrl": "https://img/enigma.jpg"},
        {"browseId": "UC_SAVALL", "name": "Jordi Savall", "coverUrl": "https://img/savall.jpg"},
    ]

    def _fake_search_tracks(
        query: str,
        *,
        include_songs: bool = True,
        include_videos: bool = False,
        resolve_years: bool = False,
        metadata_store=None,
    ):
        out = []
        if include_songs:
            out.extend([dict(t) for t in sample_songs])
        if include_videos:
            out.extend([dict(t) for t in sample_videos])
        return out

    def _fake_folder_tracks(cb: str):
        if cb == "album:MPREb_SCREEN":
            return [
                {
                    "videoId": "vid_gate",
                    "itemName": "The Gate",
                    "artist": "Enigma",
                    "album": "The Screen Behind The Mirror",
                    "playableUrl": "http://127.0.0.1:18732/stream/vid_gate",
                    "duration": "2:03",
                    "year": 1999,
                },
                dict(sample_songs[0]),
            ]
        if cb == "search_songs:modern crusaders":
            return [dict(sample_songs[0]), dict(sample_songs[2])]
        return []

    app.state.catalog.search_tracks_for_grouping = MagicMock(side_effect=_fake_search_tracks)
    app.state.catalog.search_albums = MagicMock(return_value=sample_albums)
    app.state.catalog.search_playlists = MagicMock(return_value=sample_playlists)
    app.state.catalog.search_artists = MagicMock(return_value=sample_artists)
    app.state.catalog.get_tracks_for_folder = MagicMock(side_effect=_fake_folder_tracks)
    app.state.catalog.get_root_folders = MagicMock(return_value=[])
    return store, app


def test_ampache_custom_grouping_and_sorting_modes(tmp_path: Path) -> None:
    store, app = _setup_custom_search_app(tmp_path)

    with TestClient(app) as client:
        # 1. artist / album with relevance (rank-prefixed, clean track titles)
        r1 = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artists", "filter": '"modern crusaders group:artist/album"'},
        )
        artists1 = ET.fromstring(r1.text).findall("artist")
        assert [a.findtext("name") for a in artists1] == ["01. Enigma", "02. Jordi Savall"]

        enigma_id = artists1[0].attrib["id"]
        r1_albs = client.get("/ampache/server/xml.server.php", params={"action": "artist_albums", "filter": enigma_id})
        albs1 = ET.fromstring(r1_albs.text).findall("album")
        assert [a.findtext("name") for a in albs1] == [
            "01. The Screen Behind The Mirror (1999)",
            "02. MCMXC a.D. (1990)",
        ]
        assert all(a.findtext("year") == "0" for a in albs1)  # Avoids Amarok year-desc override

        r1_songs = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "album_songs", "filter": albs1[0].attrib["id"]},
        )
        songs1 = ET.fromstring(r1_songs.text).findall("song")
        assert [s.findtext("title") for s in songs1] == ["Modern Crusaders"]  # No redundant "— Enigma"

        # 2. artist / album with title_asc (clean unprefixed alphabetical)
        r2 = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artists", "filter": '"modern crusaders group:artist/album sort:title"'},
        )
        artists2 = ET.fromstring(r2.text).findall("artist")
        assert [a.findtext("name") for a in artists2] == ["Enigma", "Jordi Savall"]
        r2_albs = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artist_albums", "filter": artists2[0].attrib["id"]},
        )
        albs2 = ET.fromstring(r2_albs.text).findall("album")
        assert [a.findtext("name") for a in albs2] == [
            "MCMXC a.D. (1990)",
            "The Screen Behind The Mirror (1999)",
        ]

        # 3. artist / none (only by artist, tracks directly inside single album node)
        # Same-session name collision with step 2 disambiguates cleanly while keeping track titles clean
        r3 = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artists", "filter": '"modern crusaders group:artist sort:title"'},
        )
        artists3 = ET.fromstring(r3.text).findall("artist")
        assert [a.findtext("name") for a in artists3] == [
            "Enigma · modern crusaders",
            "Jordi Savall · modern crusaders",
        ]
        r3_albs = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artist_albums", "filter": artists3[0].attrib["id"]},
        )
        albs3 = ET.fromstring(r3_albs.text).findall("album")
        assert len(albs3) == 1
        r3_songs = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "album_songs", "filter": albs3[0].attrib["id"]},
        )
        assert [s.findtext("title") for s in ET.fromstring(r3_songs.text).findall("song")] == [
            "Modern Crusaders",
            "Sadeness",
        ]

        # 4. album / none with albums scope (full album tracklists)
        r4 = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artists", "filter": '"modern crusaders group:album only:albums sort:title"'},
        )
        artists4 = ET.fromstring(r4.text).findall("artist")
        assert [a.findtext("name") for a in artists4] == ["Jerusalem", "The Screen Behind The Mirror"]
        r4_albs = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artist_albums", "filter": artists4[1].attrib["id"]},
        )
        screen_alb_id = ET.fromstring(r4_albs.text).find("album").attrib["id"]
        r4_songs = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "album_songs", "filter": screen_alb_id},
        )
        assert [s.findtext("title") for s in ET.fromstring(r4_songs.text).findall("song")] == [
            "Modern Crusaders — Enigma",
            "The Gate — Enigma",
        ]

        # 5. year / none (newest first with rank prefix for relevance) & year / artist
        r5 = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artists", "filter": '"modern crusaders group:year"'},
        )
        artists5 = ET.fromstring(r5.text).findall("artist")
        assert [a.findtext("name") for a in artists5] == ["01. 2008", "02. 1999", "03. 1990"]

        r5b = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artists", "filter": '"modern crusaders group:year/artist sort:title"'},
        )
        artists5b = ET.fromstring(r5b.text).findall("artist")
        assert [a.findtext("name") for a in artists5b] == ["1990", "1999", "2008"]

        # 6. type / none and type / artist
        r6 = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artists", "filter": '"modern crusaders group:type"'},
        )
        artists6 = ET.fromstring(r6.text).findall("artist")
        assert [a.findtext("name") for a in artists6] == [
            "01. Songs",
            "02. Videos & Live",
            "03. Albums",
            "04. Playlists",
            "05. Artists",
        ]

        # 7. flat (none / none) sorted Z->A
        r7 = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artists", "filter": '"modern crusaders group:flat sort:za"'},
        )
        artists7 = ET.fromstring(r7.text).findall("artist")
        assert len(artists7) == 1
        r7_albs = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artist_albums", "filter": artists7[0].attrib["id"]},
        )
        r7_songs = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "album_songs", "filter": ET.fromstring(r7_albs.text).find("album").attrib["id"]},
        )
        assert [s.findtext("title") for s in ET.fromstring(r7_songs.text).findall("song")] == [
            "Sadeness — Enigma",
            "Modern Crusaders — Enigma",
            "Crusaders' Song — Jordi Savall",
        ]

        # 8. default mode with sort:za propagates sorting to search results
        app.state.catalog.get_root_folders = MagicMock(
            return_value=[
                {
                    "level": 1,
                    "itemName": "★ Top Songs: modern crusaders",
                    "callbackData": "search_songs:modern crusaders",
                    "coverUrl": "",
                    "year": 0,
                }
            ]
        )
        r8 = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artists", "filter": '"modern crusaders sort:za"'},
        )
        artists8 = ET.fromstring(r8.text).findall("artist")
        assert artists8[0].findtext("name").startswith("★ Search: modern crusaders")
        r8_albs = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artist_albums", "filter": artists8[0].attrib["id"]},
        )
        r8_songs = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "album_songs", "filter": ET.fromstring(r8_albs.text).find("album").attrib["id"]},
        )
        assert [s.findtext("title") for s in ET.fromstring(r8_songs.text).findall("song")] == [
            "Modern Crusaders — Enigma",
            "Crusaders' Song — Jordi Savall",
        ]

        # 9. Session collision disambiguation & reset on rotate_session()
        r_col = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artists", "filter": '"other query group:artist sort:title"'},
        )
        col_names = [a.findtext("name") for a in ET.fromstring(r_col.text).findall("artist")]
        assert col_names == ["Enigma · other query", "Jordi Savall · other query"]

        app.state.ampache.rotate_session()
        r_after_rot = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artists", "filter": '"other query group:artist sort:title"'},
        )
        after_names = [a.findtext("name") for a in ET.fromstring(r_after_rot.text).findall("artist")]
        assert after_names == ["Enigma", "Jordi Savall"]


def test_ampache_custom_grouping_offline_fallback(tmp_path: Path) -> None:
    from amarok_ytmusic.metadata_store import CachedTrack

    store = SettingsStore(config_dir=tmp_path / "cfg")
    s = store.load()
    s.search_group_level1 = "artist"
    s.search_group_level2 = "album"
    s.search_sort = "title_asc"
    store.save(s)

    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)
    f1 = tmp_path / "mc.m4a"
    f1.write_bytes(b"A" * 2048)
    app.state.metadata_store.upsert_metadata(
        CachedTrack(
            video_id="vid_off_mc",
            title="Modern Crusaders",
            artist="Enigma",
            album="The Screen Behind The Mirror",
            year=1999,
            duration_sec=231,
            local_file_path=str(f1),
        )
    )
    app.state.auth.is_authenticated = MagicMock(return_value=True)
    app.state.catalog.search_tracks_for_grouping = MagicMock(return_value=[])

    with TestClient(app) as client:
        r_art = client.get("/ampache/server/xml.server.php", params={"action": "artists", "filter": '"modern crusaders"'})
        artists = ET.fromstring(r_art.text).findall("artist")
        assert [a.findtext("name") for a in artists] == ["Enigma"]
        r_albs = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "artist_albums", "filter": artists[0].attrib["id"]},
        )
        albs = ET.fromstring(r_albs.text).findall("album")
        assert [a.findtext("name") for a in albs] == ["The Screen Behind The Mirror"]
        r_songs = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "album_songs", "filter": albs[0].attrib["id"]},
        )
        songs = ET.fromstring(r_songs.text).findall("song")
        assert [s_el.findtext("title") for s_el in songs] == ["Modern Crusaders"]


def test_ampache_discover_and_mixes_browsing(tmp_path: Path) -> None:
    store = SettingsStore(config_dir=tmp_path / "cfg")
    app = create_app(store=store, ipc_dir=tmp_path / "ipc", enable_ipc=False, enable_mpris=False)
    app.state.auth.is_authenticated = MagicMock(return_value=True)
    app.state.catalog.get_discover_folders = MagicMock(
        return_value=[
            {
                "level": 1,
                "itemName": "★ Your Daily Discover",
                "callbackData": "daily_discover",
                "coverUrl": "https://img/dd.jpg",
            },
            {
                "level": 1,
                "itemName": "Discover Mix",
                "callbackData": "playlist:RDTMAK5uy_DISCOVER",
                "coverUrl": "https://img/dm.jpg",
            },
        ]
    )
    app.state.catalog.get_tracks_for_folder = MagicMock(
        side_effect=lambda cb: (
            [
                {
                    "videoId": "dd_1",
                    "itemName": "Blood Like Lemonade",
                    "artist": "Morcheeba",
                    "album": "Blood Like Lemonade",
                    "playableUrl": "http://127.0.0.1:18732/stream/dd_1",
                    "duration": "4:52",
                }
            ]
            if cb == "daily_discover"
            else [
                {
                    "videoId": "dm_1",
                    "itemName": "Fresh Discovery",
                    "artist": "Artist Two",
                    "album": "Discover Mix",
                    "playableUrl": "http://127.0.0.1:18732/stream/dm_1",
                    "duration": "3:15",
                }
            ]
        )
    )

    with TestClient(app) as client:
        r_art = client.get("/ampache/server/xml.server.php", params={"action": "artists"})
        artists = ET.fromstring(r_art.text).findall("artist")
        assert any(
            a.attrib["id"] == "5" and a.findtext("name") == "✦ YouTube Music — Discover & Mixes"
            for a in artists
        )

        r_albs = client.get("/ampache/server/xml.server.php", params={"action": "artist_albums", "filter": "5"})
        albs = ET.fromstring(r_albs.text).findall("album")
        assert [a.findtext("name") for a in albs] == ["★ Your Daily Discover", "Discover Mix"]

        r_dd = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "album_songs", "filter": albs[0].attrib["id"]},
        )
        dd_songs = ET.fromstring(r_dd.text).findall("song")
        assert [s.findtext("title") for s in dd_songs] == ["Blood Like Lemonade — Morcheeba"]

        r_dm = client.get(
            "/ampache/server/xml.server.php",
            params={"action": "album_songs", "filter": albs[1].attrib["id"]},
        )
        dm_songs = ET.fromstring(r_dm.text).findall("song")
        assert [s.findtext("title") for s in dm_songs] == ["Fresh Discovery — Artist Two"]
