"""MPRIS2 D-Bus monitor for Amarok: Now-Playing state, auto metadata import, scrobbling, and rating sync."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr

from jeepney import DBusAddress, Properties, new_method_call
from jeepney.io.blocking import open_dbus_connection
from jeepney.wrappers import unwrap_msg

from .auth import AuthManager
from .metadata_store import MetadataStore, format_last_played
from .track_importer import TrackImporter
from .ytmusic_client import YTMusicCatalogClient

log = logging.getLogger("amarok_ytmusic.mpris")

AMAROK_BUS_NAME = "org.mpris.MediaPlayer2.amarok"
AMAROK_COLLECTION_BUS = "org.kde.amarok"
MPRIS_OBJECT_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"

PLAYER_ADDR = DBusAddress(
    MPRIS_OBJECT_PATH,
    bus_name=AMAROK_BUS_NAME,
    interface=MPRIS_PLAYER_IFACE,
)
COLLECTION_ADDR = DBusAddress(
    "/Collection",
    bus_name=AMAROK_COLLECTION_BUS,
    interface="org.kde.amarok.Collection",
)
DBUS_ADDR = DBusAddress(
    "/org/freedesktop/DBus",
    bus_name="org.freedesktop.DBus",
    interface="org.freedesktop.DBus",
)
AMAROK_MAIN_APP_ADDR = DBusAddress(
    "/MainApplication",
    bus_name=AMAROK_COLLECTION_BUS,
    interface="org.kde.amarok.App",
)
AMAROK_MPRIS_ROOT_ADDR = DBusAddress(
    MPRIS_OBJECT_PATH,
    bus_name=AMAROK_BUS_NAME,
    interface="org.mpris.MediaPlayer2",
)
AMAROK_FDO_APP_ADDR = DBusAddress(
    "/org/kde/amarok",
    bus_name=AMAROK_COLLECTION_BUS,
    interface="org.freedesktop.Application",
)

STREAM_VID_RE = re.compile(r"/stream/([A-Za-z0-9_-]{6,20})(?:$|\?)")
COMMENT_VID_RE = re.compile(r"ytmusic:([A-Za-z0-9_-]{6,20})\b")
POLL_INTERVAL_SECONDS = 3.0
SCROBBLE_THRESHOLD_SECONDS = 15.0
LOCAL_COLLECTION_TTL_SECONDS = 15.0
ALLOWED_CONTROLS = {"PlayPause", "Play", "Pause", "Next", "Previous", "Stop"}
POISONED_TRACK_TTL_SECONDS = 900.0
POISONED_FAST_POLL_WINDOW_SECONDS = 8.0
POISONED_FAST_POLL_INTERVAL_SECONDS = 0.4
POISONED_ADVANCE_MARGIN_SECONDS = 1.2


def parse_amarok_dbus_datetime(val: Any) -> float:
    """Convert Amarok's D-Bus QDateTime representation (or timestamp/ISO string) to Unix epoch seconds."""
    if not val:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val) if val > 0 else 0.0
    if isinstance(val, str):
        try:
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            return max(0.0, dt.timestamp())
        except ValueError:
            return 0.0
    # Qt D-Bus QDateTime struct: ((year, month, day), (hour, minute, second, msec), timespec)
    if isinstance(val, (tuple, list)) and len(val) >= 2:
        date_part, time_part = val[0], val[1]
        if (
            isinstance(date_part, (tuple, list))
            and len(date_part) >= 3
            and isinstance(time_part, (tuple, list))
            and len(time_part) >= 3
        ):
            y, mo, d = int(date_part[0]), int(date_part[1]), int(date_part[2])
            h, mi, s = int(time_part[0]), int(time_part[1]), int(time_part[2])
            if y >= 1970 and 1 <= mo <= 12 and 1 <= d <= 31 and 0 <= h <= 23 and 0 <= mi <= 59 and 0 <= s <= 59:
                spec = int(val[2]) if len(val) >= 3 else 0
                try:
                    if spec == 1:  # Qt::UTC
                        return datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp()
                    return datetime(y, mo, d, h, mi, s).timestamp()
                except ValueError:
                    return 0.0
    return 0.0


def extract_video_id_from_url(url: str) -> str:
    """Extract a YouTube video_id from a local /stream/<videoId> URL, or empty string."""
    if not url:
        return ""
    m = STREAM_VID_RE.search(url)
    return m.group(1) if m else ""


def extract_video_id_from_comment(comments: Any) -> str:
    """Extract a YouTube video_id from MPRIS xesam:comment (used for imported Local Collection files)."""
    if not comments:
        return ""
    items = comments if isinstance(comments, (list, tuple)) else [comments]
    for c in items:
        m = COMMENT_VID_RE.search(str(c))
        if m:
            return m.group(1)
    return ""


def rating_float_to_like_status(rating: float) -> str | None:
    """Map an MPRIS2 userRating float (0.0..1.0) to a YouTube Music LikeStatus string."""
    if rating <= 0.0:
        return None
    if rating >= 0.75:  # 4 or 5 stars in Amarok
        return "LIKE"
    if rating <= 0.25:  # 1 star in Amarok
        return "DISLIKE"
    return "INDIFFERENT"  # 2 or 3 stars


def _get_amarok_pid_dbus() -> int | None:
    """Return Amarok's Unix PID from the session D-Bus daemon, or None if not running."""
    try:
        with open_dbus_connection(bus="SESSION") as conn:
            for bus_name in (AMAROK_COLLECTION_BUS, AMAROK_BUS_NAME):
                try:
                    msg = new_method_call(DBUS_ADDR, "GetConnectionUnixProcessID", "s", (bus_name,))
                    reply = conn.send_and_get_reply(msg, timeout=1.5)
                    body = unwrap_msg(reply)
                    if body:
                        pid = int(body[0])
                        if pid > 0:
                            return pid
                except Exception:
                    continue
    except Exception:
        return None
    return None


def _is_flatpak_pid(pid: int | None) -> bool:
    """Check whether a running process is executing inside a Flatpak sandbox."""
    if not pid:
        return False
    try:
        return Path(f"/proc/{pid}/root/.flatpak-info").exists()
    except OSError:
        return False


def _pid_alive(pid: int) -> bool:
    """Return True if a process ID currently exists."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _quit_amarok_dbus() -> bool:
    """Request a graceful Amarok exit over D-Bus."""
    for addr, method in ((AMAROK_MAIN_APP_ADDR, "quit"), (AMAROK_MPRIS_ROOT_ADDR, "Quit")):
        try:
            with open_dbus_connection(bus="SESSION") as conn:
                reply = conn.send_and_get_reply(new_method_call(addr, method), timeout=2.0)
                unwrap_msg(reply)
                return True
        except Exception as exc:
            log.debug("D-Bus %s call on %s did not return cleanly: %s", method, addr.bus_name, exc)
    return False


def _launch_amarok_dbus_or_exec(is_flatpak: bool = False) -> str:
    """Start Amarok via D-Bus activation or direct subprocess fallback."""
    if not is_flatpak:
        try:
            with open_dbus_connection(bus="SESSION") as conn:
                msg = new_method_call(AMAROK_FDO_APP_ADDR, "Activate", "a{sv}", ({},))
                reply = conn.send_and_get_reply(msg, timeout=5.0)
                unwrap_msg(reply)
                return "dbus"
        except Exception as exc:
            log.warning("D-Bus activation for Amarok failed, falling back to binary launch: %s", exc)

    if is_flatpak:
        flatpak_bin = shutil.which("flatpak")
        if flatpak_bin:
            subprocess.Popen(
                [flatpak_bin, "run", "org.kde.amarok"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return "flatpak"

    amarok_bin = shutil.which("amarok")
    if amarok_bin:
        subprocess.Popen(
            [amarok_bin],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return "exec"

    raise RuntimeError("Could not launch Amarok via D-Bus or executable")


@dataclass
class NowPlayingState:
    amarok_running: bool = False
    is_ytmusic: bool = False
    playback_status: str = "Stopped"
    video_id: str = ""
    title: str = ""
    artist: str = ""
    album: str = ""
    year: int = 0
    cover_url: str = ""
    cover_url_full: str = ""
    url: str = ""
    source: str = ""  # "ampache" | "local" | ""
    position_sec: float = 0.0
    duration_sec: float = 0.0
    user_rating: float = 0.0
    amarok_rating: int = 0  # 0..10 Amarok star scale
    like_status: str = ""
    play_count: int = 0
    score: float = 0.0
    score_display: int = 0
    last_played: float = 0.0
    last_played_display: str = "Never"
    lyrics: str = ""
    lyrics_source: str = ""
    has_local_file: bool = False
    scrobbled: bool = False
    last_synced_rating: str = ""
    can_go_next: bool = False
    loop_status: str = "None"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MPRISMonitor:
    """Monitors Amarok via MPRIS2 D-Bus for auto-import, history scrobbling, and two-way rating sync."""

    def __init__(
        self,
        catalog: YTMusicCatalogClient,
        auth_manager: AuthManager,
        metadata_store: MetadataStore | None = None,
        importer: TrackImporter | None = None,
    ) -> None:
        self.catalog = catalog
        self.auth = auth_manager
        self.metadata_store = metadata_store
        self.importer = importer
        self.state = NowPlayingState()
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._lock = asyncio.Lock()
        self._last_refresh_at: float = 0.0
        self._consecutive_dbus_misses: int = 0

        # Track per-play listening duration, score baseline & rating baseline
        self._active_vid: str = ""
        self._play_started_at: float | None = None
        self._accumulated_play_sec: float = 0.0
        self._max_position_sec: float = 0.0
        self._active_duration_sec: float = 0.0
        self._pre_play_score: float = 0.0
        self._last_score_milestone: float = 0.0
        self._scrobbled_current: bool = False
        self._last_scrobbled_vid: str = ""
        self._last_scrobbled_at: float = 0.0
        self._last_seen_rating: float | None = None
        self._last_synced_like: str = ""
        self._local_lookup_ts: dict[str, float] = {}
        self._last_user_pause_at: float = 0.0
        self._poisoned_vids: dict[str, float] = {}
        self._auto_advanced_vid: str = ""
        self._auto_advanced_at: float = 0.0

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="amarok-ytmusic-mpris")
        log.info("MPRIS2 monitor started for %s", AMAROK_BUS_NAME)

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def read_mpris_snapshot_sync(self) -> NowPlayingState:
        """Query Amarok's current MPRIS2 Player properties over the session D-Bus."""
        try:
            with open_dbus_connection(bus="SESSION") as conn:
                reply = conn.send_and_get_reply(Properties(PLAYER_ADDR).get_all(), timeout=1.5)
        except Exception:
            return NowPlayingState(amarok_running=False)

        if not reply or not reply.body or not isinstance(reply.body[0], dict):
            return NowPlayingState(amarok_running=False)

        props = {k: v[1] for k, v in reply.body[0].items() if isinstance(v, tuple) and len(v) == 2}
        raw_meta = props.get("Metadata") or {}
        meta = {k: v[1] for k, v in raw_meta.items() if isinstance(v, tuple) and len(v) == 2}

        url = str(meta.get("xesam:url") or "")
        vid = extract_video_id_from_url(url) or extract_video_id_from_comment(meta.get("xesam:comment"))
        pos_us = int(props.get("Position") or 0)
        len_us = int(meta.get("mpris:length") or 0)
        rating = float(meta.get("xesam:userRating") or 0.0)
        can_go_next = bool(props.get("CanGoNext") or False)
        loop_status = str(props.get("LoopStatus") or "None")

        raw_artists = meta.get("xesam:artist") or []
        artist_str = ", ".join(str(a) for a in raw_artists) if isinstance(raw_artists, (list, tuple)) else str(raw_artists)

        return NowPlayingState(
            amarok_running=True,
            is_ytmusic=bool(vid),
            playback_status=str(props.get("PlaybackStatus") or "Stopped"),
            video_id=vid,
            title=str(meta.get("xesam:title") or ""),
            artist=artist_str,
            album=str(meta.get("xesam:album") or ""),
            url=url,
            position_sec=round(max(0.0, pos_us / 1_000_000.0), 1),
            duration_sec=round(max(0.0, len_us / 1_000_000.0), 1),
            user_rating=round(rating, 2),
            can_go_next=can_go_next,
            loop_status=loop_status,
        )

    def note_manual_control(self, command: str) -> None:
        """Record user-initiated Pause/PlayPause/Stop so auto-unfreeze never overrides an explicit pause."""
        if command in ("Pause", "PlayPause", "Stop"):
            self._last_user_pause_at = time.monotonic()

    def recently_paused_by_control(self, window_sec: float = 10.0) -> bool:
        """Return True if a Pause/PlayPause/Stop command was recently issued via /api/mpris/control."""
        return self._last_user_pause_at > 0.0 and (time.monotonic() - self._last_user_pause_at) <= window_sec

    def _prune_poisoned_vids(self, now_mono: float | None = None) -> None:
        ts = time.monotonic() if now_mono is None else now_mono
        expired = [vid for vid, marked_at in self._poisoned_vids.items() if (ts - marked_at) > POISONED_TRACK_TTL_SECONDS]
        for vid in expired:
            self._poisoned_vids.pop(vid, None)

    def mark_gapless_poisoned(self, video_id: str, reason: str = "") -> None:
        """Flag a track whose pre-fetch hit EOF early so we can advance via MPRIS Next before Amarok stops."""
        if not video_id:
            return
        now_mono = time.monotonic()
        self._prune_poisoned_vids(now_mono)
        self._poisoned_vids[video_id] = now_mono
        log.warning(
            "Marked %s as gapless-poisoned (%s); will auto-advance before EOS if Amarok drops next track",
            video_id,
            reason or "unknown",
        )

    def is_gapless_poisoned(self, video_id: str) -> bool:
        """Return True if video_id is currently flagged as gapless-poisoned."""
        if not video_id:
            return False
        self._prune_poisoned_vids()
        return video_id in self._poisoned_vids

    def control_sync(self, command: str) -> bool:
        """Send an MPRIS2 playback control method call to Amarok."""
        if command not in ALLOWED_CONTROLS:
            raise ValueError(f"Unsupported MPRIS2 command: {command!r}")
        try:
            with open_dbus_connection(bus="SESSION") as conn:
                msg = new_method_call(PLAYER_ADDR, command)
                conn.send_and_get_reply(msg, timeout=1.5)
            return True
        except Exception as exc:
            log.warning("MPRIS2 command %s failed: %s", command, exc)
            return False

    def restart_amarok_sync(
        self, quit_timeout: float = 5.0, start_timeout: float = 8.0
    ) -> dict[str, Any]:
        """Gracefully quit Amarok (with SIGTERM fallback if wedged) and relaunch it cleanly."""
        old_pid = _get_amarok_pid_dbus()
        was_running = old_pid is not None
        is_flatpak = _is_flatpak_pid(old_pid)
        forced_term = False

        if was_running:
            _quit_amarok_dbus()
            quit_deadline = time.monotonic() + max(0.0, quit_timeout)
            exited = False
            while True:
                dbus_pid = _get_amarok_pid_dbus()
                proc_alive = bool(old_pid and _pid_alive(old_pid))
                if dbus_pid is None and not proc_alive:
                    exited = True
                    break
                if time.monotonic() >= quit_deadline:
                    break
                time.sleep(0.2)

            if not exited and old_pid is not None:
                try:
                    os.kill(old_pid, signal.SIGTERM)
                    forced_term = True
                except ProcessLookupError:
                    pass
                term_deadline = time.monotonic() + 3.0
                while time.monotonic() < term_deadline:
                    if _get_amarok_pid_dbus() is None and not _pid_alive(old_pid):
                        break
                    time.sleep(0.2)

            time.sleep(0.3)

        launch_method = _launch_amarok_dbus_or_exec(is_flatpak=is_flatpak)

        new_pid: int | None = None
        start_deadline = time.monotonic() + max(0.0, start_timeout)
        while True:
            candidate = _get_amarok_pid_dbus()
            if candidate is not None and candidate != old_pid:
                new_pid = candidate
                break
            if time.monotonic() >= start_deadline:
                break
            time.sleep(0.25)

        return {
            "ok": True,
            "wasRunning": was_running,
            "oldPid": old_pid,
            "newPid": new_pid,
            "amarokRunning": new_pid is not None,
            "launchMethod": launch_method,
            "forcedTerm": forced_term,
        }

    async def refresh_once(self, force: bool = False) -> NowPlayingState:
        async with self._lock:
            now_mono = time.monotonic()
            if not force and self.state.amarok_running and (now_mono - self._last_refresh_at) < 0.4:
                return self.state
            snap = await asyncio.to_thread(self.read_mpris_snapshot_sync)
            await self._process_snapshot(snap)
            self._last_refresh_at = time.monotonic()
            return self.state

    def query_local_collection_stats_sync(
        self,
        video_id: str,
        title: str = "",
        artist: str = "",
    ) -> dict[str, Any] | None:
        """Query Amarok's Local Collection via D-Bus for local playcount, score, rating, and lastUsed."""
        queries: list[str] = []
        if video_id:
            queries.append(
                f'<query version="1.0"><filters>'
                f'<include field="comment" value={quoteattr(f"ytmusic:{video_id}")}/>'
                f'</filters><limit value="1"/></query>'
            )
        if title:
            artist_filter = (
                f'<include field="artist" value={quoteattr(artist)}/>'
                if artist and not artist.startswith(("★", "♫", "◎"))
                else ""
            )
            queries.append(
                f'<query version="1.0"><filters><and>'
                f'<include field="title" value={quoteattr(title)}/>'
                f"{artist_filter}"
                f'</and></filters><limit value="1"/></query>'
            )
        if not queries:
            return None

        try:
            with open_dbus_connection(bus="SESSION") as conn:
                for qxml in queries:
                    msg = new_method_call(COLLECTION_ADDR, "Query", "s", (qxml,))
                    reply = conn.send_and_get_reply(msg, timeout=1.0)
                    if not reply or not reply.body:
                        continue
                    rows = reply.body[0]
                    if not isinstance(rows, (list, tuple)) or not rows:
                        continue
                    raw = rows[0]
                    if not isinstance(raw, dict):
                        continue
                    item = {
                        k: (v[1] if isinstance(v, tuple) and len(v) == 2 else v)
                        for k, v in raw.items()
                    }
                    return {
                        "play_count": int(item.get("xesam:useCount") or 0),
                        "score": float(item.get("xesam:autoRating") or 0.0),
                        "user_rating": int(item.get("xesam:userRating") or 0),
                        "first_played": parse_amarok_dbus_datetime(item.get("xesam:firstUsed")),
                        "last_played": parse_amarok_dbus_datetime(item.get("xesam:lastUsed")),
                        "local_url": str(item.get("xesam:url") or ""),
                    }
        except Exception as exc:
            log.debug("Amarok Collection D-Bus query failed for %s: %s", video_id, exc)
        return None

    async def _sync_local_collection_stats(self, video_id: str, title: str = "", artist: str = "") -> None:
        """Pull local Amarok SqlCollection stats into our SQLite cache (throttled per video_id)."""
        if not video_id or not self.metadata_store:
            return
        now = time.time()
        last_check = self._local_lookup_ts.get(video_id, 0.0)
        if (now - last_check) < LOCAL_COLLECTION_TTL_SECONDS:
            return
        self._local_lookup_ts[video_id] = now

        cached = self.metadata_store.get_track(video_id)
        q_title = (cached.title if cached and cached.title else title) or ""
        q_artist = (cached.artist if cached and cached.artist else artist) or ""
        local = await asyncio.to_thread(self.query_local_collection_stats_sync, video_id, q_title, q_artist)
        if not local:
            return
        await asyncio.to_thread(
            self.metadata_store.merge_local_amarok_stats,
            video_id,
            play_count=local["play_count"],
            score=local["score"],
            user_rating=local["user_rating"] if local["user_rating"] > 0 else -1,
            first_played=local["first_played"],
            last_played=local["last_played"],
        )

    def _enrich_snapshot_from_cache(self, snap: NowPlayingState) -> None:
        if not snap.is_ytmusic:
            snap.amarok_rating = max(0, min(10, int(round(snap.user_rating * 10))))
            snap.score_display = int(round(snap.score))
            snap.last_played_display = format_last_played(snap.last_played)
            return

        snap.source = "ampache" if "/stream/" in snap.url else "local"
        settings = self.auth.get_settings()

        if not self.metadata_store:
            snap.amarok_rating = max(0, min(10, int(round(snap.user_rating * 10))))
            snap.score_display = int(round(snap.score))
            snap.last_played_display = format_last_played(snap.last_played)
            return

        cached = self.metadata_store.get_track(snap.video_id)
        if not cached:
            snap.amarok_rating = max(0, min(10, int(round(snap.user_rating * 10))))
            snap.score_display = int(round(snap.score))
            snap.last_played_display = format_last_played(snap.last_played)
            return

        if cached.title:
            snap.title = cached.title
        if cached.artist:
            snap.artist = cached.artist
        if cached.album:
            snap.album = cached.album
        snap.year = cached.year
        if cached.cover_local_path:
            snap.cover_url = f"/cover/{snap.video_id}"
            snap.cover_url_full = f"{settings.base_url}/cover/{snap.video_id}"
        else:
            snap.cover_url = cached.cover_url
            snap.cover_url_full = cached.cover_url
        snap.like_status = cached.like_status
        snap.amarok_rating = cached.effective_amarok_rating()
        snap.user_rating = cached.amarok_rating_float()
        snap.play_count = cached.play_count
        snap.score = cached.score
        snap.score_display = int(round(cached.score))
        snap.last_played = cached.last_played
        snap.last_played_display = format_last_played(cached.last_played)
        snap.lyrics = cached.lyrics
        snap.lyrics_source = cached.lyrics_source
        snap.has_local_file = bool(cached.local_file_path)

    async def _process_snapshot(self, snap: NowPlayingState) -> None:
        now = time.time()

        # Ignore a single transient D-Bus timeout while Amarok is busy so we don't wipe active scrobble state
        if not snap.amarok_running and self._active_vid:
            self._consecutive_dbus_misses += 1
            if self._consecutive_dbus_misses < 2:
                return
        else:
            self._consecutive_dbus_misses = 0

        # Reset per-track tracking when video_id changes
        if snap.video_id != self._active_vid:
            # Finalize previous track's Amarok score using actual fraction listened
            if self._active_vid and self._scrobbled_current and self.metadata_store:
                prev_frac = (
                    self._max_position_sec / self._active_duration_sec
                    if self._active_duration_sec > 0
                    else 1.0
                )
                prev_frac = max(0.25, min(1.0, prev_frac))
                await asyncio.to_thread(
                    self.metadata_store.update_last_play_score,
                    self._active_vid,
                    prev_frac,
                    self._pre_play_score,
                )
                if self.importer:
                    asyncio.create_task(
                        asyncio.to_thread(self.importer.sync_tags_for_track_sync, self._active_vid)
                    )

            if self._active_vid:
                self._poisoned_vids.pop(self._active_vid, None)

            self._active_vid = snap.video_id
            self._play_started_at = now if (snap.is_ytmusic and snap.playback_status == "Playing") else None
            self._accumulated_play_sec = 0.0
            self._max_position_sec = snap.position_sec if snap.is_ytmusic else 0.0
            self._active_duration_sec = snap.duration_sec if snap.is_ytmusic else 0.0
            self._last_score_milestone = 0.0
            self._scrobbled_current = False
            self._last_seen_rating = snap.user_rating if snap.is_ytmusic else None
            self._last_synced_like = ""

            if snap.is_ytmusic:
                # Pull any local Amarok SqlCollection history/score/rating before recording this play
                self._local_lookup_ts.pop(snap.video_id, None)
                await self._sync_local_collection_stats(snap.video_id, snap.title, snap.artist)
                cached = self.metadata_store.get_track(snap.video_id) if self.metadata_store else None
                self._pre_play_score = cached.score if cached else 0.0

                # Automatically import metadata (+ optional tagged M4A to Amarok Local Collection) on track start
                if self.importer:
                    asyncio.create_task(self.importer.on_track_played(snap.video_id, record_play=False))

        elif snap.is_ytmusic:
            # Periodically merge any Local Collection updates (e.g., if user rated/played in Local Collection)
            await self._sync_local_collection_stats(snap.video_id, snap.title, snap.artist)

            # Update accumulated play time & max observed playback position
            if snap.duration_sec > 0:
                self._active_duration_sec = snap.duration_sec
            if snap.playback_status == "Playing":
                if self._play_started_at is not None:
                    self._accumulated_play_sec += max(0.0, now - self._play_started_at)
                self._play_started_at = now
                self._max_position_sec = max(self._max_position_sec, snap.position_sec, self._accumulated_play_sec)
            else:
                self._play_started_at = None

            # 1. Check if user changed the star rating inside Amarok (e.g. on a Local Collection track)
            if (
                self._last_seen_rating is not None
                and abs(snap.user_rating - self._last_seen_rating) >= 0.05
                and snap.user_rating > 0.0
                and self.auth.is_authenticated()
            ):
                self._last_seen_rating = snap.user_rating
                amarok_int = max(0, min(10, int(round(snap.user_rating * 10))))
                target_like = rating_float_to_like_status(snap.user_rating)
                if target_like and target_like != self._last_synced_like:
                    try:
                        await asyncio.to_thread(self.catalog.rate_track, snap.video_id, target_like)
                        self._last_synced_like = target_like
                        if self.metadata_store:
                            await asyncio.to_thread(
                                self.metadata_store.set_user_rating, snap.video_id, amarok_int, target_like
                            )
                        if self.importer:
                            await asyncio.to_thread(self.importer.sync_tags_for_track_sync, snap.video_id)
                    except Exception as exc:
                        log.warning("Auto-rating sync failed for %s: %s", snap.video_id, exc)
            else:
                self._last_seen_rating = snap.user_rating

            # 2. Check if track qualifies for playback history scrobbling & play-count recording
            settings = self.auth.get_settings()
            effective_listened = max(
                self._accumulated_play_sec,
                snap.position_sec if snap.playback_status == "Playing" else 0.0,
            )
            recently_scrobbled_same_pos = (
                snap.video_id == self._last_scrobbled_vid
                and (now - self._last_scrobbled_at) < 120.0
                and snap.position_sec > 20.0
            )
            if (
                not self._scrobbled_current
                and not recently_scrobbled_same_pos
                and snap.playback_status == "Playing"
                and effective_listened >= SCROBBLE_THRESHOLD_SECONDS
            ):
                self._scrobbled_current = True
                self._last_scrobbled_vid = snap.video_id
                self._last_scrobbled_at = now
                if self.metadata_store:
                    frac = (self._max_position_sec / self._active_duration_sec) if self._active_duration_sec > 0 else 1.0
                    self._last_score_milestone = max(0.5, min(1.0, frac))
                    await asyncio.to_thread(
                        self.metadata_store.record_play, snap.video_id, self._last_score_milestone
                    )
                    if self.importer:
                        asyncio.create_task(asyncio.to_thread(self.importer.sync_tags_for_track_sync, snap.video_id))
                if settings.scrobble_history and self.auth.is_authenticated():
                    asyncio.create_task(asyncio.to_thread(self.catalog.report_playback_history, snap.video_id))
            elif (
                self._scrobbled_current
                and snap.playback_status == "Playing"
                and self.metadata_store
                and self._active_duration_sec > 0
            ):
                # Progressively update Amarok score as playback crosses 65% and 90%
                cur_frac = min(1.0, self._max_position_sec / self._active_duration_sec)
                if cur_frac >= self._last_score_milestone + 0.15 or (cur_frac >= 0.90 and self._last_score_milestone < 0.90):
                    self._last_score_milestone = cur_frac
                    await asyncio.to_thread(
                        self.metadata_store.update_last_play_score,
                        snap.video_id,
                        cur_frac,
                        self._pre_play_score,
                    )

        if snap.is_ytmusic and snap.video_id in self._poisoned_vids:
            now_mono = time.monotonic()
            self._prune_poisoned_vids(now_mono)
            if snap.video_id in self._poisoned_vids:
                dur = snap.duration_sec or self._active_duration_sec
                recently_advanced = (
                    snap.video_id == self._auto_advanced_vid
                    and (now_mono - self._auto_advanced_at) < 30.0
                )
                if (
                    snap.playback_status == "Playing"
                    and snap.can_go_next
                    and snap.loop_status != "Track"
                    and dur >= 5.0
                    and snap.position_sec >= 2.0
                    and (dur - snap.position_sec) <= POISONED_ADVANCE_MARGIN_SECONDS
                    and not recently_advanced
                ):
                    self._poisoned_vids.pop(snap.video_id, None)
                    self._auto_advanced_vid = snap.video_id
                    self._auto_advanced_at = now_mono
                    log.info(
                        "Auto-advancing gapless-poisoned track %s via MPRIS Next at %.1fs/%.1fs to prevent EngineController.cpp:889 stop",
                        snap.video_id,
                        snap.position_sec,
                        dur,
                    )
                    asyncio.create_task(asyncio.to_thread(self.control_sync, "Next"))

        self._enrich_snapshot_from_cache(snap)
        snap.scrobbled = self._scrobbled_current
        snap.last_synced_rating = self._last_synced_like
        self.state = snap

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.refresh_once()
            except Exception as exc:
                log.debug("MPRIS poll error: %s", exc)
            sleep_sec = POLL_INTERVAL_SECONDS
            if (
                self.state.amarok_running
                and self.state.playback_status == "Playing"
                and self.state.video_id in self._poisoned_vids
            ):
                dur = self.state.duration_sec or self._active_duration_sec
                if dur > 0 and (dur - self.state.position_sec) <= POISONED_FAST_POLL_WINDOW_SECONDS:
                    sleep_sec = POISONED_FAST_POLL_INTERVAL_SECONDS
            await asyncio.sleep(sleep_sec)
