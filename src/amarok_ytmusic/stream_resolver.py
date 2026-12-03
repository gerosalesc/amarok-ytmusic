"""Audio stream URL resolver backed by yt-dlp with TTL caching and cookie auth."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .auth import AuthManager

log = logging.getLogger("amarok_ytmusic.stream")

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
DEFAULT_STREAM_TTL = 2.5 * 3600  # YouTube signed URLs typically live ~6h; refresh after 2.5h
MAX_STREAM_CACHE_ENTRIES = 500
RESOLVE_TIMEOUT_SECONDS = 10.0  # Stay safely below GStreamer souphttpsrc's 15s default timeout
COOKIE_BOT_COOLDOWN_SECONDS = 300.0  # Pause failed cookie attempts for 5 minutes unless cookies change
NETWORK_OFFLINE_COOLDOWN_SECONDS = 25.0  # Fast-skip uncached tracks while YouTube/DNS is unreachable
UNPLAYABLE_CACHE_TTL_SECONDS = 60.0  # Fast-skip recently failed/unavailable uncached tracks

_COOKIE_BOT_ERROR_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "login required",
    "cookies",
)

_NETWORK_OFFLINE_MARKERS = (
    "getaddrinfo failed",
    "temporary failure in name resolution",
    "name or service not known",
    "network is unreachable",
    "failed to resolve",
    "no route to host",
    "connection refused",
    "failed to establish a new connection",
    "unable to download webpage",
    "urlopen error",
)

_VIDEO_UNAVAILABLE_MARKERS = (
    "this video is unavailable",
    "video unavailable",
    "private video",
    "members-only",
    "join this channel",
    "video has been removed",
    "account associated with this video has been terminated",
    "not available in your country",
)


def load_cookiefile_for_ytdlp(cookies_path: Path) -> io.StringIO | None:
    """Read cookies.txt into an in-memory StringIO so yt-dlp.close() never overwrites the disk file."""
    if not cookies_path.exists():
        return None
    try:
        text = cookies_path.read_text(encoding="utf-8")
    except OSError:
        return None
    if not text.strip():
        return None
    return io.StringIO(text)


def is_cookie_auth_bot_error(exc: Exception) -> bool:
    """Return True when yt-dlp fails due to rejected/bot-flagged or expired cookies."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _COOKIE_BOT_ERROR_MARKERS)


def is_network_offline_error(exc: Exception) -> bool:
    """Return True when an exception indicates DNS failure or unreachable YouTube network."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _NETWORK_OFFLINE_MARKERS)


def is_video_unavailable_error(exc: Exception) -> bool:
    """Return True when yt-dlp reports the video itself is unavailable/private/removed/geo-blocked."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _VIDEO_UNAVAILABLE_MARKERS)


@dataclass
class ResolvedStream:
    video_id: str
    url: str
    content_type: str
    content_length: int | None = None
    http_headers: dict[str, str] = field(default_factory=dict)
    title: str = ""
    ext: str = ""
    abr: float | None = None
    expires_at: float = 0.0
    resolved_at: float = 0.0


class StreamResolutionError(RuntimeError):
    """Raised when a YouTube Music video_id cannot be resolved to an audio stream."""


def _guess_mime(ext: str, acodec: str) -> str:
    ext = (ext or "").lower()
    acodec = (acodec or "").lower()
    if ext == "webm" or "opus" in acodec:
        return "audio/webm"
    if ext in ("m4a", "mp4") or "mp4a" in acodec:
        return "audio/mp4"
    if ext == "ogg":
        return "audio/ogg"
    if ext == "mp3":
        return "audio/mpeg"
    return "application/octet-stream"


class StreamResolver:
    """Resolves YouTube Music video IDs to fresh upstream audio URLs via yt-dlp."""

    def __init__(
        self,
        auth_manager: AuthManager,
        on_session_issue: Callable[[str], None] | None = None,
    ) -> None:
        self.auth = auth_manager
        self._on_session_issue = on_session_issue
        self._cache: dict[str, ResolvedStream] = {}
        self._inflight: dict[str, asyncio.Task[ResolvedStream]] = {}
        self._cookies_cooldown_until: float = 0.0
        self._cookies_cooldown_mtime: float = 0.0
        self._offline_cooldown_until: float = 0.0
        self._unplayable: dict[str, tuple[float, str]] = {}

    def invalidate(self, video_id: str) -> None:
        self._cache.pop(video_id, None)
        self._unplayable.pop(video_id, None)

    def clear_cache(self) -> None:
        self._cache.clear()
        self._unplayable.clear()
        self._cookies_cooldown_until = 0.0
        self._cookies_cooldown_mtime = 0.0
        self._offline_cooldown_until = 0.0

    def mark_unplayable(
        self,
        video_id: str,
        reason: str,
        ttl: float = UNPLAYABLE_CACHE_TTL_SECONDS,
    ) -> None:
        """Cache a recently unplayable video_id briefly so subsequent probes/skips complete in <1ms."""
        now_mono = time.monotonic()
        if len(self._unplayable) >= MAX_STREAM_CACHE_ENTRIES:
            expired = [k for k, (exp, _) in self._unplayable.items() if now_mono >= exp]
            for k in expired:
                self._unplayable.pop(k, None)
            if len(self._unplayable) >= MAX_STREAM_CACHE_ENTRIES:
                oldest = min(self._unplayable, key=lambda k: self._unplayable[k][0])
                self._unplayable.pop(oldest, None)
        self._unplayable[video_id] = (now_mono + ttl, reason)

    def mark_offline(self, ttl: float = NETWORK_OFFLINE_COOLDOWN_SECONDS) -> None:
        """Activate a short offline fast-skip cooldown so uncached tracks yield immediately."""
        self._offline_cooldown_until = max(self._offline_cooldown_until, time.monotonic() + ttl)

    def _cookies_allowed(self, cookies_path: Path) -> bool:
        if not cookies_path.exists():
            return False
        if time.monotonic() < self._cookies_cooldown_until:
            try:
                mtime = cookies_path.stat().st_mtime
            except OSError:
                return False
            if mtime != self._cookies_cooldown_mtime:
                self._cookies_cooldown_until = 0.0
                self._cookies_cooldown_mtime = 0.0
                return True
            return False
        return True

    async def resolve(self, video_id: str, force_refresh: bool = False) -> ResolvedStream:
        if not VIDEO_ID_RE.match(video_id):
            raise StreamResolutionError(f"Invalid YouTube video ID: {video_id!r}")

        if not force_refresh:
            cached = self._cache.get(video_id)
            if cached and time.time() < cached.expires_at:
                return cached
            now_mono = time.monotonic()
            unplayable_entry = self._unplayable.get(video_id)
            if unplayable_entry is not None:
                exp, reason = unplayable_entry
                if now_mono < exp:
                    raise StreamResolutionError(
                        f"Track {video_id} recently unavailable ({reason}); fast-skipping"
                    )
                self._unplayable.pop(video_id, None)
            if now_mono < self._offline_cooldown_until:
                raise StreamResolutionError(
                    f"YouTube Music unreachable (offline fast-skip active) for {video_id}"
                )

        # Deduplicate concurrent HEAD + GET requests from GStreamer for the same track
        existing = self._inflight.get(video_id)
        if existing and not existing.done() and not force_refresh:
            try:
                return await asyncio.wait_for(asyncio.shield(existing), timeout=RESOLVE_TIMEOUT_SECONDS)
            except asyncio.TimeoutError as exc:
                raise StreamResolutionError(
                    f"Timed out resolving YouTube Music stream for {video_id} after {RESOLVE_TIMEOUT_SECONDS:.0f}s"
                ) from exc

        task = asyncio.create_task(asyncio.to_thread(self._resolve_sync, video_id))
        # Consume late exceptions if wait_for(shield(task)) times out before the worker thread finishes
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        self._inflight[video_id] = task
        try:
            resolved = await asyncio.wait_for(asyncio.shield(task), timeout=RESOLVE_TIMEOUT_SECONDS)
            self._unplayable.pop(video_id, None)
            self._offline_cooldown_until = 0.0
            if len(self._cache) >= MAX_STREAM_CACHE_ENTRIES:
                now = time.time()
                expired = [k for k, v in self._cache.items() if now >= v.expires_at]
                for k in expired:
                    self._cache.pop(k, None)
                if len(self._cache) >= MAX_STREAM_CACHE_ENTRIES:
                    oldest = min(self._cache, key=lambda k: self._cache[k].expires_at)
                    self._cache.pop(oldest, None)
            self._cache[video_id] = resolved
            return resolved
        except asyncio.TimeoutError as exc:
            raise StreamResolutionError(
                f"Timed out resolving YouTube Music stream for {video_id} after {RESOLVE_TIMEOUT_SECONDS:.0f}s"
            ) from exc
        finally:
            if self._inflight.get(video_id) is task:
                self._inflight.pop(video_id, None)

    @staticmethod
    def _ensure_js_runtime_on_path() -> str | None:
        """Ensure user-local JS runtimes (~/.deno/bin, ~/.bun/bin) are on PATH and return runtime path if found."""
        extra_dirs = [
            Path.home() / ".deno" / "bin",
            Path.home() / ".bun" / "bin",
            Path.home() / ".local" / "bin",
        ]
        current_path = os.environ.get("PATH", "")
        parts = current_path.split(os.pathsep) if current_path else []
        for d in extra_dirs:
            ds = str(d)
            if d.is_dir() and ds not in parts:
                parts.insert(0, ds)
        os.environ["PATH"] = os.pathsep.join(parts)

        for rt in ("deno", "node", "bun", "qjs"):
            found = shutil.which(rt)
            if found:
                return found
        return None

    @classmethod
    def _has_js_runtime(cls) -> bool:
        return cls._ensure_js_runtime_on_path() is not None

    def _extract_with_opts(
        self,
        watch_url: str,
        base_opts: dict[str, Any],
        use_cookies: bool,
        fast_tv: bool = False,
    ) -> ResolvedStream:
        import yt_dlp

        opts = dict(base_opts)
        cookies_path = self.auth.store.cookies_txt_path
        if use_cookies:
            cookie_buf = load_cookiefile_for_ytdlp(cookies_path)
            if cookie_buf is not None:
                opts["cookiefile"] = cookie_buf
        if fast_tv:
            # Skip webpage + initial_data + multi-client config downloads (web_creator/web_music) that take 6-12s;
            # tv_samsung against www.youtube.com with cookies + deno resolves Music Premium 256+ kbps audio in ~1.8-2.5s.
            opts["extractor_args"] = {
                "youtube": {
                    "player_client": ["tv_samsung"],
                    "player_skip": ["webpage", "configs", "initial_data"],
                }
            }
            watch_url = watch_url.replace("https://music.youtube.com/", "https://www.youtube.com/", 1)

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(watch_url, download=False)

        if not isinstance(info, dict):
            raise StreamResolutionError("Empty metadata returned")

        stream_url = info.get("url")
        chosen = info
        if not stream_url and info.get("requested_formats"):
            audio_fmt = next(
                (f for f in info["requested_formats"] if f.get("acodec") not in (None, "none")),
                info["requested_formats"][0],
            )
            chosen = audio_fmt
            stream_url = audio_fmt.get("url")

        ext = str(chosen.get("ext") or "")
        acodec = str(chosen.get("acodec") or "")
        if not stream_url or ext.lower() == "mhtml" or acodec.lower() == "none":
            raise StreamResolutionError("No playable audio format found")

        headers = dict(chosen.get("http_headers") or info.get("http_headers") or {})
        filesize = chosen.get("filesize") or chosen.get("filesize_approx")
        now = time.time()

        return ResolvedStream(
            video_id=str(info.get("id") or ""),
            url=str(stream_url),
            content_type=_guess_mime(ext, acodec),
            content_length=int(filesize) if filesize else None,
            http_headers=headers,
            title=str(info.get("title") or ""),
            ext=ext,
            abr=float(chosen["abr"]) if chosen.get("abr") is not None else None,
            expires_at=now + DEFAULT_STREAM_TTL,
            resolved_at=now,
        )

    def _resolve_sync(self, video_id: str) -> ResolvedStream:
        settings = self.auth.get_settings()
        cookies_path = self.auth.store.cookies_txt_path

        base_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "format": settings.ytdlp_format_selector(),
            "extract_flat": False,
            "socket_timeout": 5,
            "retries": 1,
        }
        if settings.use_ipv4_only():
            base_opts["source_address"] = "0.0.0.0"

        watch_url = f"https://music.youtube.com/watch?v={video_id}"
        use_cookies_now = self._cookies_allowed(cookies_path)
        has_js = self._has_js_runtime()

        # yt-dlp's authenticated web clients require a JS runtime (deno/node/bun) to solve YouTube's
        # signature/n challenges; without one, cookie-less extraction (android_vr etc.) resolves audio cleanly.
        # When both cookies and a JS runtime are present, try fast tv_samsung first (~3s, supports Music Premium
        # 256+ kbps audio) before falling back to cookie-less and full default cookie extraction.
        if use_cookies_now and has_js:
            attempts: list[tuple[bool, bool]] = [(True, True), (False, False), (True, False)]
        elif use_cookies_now:
            attempts = [(False, False), (True, False)]
        else:
            attempts = [(False, False)]

        log.info(
            "Resolving YouTube Music audio stream for %s (quality=%s, js_runtime=%s, cookies=%s)",
            video_id,
            settings.audio_quality,
            has_js,
            use_cookies_now,
        )

        deadline = time.monotonic() + RESOLVE_TIMEOUT_SECONDS
        skip_cookies_remaining = False
        saw_unavailable_with_cookies = False
        last_err: Exception | None = None
        for idx, (use_cookies, fast_tv) in enumerate(attempts):
            if idx > 0 and time.monotonic() >= deadline:
                log.warning(
                    "Stopping remaining yt-dlp fallback attempts for %s after %.1fs budget",
                    video_id,
                    RESOLVE_TIMEOUT_SECONDS,
                )
                break
            if use_cookies and skip_cookies_remaining:
                continue
            try:
                resolved = self._extract_with_opts(
                    watch_url, base_opts, use_cookies=use_cookies, fast_tv=fast_tv
                )
                resolved.video_id = video_id
                return resolved
            except Exception as exc:
                last_err = exc
                if is_network_offline_error(exc):
                    self.mark_offline()
                    log.warning(
                        "YouTube unreachable resolving %s (activating %.0fs offline fast-skip): %s",
                        video_id,
                        NETWORK_OFFLINE_COOLDOWN_SECONDS,
                        exc,
                    )
                    break
                if use_cookies and is_cookie_auth_bot_error(exc):
                    skip_cookies_remaining = True
                    self._cookies_cooldown_until = time.monotonic() + COOKIE_BOT_COOLDOWN_SECONDS
                    try:
                        self._cookies_cooldown_mtime = cookies_path.stat().st_mtime
                    except OSError:
                        self._cookies_cooldown_mtime = 0.0
                    log.warning(
                        "YouTube rejected saved cookies for %s (pausing cookie auth for %.0fs; "
                        "re-sync browser cookies in Web UI if needed): %s",
                        video_id,
                        COOKIE_BOT_COOLDOWN_SECONDS,
                        exc,
                    )
                    if self._on_session_issue and self.auth.is_authenticated():
                        self._on_session_issue(str(exc))
                elif is_video_unavailable_error(exc):
                    log.warning(
                        "yt-dlp resolution failed for %s (cookies=%s, fast_tv=%s): %s",
                        video_id,
                        use_cookies,
                        fast_tv,
                        exc,
                    )
                    if use_cookies:
                        saw_unavailable_with_cookies = True
                    elif (not use_cookies_now) or saw_unavailable_with_cookies:
                        break
                else:
                    log.warning(
                        "yt-dlp resolution failed for %s (cookies=%s, fast_tv=%s): %s",
                        video_id,
                        use_cookies,
                        fast_tv,
                        exc,
                    )

        if last_err is not None and is_video_unavailable_error(last_err):
            self.mark_unplayable(video_id, str(last_err))

        raise StreamResolutionError(f"yt-dlp failed for {video_id}: {last_err}") from last_err
