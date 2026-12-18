"""Ampache XML API bridge exposing YouTube Music natively inside Amarok 3.3+.

Amarok 3.3.3 ships a compiled C++/KF6 Ampache Internet Service plugin (`amarok_service_ampache.so`)
that talks to `<server_url>/server/xml.server.php`. Exposing our YouTube Music catalog over this
endpoint gives native Media Sources -> Internet -> Ampache (YouTube Music) browsing, search, cover
art, track durations, and playback via our local `/stream/<videoId>` Range proxy.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .auth import AuthManager, is_session_issue_error
from .config import (
    SEARCH_GROUP_LEVEL1_OPTIONS,
    SEARCH_GROUP_LEVEL2_OPTIONS,
    SEARCH_SCOPE_OPTIONS,
    SEARCH_SORT_OPTIONS,
)
from .metadata_store import MetadataStore
from .ytmusic_client import YTMusicCatalogClient

log = logging.getLogger("amarok_ytmusic.ampache")

DEFAULT_SESSION_TOKEN = "ytmusic-local-session"
_CATALOG_QUERY_ACTIONS = frozenset(
    {"artists", "artist_albums", "albums", "album_songs", "artist_songs", "songs"}
)

ARTIST_MY_LIBRARY = 1
ARTIST_MY_PLAYLISTS = 2
ARTIST_SAVED_ALBUMS = 3
ARTIST_OFFLINE_CACHE = 4
ARTIST_DISCOVER_MIXES = 5
ARTIST_IMPORTED_BASE = 40000
ARTIST_YT_SEARCH_BASE = 800000
ARTIST_DYNAMIC_GROUP_BASE = 950000

_MODIFIER_RE = re.compile(r"^(group|g|by|group1|g1|group2|g2|sort|s|order|scope|type|only)[:=](.+)$", re.IGNORECASE)
_RANK_PREFIX_RE = re.compile(r"^\d+\.\s+")
_DISAMBIG_SUFFIX_RE = re.compile(r"\s+·\s+.*$")

_GROUP_L1_ALIASES = {
    "default": "default",
    "mixed": "default",
    "artist": "artist",
    "artists": "artist",
    "album": "album",
    "albums": "album",
    "year": "year",
    "years": "year",
    "type": "type",
    "types": "type",
    "none": "none",
    "flat": "none",
}

_GROUP_L2_ALIASES = {
    "album": "album",
    "albums": "album",
    "artist": "artist",
    "artists": "artist",
    "year": "year",
    "years": "year",
    "type": "type",
    "types": "type",
    "none": "none",
    "flat": "none",
}

_SORT_ALIASES = {
    "relevance": "relevance",
    "rel": "relevance",
    "default": "relevance",
    "title": "title_asc",
    "title_asc": "title_asc",
    "title-asc": "title_asc",
    "az": "title_asc",
    "a-z": "title_asc",
    "asc": "title_asc",
    "title_desc": "title_desc",
    "title-desc": "title_desc",
    "za": "title_desc",
    "z-a": "title_desc",
    "desc": "title_desc",
}

_SCOPE_ALIASES = {
    "songs": "songs",
    "song": "songs",
    "videos": "videos",
    "video": "videos",
    "albums": "albums",
    "album": "albums",
    "playlists": "playlists",
    "playlist": "playlists",
    "artists": "artists",
    "artist": "artists",
    "all": "all",
}


@dataclass(frozen=True)
class SearchSpec:
    query: str
    group_level1: str = "default"
    group_level2: str = "album"
    sort: str = "relevance"
    scope: str = "songs"


def parse_search_query(
    raw: str,
    *,
    default_level1: str = "default",
    default_level2: str = "album",
    default_sort: str = "relevance",
    default_scope: str = "songs",
) -> SearchSpec:
    """Parse Amarok search filter text and optional inline grouping/sorting modifiers.

    Supports both quoted spaces (`"modern crusaders group:artist/album sort:title"`) and
    unquoted `+` / `=` joins (`modern+crusaders+group=artist/album+sort=title`).
    """
    l1 = default_level1 if default_level1 in SEARCH_GROUP_LEVEL1_OPTIONS else "default"
    l2 = default_level2 if default_level2 in SEARCH_GROUP_LEVEL2_OPTIONS else "album"
    sort = default_sort if default_sort in SEARCH_SORT_OPTIONS else "relevance"
    scope = default_scope if default_scope in SEARCH_SCOPE_OPTIONS else "songs"

    q = (raw or "").strip()
    if len(q) >= 2 and ((q[0] == '"' and q[-1] == '"') or (q[0] == "'" and q[-1] == "'")):
        q = q[1:-1].strip()

    if not q:
        return SearchSpec(query="", group_level1=l1, group_level2=l2, sort=sort, scope=scope)

    raw_tokens = re.split(r"\s+|(?<=\S)\+(?=\S)", q)
    query_tokens: list[str] = []

    for tok in raw_tokens:
        if not tok:
            continue
        m = _MODIFIER_RE.match(tok)
        if not m:
            cleaned = re.sub(r"(?<=\S)_+(?=\S)", " ", tok)
            query_tokens.append(cleaned)
            continue

        key = m.group(1).lower()
        val_raw = m.group(2).strip().lower()
        consumed = False

        if key in ("group", "g", "by"):
            if "/" in val_raw or "," in val_raw:
                sep = "/" if "/" in val_raw else ","
                parts = [p.strip() for p in val_raw.split(sep, 1)]
                if len(parts) == 2:
                    mapped_l1 = _GROUP_L1_ALIASES.get(parts[0])
                    mapped_l2 = _GROUP_L2_ALIASES.get(parts[1])
                    if mapped_l1 and mapped_l2:
                        l1 = mapped_l1
                        l2 = mapped_l2
                        consumed = True
            else:
                mapped_l1 = _GROUP_L1_ALIASES.get(val_raw)
                if mapped_l1:
                    l1 = mapped_l1
                    if mapped_l1 == "none":
                        l2 = "none"
                    elif mapped_l1 != "default":
                        l2 = "none"
                    consumed = True
        elif key in ("group1", "g1"):
            mapped_l1 = _GROUP_L1_ALIASES.get(val_raw)
            if mapped_l1:
                l1 = mapped_l1
                consumed = True
        elif key in ("group2", "g2"):
            mapped_l2 = _GROUP_L2_ALIASES.get(val_raw)
            if mapped_l2:
                l2 = mapped_l2
                consumed = True
        elif key in ("sort", "s", "order"):
            mapped_sort = _SORT_ALIASES.get(val_raw)
            if mapped_sort:
                sort = mapped_sort
                consumed = True
        elif key in ("scope", "type", "only"):
            mapped_scope = _SCOPE_ALIASES.get(val_raw)
            if mapped_scope:
                scope = mapped_scope
                consumed = True

        if not consumed:
            cleaned = re.sub(r"(?<=\S)_+(?=\S)", " ", tok)
            query_tokens.append(cleaned)

    if l1 == l2 and l1 != "none":
        l2 = "none"

    clean_query = " ".join(" ".join(query_tokens).split())
    return SearchSpec(query=clean_query, group_level1=l1, group_level2=l2, sort=sort, scope=scope)


def normalize_search_query(raw: str) -> str:
    """Clean search filter strings sent by Amarok's Ampache query maker.

    Amarok's AmpacheServiceQueryMaker::addFilter() has an upstream bug where unquoted spaces
    overwrite earlier words. Users can wrap multi-word queries in quotes ("gustavo cerati")
    or join terms with '+' or '_' (gustavo+cerati / gustavo_cerati), which we normalize cleanly.
    """
    return parse_search_query(raw).query


@dataclass
class AlbumEntry:
    album_id: int
    artist_id: int
    artist_name: str
    title: str
    callback_data: str
    cover_url: str = ""
    year: int = 0


def parse_duration_seconds(duration: str) -> int:
    """Convert YouTube Music duration strings like '3:45' or '1:02:10' into integer seconds."""
    if not duration:
        return 0
    parts = duration.strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 1:
        return nums[0]
    return 0


def _xml_response(root: ET.Element) -> str:
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _error_response(code: int, message: str) -> str:
    root = ET.Element("root")
    el = ET.SubElement(root, "error", {"code": str(code)})
    el.text = message
    return _xml_response(root)


class AmpacheBridge:
    """Translates Amarok's Ampache XML queries into authenticated YouTube Music catalog queries."""

    def __init__(
        self,
        catalog: YTMusicCatalogClient,
        auth_manager: AuthManager,
        state_path: Path | None = None,
        metadata_store: MetadataStore | None = None,
        on_session_issue: Callable[[str], None] | None = None,
    ) -> None:
        self.catalog = catalog
        self.auth = auth_manager
        self.state_path = state_path
        self.metadata_store = metadata_store
        self._on_session_issue = on_session_issue
        self._lock = threading.RLock()

        self._next_search_artist_id = 900001
        self._search_artist_by_query: dict[tuple[str, str], int] = {}
        self._search_query_by_artist: dict[int, str] = {}
        self._search_sort_by_artist: dict[int, str] = {}

        self._next_dynamic_group_artist_id = ARTIST_DYNAMIC_GROUP_BASE + 1
        self._dynamic_group_albums: dict[int, list[AlbumEntry]] = {}
        self._dynamic_group_by_sig: dict[str, tuple[int, str]] = {}
        self._dynamic_lazy_artist_by_id: dict[int, tuple[str, str, str, str]] = {}
        self._next_bucket_id = 1
        self._search_bucket_tracks: dict[str, list[dict[str, Any]]] = {}
        self._album_sort_by_id: dict[int, str] = {}
        self._served_artist_sigs: dict[str, str] = {}
        self._served_album_sigs: dict[tuple[str, str], str] = {}

        self._next_yt_artist_id = ARTIST_YT_SEARCH_BASE + 1
        self._yt_artist_id_by_browse_id: dict[str, int] = {}
        self._yt_artist_info_by_id: dict[int, tuple[str, str]] = {}

        self._next_cached_artist_id = ARTIST_IMPORTED_BASE
        self._cached_artist_id_by_name: dict[str, int] = {}
        self._cached_artist_name_by_id: dict[int, str] = {}

        self._next_album_id = 1000
        self._album_id_by_key: dict[str, int] = {}
        self._albums_by_id: dict[int, AlbumEntry] = {}

        self._next_song_id = 50000
        self._song_id_by_key: dict[tuple[int, str], int] = {}
        self._video_id_by_song_id: dict[int, str] = {}

        self._session_token: str = DEFAULT_SESSION_TOKEN
        self._catalog_updated_at: str = _utc_iso_now()

        self._load_state()

        # Register core static library albums
        self._register_fixed_album(
            101, ARTIST_MY_LIBRARY, "★ YouTube Music — My Library", "Liked Music", "liked"
        )
        self._register_fixed_album(
            102, ARTIST_MY_LIBRARY, "★ YouTube Music — My Library", "Library Songs", "library_songs"
        )
        self._register_fixed_album(
            103, ARTIST_MY_LIBRARY, "★ YouTube Music — My Library", "Quick Picks & Home", "home"
        )
        self._register_fixed_album(
            104, ARTIST_OFFLINE_CACHE, "⬇ YouTube Music — Offline Cache", "All Offline Songs", "offline_all"
        )
        self._register_fixed_album(
            105, ARTIST_OFFLINE_CACHE, "⬇ YouTube Music — Offline Cache", "Offline Liked Songs", "offline_liked"
        )

    def _load_state(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw.get("session_token"), str) and raw["session_token"].strip():
                self._session_token = raw["session_token"].strip()
            if isinstance(raw.get("catalog_updated_at"), str) and raw["catalog_updated_at"].strip():
                self._catalog_updated_at = raw["catalog_updated_at"].strip()
            self._next_album_id = max(1000, int(raw.get("next_album_id", 1000)))
            self._next_song_id = max(50000, int(raw.get("next_song_id", 50000)))
            self._next_yt_artist_id = max(
                ARTIST_YT_SEARCH_BASE + 1, int(raw.get("next_yt_artist_id", ARTIST_YT_SEARCH_BASE + 1))
            )
            for aid_s, info in raw.get("yt_artists", {}).items():
                if isinstance(info, list) and len(info) == 2:
                    aid = int(aid_s)
                    bid, name = str(info[0]), str(info[1])
                    self._yt_artist_id_by_browse_id[bid] = aid
                    self._yt_artist_info_by_id[aid] = (bid, name)
            for item in raw.get("albums", []):
                entry = AlbumEntry(
                    album_id=int(item["album_id"]),
                    artist_id=int(item["artist_id"]),
                    artist_name=str(item["artist_name"]),
                    title=str(item["title"]),
                    callback_data=str(item["callback_data"]),
                    cover_url=str(item.get("cover_url", "")),
                    year=int(item.get("year", 0)),
                )
                self._album_id_by_key[f"{entry.artist_id}:{entry.callback_data}"] = entry.album_id
                self._albums_by_id[entry.album_id] = entry
            for k_str, sid_val in raw.get("songs", {}).items():
                if ":" in k_str:
                    alb_s, vid = k_str.split(":", 1)
                    alb_id = int(alb_s)
                    sid = int(sid_val)
                    self._song_id_by_key[(alb_id, vid)] = sid
                    self._video_id_by_song_id[sid] = vid
        except Exception as exc:
            log.warning("Could not load Ampache state from %s: %s", self.state_path, exc)

    def _save_state(self) -> None:
        if not self.state_path:
            return
        try:
            with self._lock:
                # Persist non-search albums (playlist/library albums) and recent songs & YT artists
                albums_payload = [
                    asdict(e)
                    for e in self._albums_by_id.values()
                    if e.artist_id
                    in (ARTIST_MY_LIBRARY, ARTIST_MY_PLAYLISTS, ARTIST_SAVED_ALBUMS, ARTIST_DISCOVER_MIXES)
                ]
                songs_items = list(self._song_id_by_key.items())[-3000:]
                songs_payload = {f"{alb_id}:{vid}": sid for (alb_id, vid), sid in songs_items}
                yt_artists_items = list(self._yt_artist_info_by_id.items())[-500:]
                yt_artists_payload = {str(aid): [bid, name] for aid, (bid, name) in yt_artists_items}
                payload = {
                    "session_token": self._session_token,
                    "catalog_updated_at": self._catalog_updated_at,
                    "next_album_id": self._next_album_id,
                    "next_song_id": self._next_song_id,
                    "next_yt_artist_id": self._next_yt_artist_id,
                    "yt_artists": yt_artists_payload,
                    "albums": albums_payload,
                    "songs": songs_payload,
                }
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except Exception as exc:
            log.warning("Could not save Ampache state to %s: %s", self.state_path, exc)

    def _register_fixed_album(
        self,
        album_id: int,
        artist_id: int,
        artist_name: str,
        title: str,
        callback_data: str,
        cover_url: str = "",
        year: int = 0,
    ) -> AlbumEntry:
        entry = AlbumEntry(
            album_id=album_id,
            artist_id=artist_id,
            artist_name=artist_name,
            title=title,
            callback_data=callback_data,
            cover_url=cover_url,
            year=year,
        )
        self._album_id_by_key[callback_data] = album_id
        self._albums_by_id[album_id] = entry
        return entry

    def _register_dynamic_album(
        self,
        artist_id: int,
        artist_name: str,
        title: str,
        callback_data: str,
        cover_url: str = "",
        year: int = 0,
    ) -> AlbumEntry:
        key = f"{artist_id}:{callback_data}"
        with self._lock:
            existing_id = self._album_id_by_key.get(key)
            if existing_id is None:
                self._next_album_id += 1
                existing_id = self._next_album_id
                self._album_id_by_key[key] = existing_id
            entry = AlbumEntry(
                album_id=existing_id,
                artist_id=artist_id,
                artist_name=artist_name,
                title=title,
                callback_data=callback_data,
                cover_url=cover_url,
                year=year,
            )
            self._albums_by_id[existing_id] = entry
            return entry

    def _get_or_create_search_artist(self, query: str, sort_mode: str = "relevance") -> tuple[int, str]:
        norm = normalize_search_query(query)
        key = (norm.lower(), sort_mode)
        with self._lock:
            aid = self._search_artist_by_query.get(key)
            if aid is None:
                aid = self._next_search_artist_id
                self._next_search_artist_id += 1
                self._search_artist_by_query[key] = aid
                self._search_query_by_artist[aid] = norm
                self._search_sort_by_artist[aid] = sort_mode
            base_label = f"★ Search: {norm}"
            sig = f"default:{norm.lower()}:{sort_mode}"
            label = self._disambiguate_artist_name(base_label, sig, sort_mode)
            return aid, label

    def _disambiguate_artist_name(self, name: str, sig: str, query_hint: str) -> str:
        clean = name.strip() or "Unknown Artist"
        with self._lock:
            existing = self._served_artist_sigs.get(clean.lower())
            if existing is None or existing == sig:
                self._served_artist_sigs[clean.lower()] = sig
                return clean
            candidate = f"{clean} · {query_hint}"
            existing2 = self._served_artist_sigs.get(candidate.lower())
            if existing2 is None or existing2 == sig:
                self._served_artist_sigs[candidate.lower()] = sig
                return candidate
            idx = 2
            while True:
                cand_n = f"{clean} · {query_hint} ({idx})"
                ex_n = self._served_artist_sigs.get(cand_n.lower())
                if ex_n is None or ex_n == sig:
                    self._served_artist_sigs[cand_n.lower()] = sig
                    return cand_n
                idx += 1

    def _disambiguate_album_title(self, artist_name: str, title: str, sig: str, query_hint: str) -> str:
        clean_art = artist_name.strip().lower()
        clean_title = title.strip() or "Untitled"
        with self._lock:
            key = (clean_art, clean_title.lower())
            existing = self._served_album_sigs.get(key)
            if existing is None or existing == sig:
                self._served_album_sigs[key] = sig
                return clean_title
            candidate = f"{clean_title} · {query_hint}"
            key2 = (clean_art, candidate.lower())
            existing2 = self._served_album_sigs.get(key2)
            if existing2 is None or existing2 == sig:
                self._served_album_sigs[key2] = sig
                return candidate
            idx = 2
            while True:
                cand_n = f"{clean_title} · {query_hint} ({idx})"
                k_n = (clean_art, cand_n.lower())
                ex_n = self._served_album_sigs.get(k_n)
                if ex_n is None or ex_n == sig:
                    self._served_album_sigs[k_n] = sig
                    return cand_n
                idx += 1

    @staticmethod
    def _prune_old_entries(mapping: dict[Any, Any], max_size: int = 500) -> None:
        while len(mapping) > max_size:
            oldest_key = next(iter(mapping))
            mapping.pop(oldest_key, None)

    @staticmethod
    def _sort_entries(
        items: list[Any],
        sort_mode: str,
        key_fn: Callable[[Any], str],
        *,
        year_mode: bool = False,
    ) -> list[Any]:
        if year_mode:
            def _year_num(val: str) -> int:
                return int(val) if val.isdigit() else 0

            if sort_mode == "title_asc":
                return sorted(
                    items,
                    key=lambda x: (
                        1 if _year_num(key_fn(x)) == 0 else 0,
                        _year_num(key_fn(x)),
                        key_fn(x).casefold(),
                    ),
                )
            # Both "relevance" and "title_desc" sort newest years first, Unknown Year last
            return sorted(
                items,
                key=lambda x: (
                    1 if _year_num(key_fn(x)) == 0 else 0,
                    -_year_num(key_fn(x)),
                    key_fn(x).casefold(),
                ),
            )

        if sort_mode == "title_asc":
            return sorted(items, key=lambda x: key_fn(x).casefold())
        if sort_mode == "title_desc":
            return sorted(items, key=lambda x: key_fn(x).casefold(), reverse=True)
        return list(items)

    @staticmethod
    def _format_ranked_label(idx: int, total: int, label: str, sort_mode: str) -> str:
        if total > 1 and sort_mode != "title_asc":
            width = 3 if total >= 100 else 2
            return f"{idx:0{width}d}. {label}"
        return label

    @staticmethod
    def _clean_parent_artist_name(artist_name: str) -> str:
        cleaned = _RANK_PREFIX_RE.sub("", artist_name.strip())
        cleaned = _DISAMBIG_SUFFIX_RE.sub("", cleaned)
        return cleaned.strip()

    def _get_or_create_yt_artist(self, browse_id: str, artist_name: str) -> int:
        bid = browse_id.strip()
        name = artist_name.strip()
        with self._lock:
            aid = self._yt_artist_id_by_browse_id.get(bid)
            if aid is None:
                aid = self._next_yt_artist_id
                self._next_yt_artist_id += 1
                self._yt_artist_id_by_browse_id[bid] = aid
            self._yt_artist_info_by_id[aid] = (bid, name)
            return aid

    def _get_or_create_cached_artist(self, artist_name: str) -> int:
        key = artist_name.strip().lower()
        with self._lock:
            aid = self._cached_artist_id_by_name.get(key)
            if aid is None:
                aid = self._next_cached_artist_id
                self._next_cached_artist_id += 1
                self._cached_artist_id_by_name[key] = aid
                self._cached_artist_name_by_id[aid] = artist_name.strip()
            return aid

    def _get_song_id(self, album_id: int, video_id: str) -> int:
        key = (album_id, video_id)
        with self._lock:
            sid = self._song_id_by_key.get(key)
            if sid is None:
                self._next_song_id += 1
                sid = self._next_song_id
                self._song_id_by_key[key] = sid
            self._video_id_by_song_id[sid] = video_id
            return sid

    @property
    def session_token(self) -> str:
        with self._lock:
            return self._session_token

    def rotate_session(self) -> str:
        """Issue a fresh Ampache session token so stale Amarok requests trigger reauthenticate()."""
        with self._lock:
            self._session_token = f"ytmusic-{uuid.uuid4().hex[:12]}"
            self._catalog_updated_at = _utc_iso_now()
            self._served_artist_sigs.clear()
            self._served_album_sigs.clear()
            self._dynamic_group_albums.clear()
            self._dynamic_group_by_sig.clear()
            self._dynamic_lazy_artist_by_id.clear()
            self._search_bucket_tracks.clear()
            self._search_artist_by_query.clear()
            self._search_query_by_artist.clear()
            self._search_sort_by_artist.clear()
            self._album_sort_by_id.clear()
            token = self._session_token
        self._save_state()
        log.info("Rotated Ampache session token to trigger Amarok collection reload")
        return token

    def get_video_id_for_song_id(self, song_id: int) -> str | None:
        with self._lock:
            return self._video_id_by_song_id.get(song_id)

    def handle_action(
        self,
        action: str,
        filter_val: str = "",
        limit: int = 0,
        item_id: int = 0,
        rating: int = -1,
        auth_token: str = "",
    ) -> str:
        action = (action or "").strip().lower()
        filter_val = (filter_val or "").strip()

        if action in _CATALOG_QUERY_ACTIONS:
            provided = (auth_token or "").strip()
            if provided:
                with self._lock:
                    current_token = self._session_token
                if provided != current_token:
                    log.info(
                        "Ampache action=%s received stale auth token; returning 401 to trigger Amarok reauthenticate",
                        action,
                    )
                    return _error_response(401, "Session refreshed; reauthenticating")

        try:
            if action == "ping":
                return self._handle_ping()
            if action == "handshake":
                return self._handle_handshake()
            if action == "artists":
                res = self._handle_artists(filter_val)
                if filter_val:
                    self._save_state()
                return res
            if action == "artist_albums":
                res = self._handle_artist_albums(filter_val, limit=limit)
                self._save_state()
                return res
            if action == "albums":
                res = self._handle_albums(filter_val, limit=limit)
                self._save_state()
                return res
            if action == "album_songs":
                res = self._handle_album_songs(filter_val, limit=limit)
                self._save_state()
                return res
            if action == "artist_songs":
                res = self._handle_artist_songs(filter_val, limit=limit)
                self._save_state()
                return res
            if action == "songs":
                res = self._handle_songs(filter_val, limit=limit)
                self._save_state()
                return res
            if action == "rate":
                return self._handle_rate(item_id=item_id or (int(filter_val) if filter_val.isdigit() else 0), rating=rating)
        except Exception as exc:
            log.exception("Ampache action=%s (filter=%r) failed: %s", action, filter_val, exc)
            return _xml_response(ET.Element("root"))

        # Fallback empty valid XML root for any optional Ampache action
        return _xml_response(ET.Element("root"))

    def _handle_rate(self, item_id: int, rating: int) -> str:
        root = ET.Element("root")
        vid = self.get_video_id_for_song_id(item_id)
        if not vid:
            return _xml_response(root)
        yt_rating = "LIKE" if rating >= 4 else ("DISLIKE" if rating == 1 else "INDIFFERENT")
        if self.metadata_store:
            self.metadata_store.set_user_rating(vid, max(0, min(10, rating * 2)), yt_rating)
        self.catalog.rate_track(vid, yt_rating)
        ET.SubElement(root, "result").text = "ok"
        return _xml_response(root)

    def _handle_ping(self) -> str:
        root = ET.Element("root")
        ET.SubElement(root, "compatible").text = "350001"
        ET.SubElement(root, "version").text = "350001"
        ET.SubElement(root, "api").text = "350001"
        return _xml_response(root)

    def _handle_handshake(self) -> str:
        with self._lock:
            token = self._session_token
            updated = self._catalog_updated_at
        root = ET.Element("root")
        ET.SubElement(root, "auth").text = token
        ET.SubElement(root, "api").text = "350001"
        ET.SubElement(root, "update").text = updated
        ET.SubElement(root, "add").text = updated
        ET.SubElement(root, "clean").text = updated
        return _xml_response(root)

    def _append_artist(self, root: ET.Element, artist_id: int, name: str) -> None:
        el = ET.SubElement(root, "artist", {"id": str(artist_id)})
        ET.SubElement(el, "name").text = name

    def _append_album(self, root: ET.Element, entry: AlbumEntry) -> None:
        el = ET.SubElement(root, "album", {"id": str(entry.album_id)})
        ET.SubElement(el, "name").text = entry.title
        art_el = ET.SubElement(el, "artist", {"id": str(entry.artist_id)})
        art_el.text = entry.artist_name
        ET.SubElement(el, "year").text = str(entry.year or 0)
        ET.SubElement(el, "disk").text = "1"
        ET.SubElement(el, "art").text = entry.cover_url

    def _append_song(
        self,
        root: ET.Element,
        album_entry: AlbumEntry,
        track: dict[str, Any],
        track_num: int,
    ) -> None:
        video_id = str(track.get("videoId") or "")
        if not video_id:
            return
        song_id = self._get_song_id(album_entry.album_id, video_id)
        title = str(track.get("itemName") or "Untitled Track")
        artist_str = str(track.get("artist") or "").strip()
        # Show the actual track artist in the title when the parent Ampache artist is a virtual bucket
        # (omit redundant suffix when already browsing inside that exact artist node)
        clean_parent_artist = self._clean_parent_artist_name(album_entry.artist_name)
        same_as_parent = artist_str.lower() == clean_parent_artist.lower()
        display_title = (
            f"{title} — {artist_str}"
            if artist_str and artist_str != "Unknown Artist" and not same_as_parent
            else title
        )

        el = ET.SubElement(root, "song", {"id": str(song_id)})
        ET.SubElement(el, "title").text = display_title
        art_el = ET.SubElement(el, "artist", {"id": str(album_entry.artist_id)})
        art_el.text = album_entry.artist_name
        alb_el = ET.SubElement(el, "album", {"id": str(album_entry.album_id)})
        alb_el.text = album_entry.title
        ET.SubElement(el, "track").text = str(track_num)
        ET.SubElement(el, "time").text = str(parse_duration_seconds(str(track.get("duration") or "")))
        cached = self.metadata_store.get_track(video_id) if self.metadata_store else None
        if cached and cached.effective_amarok_rating() > 0:
            ET.SubElement(el, "rating").text = str(max(1, round(cached.effective_amarok_rating() / 2.0)))
        elif album_entry.callback_data == "liked":
            ET.SubElement(el, "rating").text = "5"
        ET.SubElement(el, "url").text = str(track.get("playableUrl") or "")
        art_url = str(track.get("coverUrl") or album_entry.cover_url or "")
        if cached and cached.cover_local_path:
            art_url = f"{self.auth.get_settings().base_url}/cover/{video_id}"
        ET.SubElement(el, "art").text = art_url

    def _handle_artists(self, filter_val: str) -> str:
        root = ET.Element("root")
        settings = self.auth.get_settings()
        spec = parse_search_query(
            filter_val,
            default_level1=settings.search_group_level1,
            default_level2=settings.search_group_level2,
            default_sort=settings.search_sort,
            default_scope=settings.search_scope,
        )
        if spec.query:
            if spec.group_level1 == "default" and spec.scope == "songs":
                # 1. Unified search bucket (Top Songs, Videos, matching Albums & Playlists)
                aid, label = self._get_or_create_search_artist(spec.query, sort_mode=spec.sort)
                self._append_artist(root, aid, label)

                # 2. Real YouTube Music artists matching the search query (expandable into Top Songs, Albums & Singles)
                seen_names: set[str] = set()
                for artist in self.catalog.search_artists(spec.query, limit=8):
                    bid = str(artist.get("browseId") or "").strip()
                    name = str(artist.get("name") or "").strip()
                    if not bid or not name:
                        continue
                    yt_aid = self._get_or_create_yt_artist(bid, name)
                    self._search_sort_by_artist[yt_aid] = spec.sort
                    self._append_artist(root, yt_aid, name)
                    seen_names.add(name.lower())

                # 3. Any matching cached/local artists not already returned by YouTube Music search
                if self.metadata_store:
                    q_low = spec.query.lower()
                    for artist_name in self.metadata_store.list_cached_artists():
                        if q_low in artist_name.lower() and artist_name.lower() not in seen_names:
                            cached_aid = self._get_or_create_cached_artist(artist_name)
                            self._search_sort_by_artist[cached_aid] = spec.sort
                            self._append_artist(root, cached_aid, artist_name)
                            seen_names.add(artist_name.lower())

                return _xml_response(root)

            return self._handle_custom_search_artists(root, spec)

        has_offline = bool(self.metadata_store and self.metadata_store.list_offline_tracks(limit=1))

        if not self.auth.is_authenticated():
            settings = self.auth.get_settings()
            self._append_artist(
                root,
                ARTIST_MY_LIBRARY,
                f"Sign in at {settings.base_url} (or type in search bar)",
            )
            if has_offline:
                self._append_artist(root, ARTIST_OFFLINE_CACHE, "⬇ YouTube Music — Offline Cache")
                assert self.metadata_store is not None
                for artist_name in self.metadata_store.list_cached_artists():
                    aid = self._get_or_create_cached_artist(artist_name)
                    self._append_artist(root, aid, artist_name)
            return _xml_response(root)

        self._append_artist(root, ARTIST_MY_LIBRARY, "★ YouTube Music — My Library")
        self._append_artist(root, ARTIST_MY_PLAYLISTS, "♫ YouTube Music — My Playlists")
        self._append_artist(root, ARTIST_SAVED_ALBUMS, "◎ YouTube Music — Saved Albums")
        self._append_artist(root, ARTIST_DISCOVER_MIXES, "✦ YouTube Music — Discover & Mixes")
        if has_offline:
            self._append_artist(root, ARTIST_OFFLINE_CACHE, "⬇ YouTube Music — Offline Cache")

        # Also surface real artists from the cached/imported metadata store (with real albums & cover art!)
        if self.metadata_store:
            for artist_name in self.metadata_store.list_cached_artists():
                aid = self._get_or_create_cached_artist(artist_name)
                self._append_artist(root, aid, artist_name)

        return _xml_response(root)

    @staticmethod
    def _track_group_label(track: dict[str, Any], dim: str, query: str, *, is_level1: bool) -> str:
        if dim == "artist":
            return str(track.get("artist") or "").strip() or "Unknown Artist"
        if dim == "album":
            return str(track.get("album") or "").strip() or "Singles"
        if dim == "year":
            yr = int(track.get("year") or 0)
            return str(yr) if yr > 0 else "Unknown Year"
        if dim == "type":
            return "★ Videos & Live" if track.get("resultType") == "video" else "★ Songs"
        return f"★ Search: {query}" if is_level1 else f"★ Matches: {query}"

    def _register_dynamic_group_artist(self, sig: str, raw_name: str, query_hint: str) -> tuple[int, str]:
        with self._lock:
            existing = self._dynamic_group_by_sig.get(sig)
            if existing is not None:
                return existing
            display_name = self._disambiguate_artist_name(raw_name, sig, query_hint)
            aid = self._next_dynamic_group_artist_id
            self._next_dynamic_group_artist_id += 1
            self._dynamic_group_by_sig[sig] = (aid, display_name)
            self._prune_old_entries(self._dynamic_group_by_sig, 500)
            return aid, display_name

    def _store_bucket_tracks(self, tracks: list[dict[str, Any]]) -> str:
        with self._lock:
            bid = f"b{self._next_bucket_id}"
            self._next_bucket_id += 1
            self._search_bucket_tracks[bid] = tracks
            self._prune_old_entries(self._search_bucket_tracks, 500)
            return bid

    def _build_album_entries_from_items(
        self,
        artist_id: int,
        artist_name: str,
        items: list[dict[str, Any]],
        sort_mode: str,
        sig_prefix: str,
        query_hint: str,
        *,
        year_mode: bool = False,
    ) -> list[AlbumEntry]:
        """Build sorted, rank-prefixed, collision-safe Level-2 AlbumEntry objects."""
        sorted_items = self._sort_entries(
            items, sort_mode, lambda x: str(x.get("label") or ""), year_mode=year_mode
        )
        total = len(sorted_items)
        distinct_years = {int(x.get("year") or 0) for x in sorted_items}
        mixed_years = len(distinct_years) > 1
        entries: list[AlbumEntry] = []

        for idx, item in enumerate(sorted_items, start=1):
            raw_label = str(item.get("label") or "Untitled")
            yr = int(item.get("year") or 0)
            if total > 1 and sort_mode != "title_asc":
                disp = self._format_ranked_label(idx, total, raw_label, sort_mode)
                if yr > 0 and not year_mode and f"({yr})" not in disp:
                    disp = f"{disp} ({yr})"
                xml_year = 0
            elif total > 1 and sort_mode == "title_asc" and (year_mode or mixed_years):
                disp = f"{raw_label} ({yr})" if (yr > 0 and not year_mode and f"({yr})" not in raw_label) else raw_label
                xml_year = 0
            else:
                disp = raw_label
                xml_year = yr

            final_title = self._disambiguate_album_title(
                artist_name, disp, f"{sig_prefix}:{item.get('sigKey', raw_label)}", query_hint
            )
            cb = str(item.get("callbackData") or "")
            if not cb and "tracks" in item:
                bucket_id = self._store_bucket_tracks(item["tracks"])
                cb = f"search_bucket:{bucket_id}"
            entry = self._register_dynamic_album(
                artist_id,
                artist_name,
                final_title,
                cb,
                cover_url=str(item.get("coverUrl") or ""),
                year=xml_year,
            )
            self._album_sort_by_id[entry.album_id] = sort_mode
            entries.append(entry)

        return entries

    def _build_track_l2_items(
        self,
        tracks: list[dict[str, Any]],
        l2_dim: str,
        spec: SearchSpec,
        *,
        flat_label: str | None = None,
    ) -> list[dict[str, Any]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for t in tracks:
            key = (
                flat_label
                if (l2_dim == "none" and flat_label)
                else self._track_group_label(t, l2_dim, spec.query, is_level1=False)
            )
            grouped.setdefault(key, []).append(t)

        items: list[dict[str, Any]] = []
        for l2_key, sub_tracks in grouped.items():
            sorted_tracks = self._sort_entries(
                sub_tracks, spec.sort, lambda t: str(t.get("itemName") or "")
            )
            first_cover = next((str(t.get("coverUrl") or "") for t in sorted_tracks if t.get("coverUrl")), "")
            first_year = next((int(t.get("year") or 0) for t in sorted_tracks if int(t.get("year") or 0) > 0), 0)
            items.append(
                {
                    "label": l2_key,
                    "sigKey": l2_key,
                    "year": first_year,
                    "coverUrl": first_cover,
                    "tracks": sorted_tracks,
                }
            )
        return items

    def _offline_fallback_tracks(self, query: str) -> list[dict[str, Any]]:
        if not self.metadata_store:
            return []
        return [
            self._cached_track_to_dict(ct, include_artist=True)
            for ct in self.metadata_store.list_tracks(limit=100, query=query, offline_only=True)
        ]

    def _handle_custom_search_artists(self, root: ET.Element, spec: SearchSpec) -> str:
        spec_sig = f"{spec.group_level1}/{spec.group_level2}/{spec.sort}/{spec.scope}/{spec.query.lower()}"

        # Case A: Top-level grouped by Result Type (Songs, Videos & Live, Albums, Playlists, Artists)
        if spec.group_level1 == "type":
            if spec.scope in ("songs", "all"):
                bucket_kinds = ["songs", "videos", "albums", "playlists", "artists"]
            else:
                bucket_kinds = [spec.scope]
            if self.metadata_store and self.metadata_store.list_tracks(limit=1, query=spec.query, offline_only=True):
                bucket_kinds.append("offline")

            raw_buckets: list[tuple[str, str, list[dict[str, Any]], bool]] = []
            for kind in bucket_kinds:
                if kind == "songs":
                    tracks = self.catalog.search_tracks_for_grouping(
                        spec.query,
                        include_songs=True,
                        include_videos=False,
                        resolve_years=(spec.group_level2 == "year"),
                        metadata_store=self.metadata_store,
                    )
                    if tracks:
                        l2_items = self._build_track_l2_items(
                            tracks, spec.group_level2, spec, flat_label=f"★ Songs: {spec.query}"
                        )
                        raw_buckets.append(("songs", "Songs", l2_items, spec.group_level2 == "year"))
                elif kind == "videos":
                    tracks = self.catalog.search_tracks_for_grouping(
                        spec.query,
                        include_songs=False,
                        include_videos=True,
                        resolve_years=(spec.group_level2 == "year"),
                        metadata_store=self.metadata_store,
                    )
                    if tracks:
                        l2_items = self._build_track_l2_items(
                            tracks, spec.group_level2, spec, flat_label=f"★ Videos & Live: {spec.query}"
                        )
                        raw_buckets.append(("videos", "Videos & Live", l2_items, spec.group_level2 == "year"))
                elif kind == "albums":
                    albums = self.catalog.search_albums(spec.query, limit=12)
                    if albums:
                        l2_items = [
                            {
                                "label": f"{alb['title']} — {alb['artist']}",
                                "sigKey": alb["browseId"],
                                "year": int(alb.get("year") or 0),
                                "coverUrl": str(alb.get("coverUrl") or ""),
                                "callbackData": f"album:{alb['browseId']}",
                            }
                            for alb in albums
                        ]
                        raw_buckets.append(("albums", "Albums", l2_items, False))
                elif kind == "playlists":
                    playlists = self.catalog.search_playlists(spec.query, limit=10)
                    if playlists:
                        l2_items = [
                            {
                                "label": pl["title"],
                                "sigKey": pl["playlistId"],
                                "year": 0,
                                "coverUrl": str(pl.get("coverUrl") or ""),
                                "callbackData": f"playlist:{pl['playlistId']}",
                            }
                            for pl in playlists
                        ]
                        raw_buckets.append(("playlists", "Playlists", l2_items, False))
                elif kind == "artists":
                    artists = self.catalog.search_artists(spec.query, limit=10)
                    if artists:
                        l2_items = [
                            {
                                "label": art["name"],
                                "sigKey": art["browseId"],
                                "year": 0,
                                "coverUrl": str(art.get("coverUrl") or ""),
                                "callbackData": f"artist_top_any:{art['browseId']}",
                            }
                            for art in artists
                        ]
                        raw_buckets.append(("artists", "Artists", l2_items, False))
                elif kind == "offline":
                    l2_items = [
                        {
                            "label": f"⬇ Offline Matches: {spec.query}",
                            "sigKey": f"offline:{spec.query}",
                            "year": 0,
                            "coverUrl": "",
                            "callbackData": f"offline_search:{spec.query}",
                        }
                    ]
                    raw_buckets.append(("offline", "Offline Cache", l2_items, False))

            sorted_buckets = self._sort_entries(raw_buckets, spec.sort, lambda b: b[1])
            total_b = len(sorted_buckets)
            for idx, (kind, raw_label, l2_items, is_yr) in enumerate(sorted_buckets, start=1):
                ranked = self._format_ranked_label(idx, total_b, raw_label, spec.sort)
                aid, disp_name = self._register_dynamic_group_artist(
                    f"{spec_sig}:type:{kind}", ranked, spec.query
                )
                entries = self._build_album_entries_from_items(
                    aid,
                    disp_name,
                    l2_items,
                    spec.sort,
                    f"{spec_sig}:type:{kind}",
                    spec.query,
                    year_mode=is_yr,
                )
                with self._lock:
                    self._dynamic_group_albums[aid] = entries
                    self._prune_old_entries(self._dynamic_group_albums, 500)
                self._append_artist(root, aid, disp_name)
            return _xml_response(root)

        # Case B: Albums scope (returns matching albums grouped by artist/album/year/none)
        if spec.scope == "albums":
            albums = self.catalog.search_albums(spec.query, limit=20)
            grouped_albs: dict[str, list[dict[str, Any]]] = {}
            for alb in albums:
                if spec.group_level1 == "artist":
                    l1_key = str(alb.get("artist") or "Unknown Artist")
                elif spec.group_level1 == "album":
                    l1_key = str(alb.get("title") or "Untitled Album")
                elif spec.group_level1 == "year":
                    yr = int(alb.get("year") or 0)
                    l1_key = str(yr) if yr > 0 else "Unknown Year"
                else:
                    l1_key = f"★ Search: {spec.query}"
                alb_label = (
                    f"{alb['title']} — {alb['artist']}"
                    if spec.group_level1 in ("year", "none")
                    else str(alb["title"])
                )
                grouped_albs.setdefault(l1_key, []).append(
                    {
                        "label": alb_label,
                        "sigKey": alb["browseId"],
                        "year": int(alb.get("year") or 0),
                        "coverUrl": str(alb.get("coverUrl") or ""),
                        "callbackData": f"album:{alb['browseId']}",
                    }
                )
            sorted_l1 = self._sort_entries(
                list(grouped_albs.keys()),
                spec.sort,
                lambda k: k,
                year_mode=(spec.group_level1 == "year"),
            )
            total_l1 = len(sorted_l1)
            for idx, l1_key in enumerate(sorted_l1, start=1):
                ranked = self._format_ranked_label(idx, total_l1, l1_key, spec.sort)
                aid, disp_name = self._register_dynamic_group_artist(
                    f"{spec_sig}:l1:{l1_key}", ranked, spec.query
                )
                entries = self._build_album_entries_from_items(
                    aid,
                    disp_name,
                    grouped_albs[l1_key],
                    spec.sort,
                    f"{spec_sig}:l1:{l1_key}",
                    spec.query,
                )
                with self._lock:
                    self._dynamic_group_albums[aid] = entries
                    self._prune_old_entries(self._dynamic_group_albums, 500)
                self._append_artist(root, aid, disp_name)
            return _xml_response(root)

        # Case C: Playlists scope
        if spec.scope == "playlists":
            playlists = self.catalog.search_playlists(spec.query, limit=15)
            grouped_pls: dict[str, list[dict[str, Any]]] = {}
            for pl in playlists:
                if spec.group_level1 == "artist":
                    l1_key = str(pl.get("author") or "Community Playlist")
                elif spec.group_level1 == "album":
                    l1_key = str(pl.get("title") or "Untitled Playlist")
                else:
                    l1_key = f"★ Search: {spec.query}"
                grouped_pls.setdefault(l1_key, []).append(
                    {
                        "label": str(pl["title"]),
                        "sigKey": pl["playlistId"],
                        "year": 0,
                        "coverUrl": str(pl.get("coverUrl") or ""),
                        "callbackData": f"playlist:{pl['playlistId']}",
                    }
                )
            sorted_l1 = self._sort_entries(list(grouped_pls.keys()), spec.sort, lambda k: k)
            total_l1 = len(sorted_l1)
            for idx, l1_key in enumerate(sorted_l1, start=1):
                ranked = self._format_ranked_label(idx, total_l1, l1_key, spec.sort)
                aid, disp_name = self._register_dynamic_group_artist(
                    f"{spec_sig}:pl:{l1_key}", ranked, spec.query
                )
                entries = self._build_album_entries_from_items(
                    aid,
                    disp_name,
                    grouped_pls[l1_key],
                    spec.sort,
                    f"{spec_sig}:pl:{l1_key}",
                    spec.query,
                )
                with self._lock:
                    self._dynamic_group_albums[aid] = entries
                    self._prune_old_entries(self._dynamic_group_albums, 500)
                self._append_artist(root, aid, disp_name)
            return _xml_response(root)

        # Case D: Artists scope (real matching artists sorted by spec.sort, expanding lazily)
        if spec.scope == "artists":
            artist_items: list[tuple[str, str, str]] = []
            seen_names: set[str] = set()
            for artist in self.catalog.search_artists(spec.query, limit=12):
                bid = str(artist.get("browseId") or "").strip()
                name = str(artist.get("name") or "").strip()
                if bid and name and name.lower() not in seen_names:
                    artist_items.append(("yt_artist", bid, name))
                    seen_names.add(name.lower())
            if self.metadata_store:
                q_low = spec.query.lower()
                for cname in self.metadata_store.list_cached_artists():
                    if q_low in cname.lower() and cname.lower() not in seen_names:
                        artist_items.append(("cached_artist", cname, cname))
                        seen_names.add(cname.lower())

            sorted_artists = self._sort_entries(artist_items, spec.sort, lambda x: x[2])
            total_a = len(sorted_artists)
            for idx, (kind, ref, raw_name) in enumerate(sorted_artists, start=1):
                ranked = self._format_ranked_label(idx, total_a, raw_name, spec.sort)
                aid, disp_name = self._register_dynamic_group_artist(
                    f"{spec_sig}:art:{kind}:{ref}", ranked, spec.query
                )
                with self._lock:
                    self._dynamic_lazy_artist_by_id[aid] = (kind, ref, raw_name, spec.sort)
                    self._prune_old_entries(self._dynamic_lazy_artist_by_id, 500)
                self._append_artist(root, aid, disp_name)
            return _xml_response(root)

        # Case E: Track-centric customizable grouping (songs / videos / all)
        tracks = self.catalog.search_tracks_for_grouping(
            spec.query,
            include_songs=(spec.scope in ("songs", "all")),
            include_videos=(spec.scope in ("videos", "all")),
            resolve_years=(spec.group_level1 == "year" or spec.group_level2 == "year"),
            metadata_store=self.metadata_store,
        )
        if not tracks:
            tracks = self._offline_fallback_tracks(spec.query)
        if not tracks:
            return _xml_response(root)

        grouped_l1: dict[str, list[dict[str, Any]]] = {}
        for t in tracks:
            l1_key = self._track_group_label(t, spec.group_level1, spec.query, is_level1=True)
            grouped_l1.setdefault(l1_key, []).append(t)

        sorted_l1 = self._sort_entries(
            list(grouped_l1.keys()),
            spec.sort,
            lambda k: k,
            year_mode=(spec.group_level1 == "year"),
        )
        total_l1 = len(sorted_l1)
        for idx, l1_key in enumerate(sorted_l1, start=1):
            ranked = self._format_ranked_label(idx, total_l1, l1_key, spec.sort)
            aid, disp_name = self._register_dynamic_group_artist(
                f"{spec_sig}:l1:{l1_key}", ranked, spec.query
            )
            l2_items = self._build_track_l2_items(grouped_l1[l1_key], spec.group_level2, spec)
            entries = self._build_album_entries_from_items(
                aid,
                disp_name,
                l2_items,
                spec.sort,
                f"{spec_sig}:l1:{l1_key}",
                spec.query,
                year_mode=(spec.group_level2 == "year"),
            )
            with self._lock:
                self._dynamic_group_albums[aid] = entries
                self._prune_old_entries(self._dynamic_group_albums, 500)
            self._append_artist(root, aid, disp_name)

        return _xml_response(root)

    def _albums_for_artist(self, artist_id: int) -> list[AlbumEntry]:
        if artist_id == ARTIST_OFFLINE_CACHE:
            if not self.metadata_store:
                return []
            offline = self.metadata_store.list_offline_tracks(limit=1)
            if not offline:
                return []
            settings = self.auth.get_settings()
            fallback_cover = (
                f"{settings.base_url}/cover/{offline[0].video_id}"
                if offline[0].cover_local_path
                else offline[0].cover_url
            )
            entries = [self._albums_by_id[104]]
            if self.metadata_store.list_offline_tracks(liked_only=True, limit=1):
                entries.append(self._albums_by_id[105])
            if fallback_cover:
                for e in entries:
                    if not e.cover_url:
                        e.cover_url = fallback_cover
            return entries

        if artist_id == ARTIST_MY_LIBRARY:
            if not self.auth.is_authenticated():
                return []
            # Attach cover art from the most recently cached track if static albums have no cover yet
            fallback_cover = ""
            if self.metadata_store:
                recent = self.metadata_store.list_tracks(limit=1)
                if recent and (recent[0].cover_local_path or recent[0].cover_url):
                    settings = self.auth.get_settings()
                    fallback_cover = (
                        f"{settings.base_url}/cover/{recent[0].video_id}"
                        if recent[0].cover_local_path
                        else recent[0].cover_url
                    )
            entries = [
                self._albums_by_id[101],
                self._albums_by_id[102],
                self._albums_by_id[103],
            ]
            if fallback_cover:
                for e in entries:
                    if not e.cover_url:
                        e.cover_url = fallback_cover
            return entries

        if artist_id == ARTIST_MY_PLAYLISTS:
            folders = self.catalog.get_root_folders("")
            entries: list[AlbumEntry] = []
            for f in folders:
                cb = str(f.get("callbackData") or "")
                if cb.startswith("playlist:"):
                    name = str(f.get("itemName") or "").removeprefix("Playlist: ").strip()
                    entries.append(
                        self._register_dynamic_album(
                            ARTIST_MY_PLAYLISTS,
                            "♫ YouTube Music — My Playlists",
                            name or "Untitled Playlist",
                            cb,
                            cover_url=str(f.get("coverUrl") or ""),
                        )
                    )
            return entries

        if artist_id == ARTIST_SAVED_ALBUMS:
            folders = self.catalog.get_root_folders("")
            entries = []
            for f in folders:
                cb = str(f.get("callbackData") or "")
                if cb.startswith("album:"):
                    name = str(f.get("itemName") or "").removeprefix("Album: ").strip()
                    entries.append(
                        self._register_dynamic_album(
                            ARTIST_SAVED_ALBUMS,
                            "◎ YouTube Music — Saved Albums",
                            name or "Untitled Album",
                            cb,
                            cover_url=str(f.get("coverUrl") or ""),
                        )
                    )
            return entries

        if artist_id == ARTIST_DISCOVER_MIXES:
            if not self.auth.is_authenticated():
                return []
            try:
                folders = self.catalog.get_discover_folders()
            except Exception as exc:
                log.warning("Discover & Mixes lookup failed: %s", exc)
                folders = []
            entries = []
            for f in folders:
                cb = str(f.get("callbackData") or "")
                if not cb or cb.startswith("info:"):
                    continue
                entries.append(
                    self._register_dynamic_album(
                        ARTIST_DISCOVER_MIXES,
                        "✦ YouTube Music — Discover & Mixes",
                        str(f.get("itemName") or "Discover"),
                        cb,
                        cover_url=str(f.get("coverUrl") or ""),
                    )
                )
            return entries

        # Real imported artist from SQLite metadata cache
        with self._lock:
            cached_artist_name = self._cached_artist_name_by_id.get(artist_id)
            lazy_artist = self._dynamic_lazy_artist_by_id.get(artist_id)
            dynamic_entries = self._dynamic_group_albums.get(artist_id)
        if dynamic_entries is not None:
            return list(dynamic_entries)

        if lazy_artist:
            kind, ref, artist_name, sort_mode = lazy_artist
            if kind == "yt_artist":
                sections = self.catalog.get_artist_sections(ref, artist_name)
                sorted_sections = self._sort_entries(
                    sections, sort_mode, lambda f: str(f.get("itemName") or "")
                )
                entries: list[AlbumEntry] = []
                total = len(sorted_sections)
                for idx, f in enumerate(sorted_sections, start=1):
                    cb = str(f.get("callbackData") or "")
                    if not cb or cb.startswith("info:"):
                        continue
                    raw_title = str(f.get("itemName") or "Results")
                    yr = int(f.get("year") or 0)
                    disp_title = self._format_ranked_label(idx, total, raw_title, sort_mode)
                    xml_year = yr
                    if total > 1 and sort_mode != "title_asc":
                        if yr > 0 and f"({yr})" not in disp_title:
                            disp_title = f"{disp_title} ({yr})"
                        xml_year = 0
                    entry = self._register_dynamic_album(
                        artist_id,
                        artist_name,
                        disp_title,
                        cb,
                        cover_url=str(f.get("coverUrl") or ""),
                        year=xml_year,
                    )
                    self._album_sort_by_id[entry.album_id] = sort_mode
                    entries.append(entry)
                return entries
            if kind == "cached_artist" and self.metadata_store:
                settings = self.auth.get_settings()
                tracks = self.metadata_store.list_tracks_by_artist(ref)
                by_album: dict[str, tuple[str, int]] = {}
                for t in tracks:
                    alb = t.album or "Singles"
                    if alb not in by_album:
                        cov = f"{settings.base_url}/cover/{t.video_id}" if t.cover_local_path else t.cover_url
                        by_album[alb] = (cov, t.year)
                sorted_albs = self._sort_entries(
                    list(by_album.items()), sort_mode, lambda item: item[0]
                )
                entries = []
                total = len(sorted_albs)
                for idx, (alb_name, (cov, yr)) in enumerate(sorted_albs, start=1):
                    disp_title = self._format_ranked_label(idx, total, alb_name, sort_mode)
                    xml_year = 0 if (total > 1 and sort_mode != "title_asc") else yr
                    entry = self._register_dynamic_album(
                        artist_id,
                        artist_name,
                        disp_title,
                        f"cached_album:{ref}::{alb_name}",
                        cover_url=cov,
                        year=xml_year,
                    )
                    self._album_sort_by_id[entry.album_id] = sort_mode
                    entries.append(entry)
                return entries

        if cached_artist_name and self.metadata_store:
            settings = self.auth.get_settings()
            tracks = self.metadata_store.list_tracks_by_artist(cached_artist_name)
            by_album = {}
            for t in tracks:
                alb = t.album or "Singles"
                if alb not in by_album:
                    cov = f"{settings.base_url}/cover/{t.video_id}" if t.cover_local_path else t.cover_url
                    by_album[alb] = (cov, t.year)
            entries = []
            for alb_name, (cov, yr) in by_album.items():
                entries.append(
                    self._register_dynamic_album(
                        artist_id,
                        cached_artist_name,
                        alb_name,
                        f"cached_album:{cached_artist_name}::{alb_name}",
                        cover_url=cov,
                        year=yr,
                    )
                )
            return entries

        # Real YouTube Music artist discovered via search (Top Songs + full Albums + Singles)
        with self._lock:
            yt_artist = self._yt_artist_info_by_id.get(artist_id)
            art_sort = self._search_sort_by_artist.get(artist_id, "relevance")
        if yt_artist:
            browse_id, artist_name = yt_artist
            sections = self.catalog.get_artist_sections(browse_id, artist_name)
            entries = []
            for f in sections:
                cb = str(f.get("callbackData") or "")
                if not cb or cb.startswith("info:"):
                    continue
                entry = self._register_dynamic_album(
                    artist_id,
                    artist_name,
                    str(f.get("itemName") or "Results"),
                    cb,
                    cover_url=str(f.get("coverUrl") or ""),
                    year=int(f.get("year") or 0),
                )
                self._album_sort_by_id[entry.album_id] = art_sort
                entries.append(entry)
            return entries

        # Dynamic search artist (Songs + Videos + matching Albums & Playlists + Offline Matches)
        query = self._search_query_by_artist.get(artist_id)
        if query:
            sort_mode = self._search_sort_by_artist.get(artist_id, "relevance")
            entries = []
            if self.metadata_store and self.metadata_store.list_tracks(limit=1, query=query, offline_only=True):
                off_entry = self._register_dynamic_album(
                    artist_id,
                    f"★ Search: {query}",
                    f"⬇ Offline Matches: {query}",
                    f"offline_search:{query}",
                )
                self._album_sort_by_id[off_entry.album_id] = sort_mode
                entries.append(off_entry)
            try:
                folders = self.catalog.get_root_folders(query)
            except Exception as exc:
                log.warning("Online search folders failed for %r (offline?): %s", query, exc)
                folders = []
            for f in folders:
                cb = str(f.get("callbackData") or "")
                if not cb or cb.startswith("info:"):
                    continue
                entry = self._register_dynamic_album(
                    artist_id,
                    f"★ Search: {query}",
                    str(f.get("itemName") or "Results"),
                    cb,
                    cover_url=str(f.get("coverUrl") or ""),
                    year=int(f.get("year") or 0),
                )
                self._album_sort_by_id[entry.album_id] = sort_mode
                entries.append(entry)
            return entries

        return []

    def _handle_artist_albums(self, filter_val: str, limit: int = 0) -> str:
        root = ET.Element("root")
        try:
            artist_id = int(filter_val)
        except ValueError:
            return _xml_response(root)

        entries = self._albums_for_artist(artist_id)
        if limit > 0:
            entries = entries[:limit]
        for entry in entries:
            self._append_album(root, entry)
        return _xml_response(root)

    def _handle_albums(self, filter_val: str, limit: int = 0) -> str:
        root = ET.Element("root")
        entries: list[AlbumEntry] = []
        settings = self.auth.get_settings()
        spec = parse_search_query(
            filter_val,
            default_level1=settings.search_group_level1,
            default_level2=settings.search_group_level2,
            default_sort=settings.search_sort,
            default_scope=settings.search_scope,
        )
        if spec.query:
            aid, _ = self._get_or_create_search_artist(spec.query, sort_mode=spec.sort)
            entries = self._albums_for_artist(aid)
        else:
            for aid in (ARTIST_MY_LIBRARY, ARTIST_MY_PLAYLISTS, ARTIST_SAVED_ALBUMS):
                entries.extend(self._albums_for_artist(aid))

        if limit > 0:
            entries = entries[:limit]
        for entry in entries:
            self._append_album(root, entry)
        return _xml_response(root)

    def _cached_track_to_dict(self, ct: Any, *, include_artist: bool = True) -> dict[str, Any]:
        settings = self.auth.get_settings()
        return {
            "videoId": ct.video_id,
            "itemName": ct.title or ct.video_id,
            "artist": ct.artist if include_artist else "",
            "album": getattr(ct, "album", "") or "Singles",
            "year": int(getattr(ct, "year", 0) or 0),
            "resultType": "song",
            "playableUrl": settings.stream_url(ct.video_id),
            "duration": f"{ct.duration_sec // 60}:{ct.duration_sec % 60:02d}" if ct.duration_sec else "",
            "coverUrl": f"{settings.base_url}/cover/{ct.video_id}" if ct.cover_local_path else ct.cover_url,
        }

    def _tracks_for_album_entry(self, entry: AlbumEntry, limit: int = 0) -> list[dict[str, Any]]:
        cb = entry.callback_data
        with self._lock:
            sort_mode = self._album_sort_by_id.get(entry.album_id, "relevance")

        if cb.startswith("search_bucket:"):
            bucket_id = cb.split(":", 1)[1]
            with self._lock:
                tracks = list(self._search_bucket_tracks.get(bucket_id, []))
            if limit > 0:
                tracks = tracks[:limit]
            return tracks

        if cb.startswith("artist_top_any:"):
            browse_id = cb.split(":", 1)[1]
            sections = self.catalog.get_artist_sections(browse_id)
            target_cb = ""
            for sec in sections:
                sec_cb = str(sec.get("callbackData") or "")
                if sec_cb.startswith("playlist:") or sec_cb.startswith("artist_top:"):
                    target_cb = sec_cb
                    break
            if not target_cb:
                return []
            tracks = self.catalog.get_tracks_for_folder(target_cb)
            tracks = self._sort_entries(tracks, sort_mode, lambda t: str(t.get("itemName") or ""))
            if limit > 0:
                tracks = tracks[:limit]
            return tracks

        if cb.startswith("cached_album:") and self.metadata_store:
            rest = cb.split(":", 1)[1]
            artist_name, alb_name = rest.split("::", 1) if "::" in rest else (rest, "")
            cached_tracks = [
                t
                for t in self.metadata_store.list_tracks_by_artist(artist_name)
                if (t.album or "Singles") == alb_name
            ]
            tracks = [self._cached_track_to_dict(ct, include_artist=False) for ct in cached_tracks]
            tracks = self._sort_entries(tracks, sort_mode, lambda t: str(t.get("itemName") or ""))
            if limit > 0:
                tracks = tracks[:limit]
            return tracks

        if cb == "offline_all" and self.metadata_store:
            tracks_list = self.metadata_store.list_offline_tracks(liked_only=False, limit=limit or 500)
            return [self._cached_track_to_dict(ct, include_artist=True) for ct in tracks_list]

        if cb == "offline_liked" and self.metadata_store:
            tracks_list = self.metadata_store.list_offline_tracks(liked_only=True, limit=limit or 500)
            return [self._cached_track_to_dict(ct, include_artist=True) for ct in tracks_list]

        if cb.startswith("offline_search:") and self.metadata_store:
            q = cb.split(":", 1)[1]
            tracks_list = self.metadata_store.list_tracks(limit=limit or 200, query=q, offline_only=True)
            tracks = [self._cached_track_to_dict(ct, include_artist=True) for ct in tracks_list]
            tracks = self._sort_entries(tracks, sort_mode, lambda t: str(t.get("itemName") or ""))
            if limit > 0:
                tracks = tracks[:limit]
            return tracks

        try:
            tracks = self.catalog.get_tracks_for_folder(cb)
        except Exception as exc:
            if self._on_session_issue and self.auth.is_authenticated() and is_session_issue_error(exc):
                self._on_session_issue(str(exc))
            log.warning("Online track fetch failed for %s (offline?): %s", cb, exc)
            tracks = []
        if not tracks and self.metadata_store:
            if cb == "liked":
                tracks = [
                    self._cached_track_to_dict(ct, include_artist=True)
                    for ct in self.metadata_store.list_offline_tracks(liked_only=True, limit=limit or 500)
                ]
            elif cb in ("library_songs", "home", "daily_discover"):
                tracks = [
                    self._cached_track_to_dict(ct, include_artist=True)
                    for ct in self.metadata_store.list_offline_tracks(liked_only=False, limit=limit or 500)
                ]
            elif cb.startswith("search_songs:"):
                q = cb.split(":", 1)[1]
                tracks = [
                    self._cached_track_to_dict(ct, include_artist=True)
                    for ct in self.metadata_store.list_tracks(limit=limit or 100, query=q, offline_only=True)
                ]
        if sort_mode != "relevance":
            tracks = self._sort_entries(tracks, sort_mode, lambda t: str(t.get("itemName") or ""))
        if limit > 0:
            tracks = tracks[:limit]
        return tracks

    def _handle_album_songs(self, filter_val: str, limit: int = 0) -> str:
        root = ET.Element("root")
        try:
            album_id = int(filter_val)
        except ValueError:
            return _xml_response(root)

        with self._lock:
            entry = self._albums_by_id.get(album_id)
        if not entry:
            return _xml_response(root)

        tracks = self._tracks_for_album_entry(entry, limit=limit)
        for idx, track in enumerate(tracks, start=1):
            self._append_song(root, entry, track, idx)
        return _xml_response(root)

    def _handle_artist_songs(self, filter_val: str, limit: int = 0) -> str:
        root = ET.Element("root")
        try:
            artist_id = int(filter_val)
        except ValueError:
            return _xml_response(root)

        albums = self._albums_for_artist(artist_id)
        count = 0
        # Keep artist-level bulk expansion responsive by capping at the first 3 albums if many exist
        for entry in albums[:3]:
            tracks = self._tracks_for_album_entry(entry)
            for idx, track in enumerate(tracks, start=1):
                if limit > 0 and count >= limit:
                    return _xml_response(root)
                self._append_song(root, entry, track, idx)
                count += 1
        return _xml_response(root)

    def _handle_songs(self, filter_val: str, limit: int = 0) -> str:
        root = ET.Element("root")
        settings = self.auth.get_settings()
        spec = parse_search_query(
            filter_val,
            default_level1=settings.search_group_level1,
            default_level2=settings.search_group_level2,
            default_sort=settings.search_sort,
            default_scope=settings.search_scope,
        )
        if spec.query:
            aid, label = self._get_or_create_search_artist(spec.query, sort_mode=spec.sort)
            entry = self._register_dynamic_album(
                aid, label, f"★ Top Songs: {spec.query}", f"search_songs:{spec.query}"
            )
            self._album_sort_by_id[entry.album_id] = spec.sort
            tracks = self._tracks_for_album_entry(entry, limit=limit)
            if not tracks and self.metadata_store:
                tracks = [
                    self._cached_track_to_dict(ct, include_artist=True)
                    for ct in self.metadata_store.list_tracks(
                        limit=limit or 100, query=spec.query, offline_only=True
                    )
                ]
                tracks = self._sort_entries(tracks, spec.sort, lambda t: str(t.get("itemName") or ""))
            for idx, track in enumerate(tracks, start=1):
                self._append_song(root, entry, track, idx)
            return _xml_response(root)

        if self.auth.is_authenticated():
            entry = self._albums_by_id[101]
            tracks = self._tracks_for_album_entry(entry, limit=limit)
            for idx, track in enumerate(tracks, start=1):
                self._append_song(root, entry, track, idx)
        elif self.metadata_store:
            entry = self._albums_by_id[104]
            tracks = self._tracks_for_album_entry(entry, limit=limit)
            for idx, track in enumerate(tracks, start=1):
                self._append_song(root, entry, track, idx)
        return _xml_response(root)
