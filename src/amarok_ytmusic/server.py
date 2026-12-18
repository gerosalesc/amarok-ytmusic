"""FastAPI server providing Web Auth UI, catalog API, IPC watcher lifecycle, and audio stream proxy."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import struct
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

from .ampache_bridge import AmpacheBridge, parse_search_query
from .auth import AuthError, AuthManager, detect_browser_from_user_agent, detect_browsers, is_session_issue_error
from .config import (
    SEARCH_GROUP_LEVEL1_OPTIONS,
    SEARCH_GROUP_LEVEL2_OPTIONS,
    SEARCH_SCOPE_OPTIONS,
    SEARCH_SORT_OPTIONS,
    SettingsStore,
    configure_ipv4_preference,
    get_ipc_dir,
    validate_cache_dir,
)
from .ipc_watcher import IPCWatcher
from .metadata_store import (
    CachedUserProfile,
    MetadataStore,
    amarok_rating_to_like_status,
    format_last_played,
)
from .mpris_monitor import ALLOWED_CONTROLS, MPRISMonitor
from .notifier import SessionAlertManager
from .stream_resolver import StreamResolutionError, StreamResolver, is_network_offline_error
from .track_importer import TrackImporter
from .ytmusic_client import YTMusicCatalogClient

log = logging.getLogger("amarok_ytmusic.server")

WEB_DIR = Path(__file__).parent / "web"
CHUNK_SIZE = 65536
UPSTREAM_RANGE_CHUNK = 512 * 1024  # 512 KiB chunks bypass YouTube single-stream CDN throttling
STREAM_START_DEADLINE_SECONDS = 11.5  # Strictly below GStreamer souphttpsrc's 15s default timeout
SAME_URL_403_RETRY_DELAYS = (0.35, 0.55)  # Fast same-URL retries for cold-edge CDN 403s
FRESH_URL_MAX_AGE_SECONDS = 60.0  # Only retry same URL on 403 when freshly resolved in-process

# Amarok 3.3.3 GStreamer playbin3 gapless-transition race & cb_buffering freeze workarounds:
# 1) If playbin3 reaches HTTP EOF on a pre-fetched next track *before* STREAM_START fires for it,
#    playbin3 emits about-to-finish while Playlist::Actions::m_nextTrackCandidate is still non-zero,
#    causing Amarok to drop the subsequent track and stop playback at track end (EngineController.cpp:889).
# 2) On fast localhost buffering (1%->100%), Amarok's EngineGstPipeline::cb_buffering() queues
#    setState(PAUSED) then setState(PLAYING) before m_currentState leaves PLAYING, dropping PLAYING
#    and freezing Amarok in Paused on the previous track.
GAPLESS_TAIL_HOLD_BYTES = 16 * 1024  # Withhold final <=16 KiB until Amarok enters the track
GAPLESS_MIN_HOLD_FILE_BYTES = 64 * 1024  # Never hold tiny clips (<64 KiB; skip WAV uses its own hold)
GAPLESS_TAIL_DRIP_INTERVAL_SECONDS = 0.5  # MPRIS poll interval during tail hold
GAPLESS_TAIL_KEEPALIVE_INTERVAL_SECONDS = 4.0  # Keepalive drip interval (< souphttpsrc 15s timeout)
GAPLESS_TAIL_KEEPALIVE_BYTES = 16  # 16 B every 4s stretches 16 KiB to >68 minutes
GAPLESS_TAIL_SETTLE_SECONDS = 0.35  # Brief grace after MPRIS sees the new track so Qt slots settle
GAPLESS_TAIL_MAX_HOLD_SECONDS = 60.0  # Upper bound on tail hold so a stream never hangs indefinitely
GAPLESS_PAUSED_MAX_HOLD_SECONDS = 90.0  # Slightly wider ceiling if user pauses after a freeze nudge
GAPLESS_FALLBACK_HOLD_SECONDS = 14.0  # Fallback hold window when MPRIS is temporarily unavailable
GAPLESS_FREEZE_NUDGE_DELAY_SECONDS = 9.0  # Above Amarok's ~2s normal aboutToFinish buffering pause
GAPLESS_FREEZE_END_WINDOW_SECONDS = 10.0  # Real cb_buffering freezes occur within final ~10s of track
GAPLESS_FREEZE_POLL_INTERVAL_SECONDS = 0.5  # Poll interval while pre-fetch body is still streaming
SILENT_SKIP_DURATION_MS = 700  # Long enough that STREAM_START clears m_nextTrackCandidate before EOF
SILENT_SKIP_HOLD_BYTES = 512  # Hold final 512 B (~32ms) of skip WAV until STREAM_START settles
SILENT_SKIP_DIRECT_HOLD_SECONDS = 0.55  # Hold window for non-prefetched unavailable tracks
UPSTREAM_INITIAL_BURST_BYTES = 2 * 1024 * 1024  # Full-speed initial 2 MiB for instant 100% buffering
UPSTREAM_PACED_BYTES_PER_SEC = 192 * 1024  # Default ~1.5 Mbps (~5x 256kbps) gentle post-burst pacing
UPSTREAM_PACED_MIN_BYTES_PER_SEC = 96 * 1024
UPSTREAM_PACED_MAX_BYTES_PER_SEC = 384 * 1024


def _is_amarok_client(request: Request) -> bool:
    ua = (request.headers.get("user-agent") or "").lower()
    return any(token in ua for token in ("amarok", "gstreamer", "souphttpsrc"))


def _build_silent_wav(
    duration_ms: int = SILENT_SKIP_DURATION_MS, sample_rate: int = 8000
) -> bytes:
    """Build a valid PCM WAV of silence so Amarok hits clean EOS instead of wedging GStreamer on 404."""
    num_samples = int(sample_rate * duration_ms / 1000)
    data_size = num_samples * 2  # 16-bit mono
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        1,  # mono
        sample_rate,
        sample_rate * 2,
        2,
        16,
        b"data",
        data_size,
    )
    return header + (b"\x00" * data_size)


SILENT_SKIP_WAV = _build_silent_wav()


class BrowserExtractRequest(BaseModel):
    browser: str
    profile: str | None = None
    keyring: str | None = None
    authuser: str = "0"


class HeadersAuthRequest(BaseModel):
    raw_headers: str


class OAuthStartRequest(BaseModel):
    client_id: str
    client_secret: str


class SettingsUpdateRequest(BaseModel):
    audio_quality: str | None = None
    scrobble_history: bool | None = None
    auto_import_metadata: bool | None = None
    auto_import_collection: bool | None = None
    collection_dir: str | None = None
    max_collection_cache_mb: int | None = None
    migrate_collection: bool = False
    search_group_level1: str | None = None
    search_group_level2: str | None = None
    search_sort: str | None = None
    search_scope: str | None = None


class RateTrackRequest(BaseModel):
    rating: str | None = None  # "LIKE" | "DISLIKE" | "INDIFFERENT"
    amarok_rating: int | None = None  # 0..10 Amarok star scale (10 = 5 stars)


class MPRISControlRequest(BaseModel):
    command: str


_EXT_MIME_MAP = {
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".webm": "audio/webm",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
}


def _media_type_for_path(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    if ext in _EXT_MIME_MAP:
        return _EXT_MIME_MAP[ext]
    return mimetypes.guess_type(str(file_path))[0] or "audio/mp4"


def _walk_mp4_boxes(fh: Any, start: int, end: int) -> list[tuple[int, int, int, bytes]]:
    """Parse ISO/IEC 14496-12 MP4 box headers within [start, end) -> (offset, header_size, size, box_type)."""
    boxes: list[tuple[int, int, int, bytes]] = []
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) < 8:
            break
        size, btype = struct.unpack(">I4s", hdr)
        header_size = 8
        if size == 1:
            ext = fh.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            header_size = 16
        elif size == 0:
            size = end - pos
        if size < header_size or pos + size > end:
            break
        boxes.append((pos, header_size, size, btype))
        pos += size
    return boxes


def _find_mp4_tag_box_type_offsets_fh(fh: Any, file_size: int) -> list[int]:
    """Locate 4-byte box-type offsets of MP4 udta/meta tag atoms for on-the-fly 'free' masking.

    Replacing 'udta'/'meta' with 'free' in the HTTP response stream preserves exact byte length and
    stco/co64 offsets while preventing Amarok's GStreamer MetaStream::Track from seeing embedded
    metadata tags and resetting HTTP stream duration to 0:00. The file on disk is never modified.
    """
    if file_size < 16:
        return []
    top_boxes = _walk_mp4_boxes(fh, 0, file_size)
    if not any(btype in (b"ftyp", b"moov") for _, _, _, btype in top_boxes):
        return []
    offsets: list[int] = []
    for pos, hdr_sz, sz, btype in top_boxes:
        if btype in (b"udta", b"meta"):
            offsets.append(pos + 4)
        elif btype == b"moov":
            for c_pos, _c_hdr, _c_sz, c_type in _walk_mp4_boxes(fh, pos + hdr_sz, pos + sz):
                if c_type in (b"udta", b"meta"):
                    offsets.append(c_pos + 4)
    return sorted(offsets)


def _find_mp4_tag_box_type_offsets(file_path: Path) -> list[int]:
    """Locate 4-byte box-type offsets of MP4 udta/meta tag atoms for an M4A/MP4 file on disk."""
    if file_path.suffix.lower() not in (".m4a", ".mp4"):
        return []
    try:
        with file_path.open("rb") as fh:
            return _find_mp4_tag_box_type_offsets_fh(fh, os.fstat(fh.fileno()).st_size)
    except OSError:
        return []


def _apply_mp4_tag_mask(chunk: bytes, chunk_start: int, patch_offsets: list[int]) -> bytes:
    """Mask any 4-byte udta/meta box types overlapping [chunk_start, chunk_start + len(chunk)) as b'free'."""
    if not patch_offsets:
        return chunk
    chunk_end = chunk_start + len(chunk)
    overlapping = [off for off in patch_offsets if off < chunk_end and (off + 4) > chunk_start]
    if not overlapping:
        return chunk
    buf = bytearray(chunk)
    replacement = b"free"
    for off in overlapping:
        ov_start = max(chunk_start, off)
        ov_end = min(chunk_end, off + 4)
        buf[ov_start - chunk_start : ov_end - chunk_start] = replacement[ov_start - off : ov_end - off]
    return bytes(buf)


def _mp4_tail_is_safe_to_hold(fh: Any, file_size: int, tail_bytes: int) -> bool:
    """Return True if an MP4/M4A file is faststart (moov box is present and ends before the held tail)."""
    if tail_bytes <= 0 or file_size <= tail_bytes:
        return False
    cutoff = file_size - tail_bytes
    found_moov = False
    for pos, _hdr_sz, sz, btype in _walk_mp4_boxes(fh, 0, file_size):
        if btype == b"moov":
            found_moov = True
            if (pos + sz) > cutoff:
                return False
    return found_moov


def _serve_local_file_with_range(
    file_path: Path,
    request: Request,
    *,
    mask_mp4_tags: bool = True,
    cache_header: str = "HIT",
    tail_drip_factory: Callable[[bytes], AsyncIterator[bytes]] | None = None,
    on_stream_start: Callable[[], None] | None = None,
    on_stream_close: Callable[[], None] | None = None,
) -> Response:
    """Serve a locally cached audio file with HTTP Range (206 Partial Content) support.

    Opens the file once up front so concurrent atomic tag rewrites (os.replace) cannot alter the
    inode or box offsets mid-stream.
    """
    fh = file_path.open("rb")
    try:
        file_size = os.fstat(fh.fileno()).st_size
        if file_size <= 0:
            fh.close()
            raise HTTPException(status_code=404, detail="Cached audio file is empty")
        media_type = _media_type_for_path(file_path)
        is_mp4 = file_path.suffix.lower() in (".m4a", ".mp4")
        patch_offsets = _find_mp4_tag_box_type_offsets_fh(fh, file_size) if (mask_mp4_tags and is_mp4) else []

        range_header = request.headers.get("range")
        start = 0
        end = file_size - 1
        status_code = 200
        headers: dict[str, str] = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
            "X-Amarok-YTMusic-Cache": cache_header,
        }

        if range_header and range_header.startswith("bytes="):
            spec = range_header.replace("bytes=", "", 1).split(",")[0].strip()
            if "-" in spec:
                start_s, end_s = spec.split("-", 1)
                try:
                    if start_s:
                        start = int(start_s)
                        end = int(end_s) if end_s else file_size - 1
                    elif end_s:
                        suffix = int(end_s)
                        start = max(0, file_size - suffix)
                        end = file_size - 1
                    else:
                        start = 0
                        end = file_size - 1
                except ValueError:
                    start = 0
                    end = file_size - 1
                else:
                    if start < 0 or start >= file_size or start > end:
                        fh.close()
                        return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})
                    end = min(end, file_size - 1)
                    status_code = 206
                    headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

        length = end - start + 1
        headers["Content-Length"] = str(length)

        if request.method == "HEAD":
            fh.close()
            return Response(status_code=status_code, headers=headers, media_type=media_type)

        tail_len = 0
        if (
            tail_drip_factory is not None
            and start == 0
            and end == file_size - 1
            and length >= GAPLESS_MIN_HOLD_FILE_BYTES
            and GAPLESS_TAIL_HOLD_BYTES > 0
        ):
            candidate_tail = min(GAPLESS_TAIL_HOLD_BYTES, length // 8)
            if candidate_tail > 0 and (not is_mp4 or _mp4_tail_is_safe_to_hold(fh, file_size, candidate_tail)):
                tail_len = candidate_tail
    except Exception:
        fh.close()
        raise

    if tail_len > 0 and tail_drip_factory is not None:
        async def paced_file_iter() -> AsyncIterator[bytes]:
            tail_data = b""
            if on_stream_start is not None:
                on_stream_start()
            try:
                try:
                    fh.seek(start)
                    body_remaining = length - tail_len
                    cursor = start
                    while body_remaining > 0:
                        chunk = fh.read(min(CHUNK_SIZE, body_remaining))
                        if not chunk:
                            break
                        if patch_offsets:
                            chunk = _apply_mp4_tag_mask(chunk, cursor, patch_offsets)
                        cursor += len(chunk)
                        body_remaining -= len(chunk)
                        yield chunk
                    if body_remaining == 0:
                        raw_tail = fh.read(tail_len)
                        if raw_tail:
                            tail_data = (
                                _apply_mp4_tag_mask(raw_tail, cursor, patch_offsets)
                                if patch_offsets
                                else raw_tail
                            )
                finally:
                    fh.close()
                if tail_data:
                    async for piece in tail_drip_factory(tail_data):
                        yield piece
            finally:
                if on_stream_close is not None:
                    on_stream_close()

        return StreamingResponse(paced_file_iter(), status_code=status_code, headers=headers, media_type=media_type)

    def file_iter():
        try:
            fh.seek(start)
            remaining = length
            cursor = start
            while remaining > 0:
                chunk = fh.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    break
                if patch_offsets:
                    chunk = _apply_mp4_tag_mask(chunk, cursor, patch_offsets)
                cursor += len(chunk)
                remaining -= len(chunk)
                yield chunk
        finally:
            fh.close()

    return StreamingResponse(file_iter(), status_code=status_code, headers=headers, media_type=media_type)


def create_app(
    store: SettingsStore | None = None,
    ipc_dir: Path | None = None,
    enable_ipc: bool = True,
    enable_mpris: bool = True,
) -> FastAPI:
    settings_store = store or SettingsStore()
    auth_manager = AuthManager(settings_store)
    metadata_store = MetadataStore(settings_store.metadata_db_path)
    notifier = SessionAlertManager(lambda: settings_store.load().base_url)
    importer = TrackImporter(auth_manager, metadata_store)
    catalog = YTMusicCatalogClient(auth_manager, on_session_issue=notifier.notify_session_issue)
    resolver = StreamResolver(auth_manager, on_session_issue=notifier.notify_session_issue)
    ampache = AmpacheBridge(
        catalog,
        auth_manager,
        state_path=settings_store.ampache_state_path,
        metadata_store=metadata_store,
        on_session_issue=notifier.notify_session_issue,
    )
    watcher = IPCWatcher(catalog, auth_manager, ipc_dir=ipc_dir or get_ipc_dir()) if enable_ipc else None
    mpris = MPRISMonitor(catalog, auth_manager, metadata_store=metadata_store, importer=importer)

    http_client: httpx.AsyncClient | None = None
    shutdown_event = asyncio.Event()
    last_bg_verify_at: float = 0.0
    last_amarok_stream_vid: str = ""
    last_amarok_stream_at: float = 0.0

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal http_client
        shutdown_event.clear()
        startup_settings = settings_store.load()
        use_v4 = startup_settings.use_ipv4_only()
        configure_ipv4_preference(use_v4)
        transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0") if use_v4 else None
        http_client = httpx.AsyncClient(
            transport=transport,
            follow_redirects=True,
            timeout=httpx.Timeout(connect=6.0, read=20.0, write=10.0, pool=6.0),
        )
        if watcher:
            watcher.start()
        if enable_mpris:
            mpris.start()
        try:
            yield
        finally:
            shutdown_event.set()
            await importer.stop()
            if enable_mpris:
                await mpris.stop()
            if watcher:
                await watcher.stop()
            if http_client:
                await http_client.aclose()
                http_client = None

    app = FastAPI(title="Amarok YouTube Music Bridge", lifespan=lifespan)
    # Expose components on app.state for testing and introspection
    app.state.auth = auth_manager
    app.state.metadata_store = metadata_store
    app.state.notifier = notifier
    app.state.importer = importer
    app.state.catalog = catalog
    app.state.resolver = resolver
    app.state.ampache = ampache
    app.state.watcher = watcher
    app.state.mpris = mpris
    app.state.shutdown_event = shutdown_event

    async def _verify_session_on_handshake() -> None:
        settings = settings_store.load()
        try:
            info = await asyncio.wait_for(asyncio.to_thread(auth_manager.verify_account), timeout=8.0)
            _cache_profile_from_info(info, settings.auth_mode)
            notifier.clear_session_issue()
        except Exception as exc:
            if is_session_issue_error(exc):
                notifier.notify_session_issue(str(exc), open_browser=True)

    @app.api_route("/ampache/server/xml.server.php", methods=["GET", "POST"])
    @app.api_route("/server/xml.server.php", methods=["GET", "POST"])
    async def ampache_xml_api(
        action: str = Query(default=""),
        filter: str = Query(default=""),
        limit: int = Query(default=0),
        id: int = Query(default=0),
        rating: int = Query(default=-1),
        auth: str = Query(default=""),
    ) -> Response:
        nonlocal last_bg_verify_at
        if (
            action.strip().lower() == "handshake"
            and auth_manager.is_authenticated()
            and not os.environ.get("PYTEST_CURRENT_TEST")
        ):
            now_mono = time.monotonic()
            if (now_mono - last_bg_verify_at) > 300.0:
                last_bg_verify_at = now_mono
                asyncio.create_task(_verify_session_on_handshake())
        xml_body = await asyncio.to_thread(
            ampache.handle_action, action, filter, limit, id, rating, auth_token=auth
        )
        return Response(content=xml_body, media_type="application/xml; charset=utf-8")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        html_path = WEB_DIR / "index.html"
        return HTMLResponse(content=html_path.read_text(encoding="utf-8"))

    def _cache_profile_from_info(info: dict[str, Any], auth_mode: str) -> None:
        if info and info.get("authenticated"):
            metadata_store.save_user_profile(
                CachedUserProfile(
                    account_name=str(info.get("accountName") or ""),
                    channel_handle=str(info.get("channelHandle") or ""),
                    account_photo_url=str(info.get("accountPhotoUrl") or ""),
                    auth_mode=auth_mode,
                    updated_at=time.time(),
                )
            )

    @app.get("/api/status")
    async def api_status(request: Request, verify: bool = False) -> dict[str, Any]:
        settings = settings_store.load()
        current_browser = detect_browser_from_user_agent(
            request.headers.get("user-agent", ""),
            request.headers.get("sec-ch-ua", ""),
        )
        authenticated = auth_manager.is_authenticated()
        account: dict[str, Any] | None = None
        verify_error: str | None = None
        if authenticated:
            cached_prof = None if verify else metadata_store.get_user_profile()
            if cached_prof is not None:
                account = cached_prof.to_dict()
            elif not verify:
                # Never block the dashboard when offline: return any cached profile immediately
                # and refresh in the background if reachable.
                stale_prof = metadata_store.get_user_profile(max_age=0)
                if stale_prof is not None:
                    account = stale_prof.to_dict()

                    async def _bg_refresh_profile() -> None:
                        try:
                            info = await asyncio.wait_for(
                                asyncio.to_thread(auth_manager.verify_account), timeout=6.0
                            )
                            _cache_profile_from_info(info, settings.auth_mode)
                            notifier.clear_session_issue()
                        except Exception as exc:
                            if is_session_issue_error(exc):
                                notifier.notify_session_issue(str(exc), open_browser=True)

                    asyncio.create_task(_bg_refresh_profile())
                else:
                    try:
                        account = await asyncio.wait_for(
                            asyncio.to_thread(auth_manager.verify_account), timeout=3.0
                        )
                        _cache_profile_from_info(account, settings.auth_mode)
                        notifier.clear_session_issue()
                    except (AuthError, asyncio.TimeoutError) as exc:
                        verify_error = str(exc) or "Timed out contacting YouTube Music (offline?)"
                        if is_session_issue_error(exc):
                            notifier.notify_session_issue(str(exc), open_browser=False)
            else:
                try:
                    account = await asyncio.wait_for(
                        asyncio.to_thread(auth_manager.verify_account), timeout=8.0
                    )
                    _cache_profile_from_info(account, settings.auth_mode)
                    notifier.clear_session_issue()
                except asyncio.TimeoutError:
                    verify_error = "Timed out verifying session with YouTube Music (offline?)"
                except AuthError as exc:
                    verify_error = str(exc)
                    if is_session_issue_error(exc):
                        notifier.notify_session_issue(str(exc), open_browser=False)

        cache_stats = await asyncio.to_thread(metadata_store.disk_stats)
        cache_stats["cacheDir"] = str(settings.resolved_collection_dir())
        cache_stats["maxCacheMb"] = settings.max_collection_cache_mb
        return {
            "authenticated": authenticated,
            "authMode": settings.auth_mode,
            "browserSource": settings.browser_source,
            "audioQuality": settings.audio_quality,
            "scrobbleHistory": settings.scrobble_history,
            "autoImportMetadata": settings.auto_import_metadata,
            "autoImportCollection": settings.auto_import_collection,
            "collectionDir": str(settings.resolved_collection_dir()),
            "maxCollectionCacheMb": settings.max_collection_cache_mb,
            "searchGroupLevel1": settings.search_group_level1,
            "searchGroupLevel2": settings.search_group_level2,
            "searchSort": settings.search_sort,
            "searchScope": settings.search_scope,
            "baseUrl": settings.base_url,
            "account": account,
            "verifyError": verify_error,
            "sessionIssue": notifier.status_dict(),
            "currentBrowser": current_browser,
            "browsers": [asdict(b) for b in detect_browsers()],
            "nowPlaying": mpris.state.to_dict(),
            "cacheStats": cache_stats,
        }

    @app.post("/api/auth/browser-extract")
    async def api_auth_browser(req: BrowserExtractRequest) -> dict[str, Any]:
        try:
            info = await asyncio.to_thread(
                auth_manager.authenticate_from_browser,
                req.browser,
                req.profile,
                req.keyring,
                req.authuser,
            )
            _cache_profile_from_info(info, "browser")
            catalog.clear_cache()
            resolver.clear_cache()
            ampache.rotate_session()
            notifier.clear_session_issue()
            return {
                **info,
                "ampacheSessionRotated": True,
                "amarokRunning": mpris.state.amarok_running,
            }
        except AuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/auth/headers")
    async def api_auth_headers(req: HeadersAuthRequest) -> dict[str, Any]:
        try:
            info = await asyncio.to_thread(auth_manager.authenticate_from_raw_headers, req.raw_headers)
            _cache_profile_from_info(info, "browser")
            catalog.clear_cache()
            resolver.clear_cache()
            ampache.rotate_session()
            notifier.clear_session_issue()
            return {
                **info,
                "ampacheSessionRotated": True,
                "amarokRunning": mpris.state.amarok_running,
            }
        except AuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/auth/oauth/start")
    async def api_oauth_start(req: OAuthStartRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                auth_manager.start_oauth_device_flow, req.client_id, req.client_secret
            )
        except AuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/auth/oauth/complete")
    async def api_oauth_complete() -> dict[str, Any]:
        try:
            info = await asyncio.to_thread(auth_manager.complete_oauth_device_flow)
            _cache_profile_from_info(info, "oauth")
            catalog.clear_cache()
            resolver.clear_cache()
            ampache.rotate_session()
            notifier.clear_session_issue()
            return {
                **info,
                "ampacheSessionRotated": True,
                "amarokRunning": mpris.state.amarok_running,
            }
        except AuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/auth/logout")
    async def api_logout() -> dict[str, Any]:
        auth_manager.logout()
        metadata_store.clear_user_profile()
        catalog.clear_cache()
        resolver.clear_cache()
        ampache.rotate_session()
        notifier.clear_session_issue()
        return {"ok": True}

    @app.post("/api/settings")
    async def api_settings(req: SettingsUpdateRequest) -> dict[str, Any]:
        settings = settings_store.load()
        old_dir = settings.resolved_collection_dir()
        if req.audio_quality is not None:
            if req.audio_quality not in ("best", "opus", "m4a", "medium"):
                raise HTTPException(status_code=400, detail="Invalid audio_quality option")
            settings.audio_quality = req.audio_quality
            resolver.clear_cache()
        if req.scrobble_history is not None:
            settings.scrobble_history = req.scrobble_history
        if req.auto_import_metadata is not None:
            settings.auto_import_metadata = req.auto_import_metadata
        if req.auto_import_collection is not None:
            settings.auto_import_collection = req.auto_import_collection
        if req.collection_dir is not None:
            settings.collection_dir = req.collection_dir.strip()
            new_dir = settings.resolved_collection_dir()
            try:
                validate_cache_dir(new_dir)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if req.max_collection_cache_mb is not None:
            settings.max_collection_cache_mb = max(0, int(req.max_collection_cache_mb))

        search_prefs_changed = False
        if req.search_group_level1 is not None:
            if req.search_group_level1 not in SEARCH_GROUP_LEVEL1_OPTIONS:
                raise HTTPException(status_code=400, detail="Invalid search_group_level1 option")
            if settings.search_group_level1 != req.search_group_level1:
                search_prefs_changed = True
            settings.search_group_level1 = req.search_group_level1
        if req.search_group_level2 is not None:
            if req.search_group_level2 not in SEARCH_GROUP_LEVEL2_OPTIONS:
                raise HTTPException(status_code=400, detail="Invalid search_group_level2 option")
            if settings.search_group_level2 != req.search_group_level2:
                search_prefs_changed = True
            settings.search_group_level2 = req.search_group_level2
        if req.search_sort is not None:
            if req.search_sort not in SEARCH_SORT_OPTIONS:
                raise HTTPException(status_code=400, detail="Invalid search_sort option")
            if settings.search_sort != req.search_sort:
                search_prefs_changed = True
            settings.search_sort = req.search_sort
        if req.search_scope is not None:
            if req.search_scope not in SEARCH_SCOPE_OPTIONS:
                raise HTTPException(status_code=400, detail="Invalid search_scope option")
            if settings.search_scope != req.search_scope:
                search_prefs_changed = True
            settings.search_scope = req.search_scope

        settings_store.save(settings)
        if search_prefs_changed:
            ampache.rotate_session()

        migration: dict[str, Any] | None = None
        new_dir = settings.resolved_collection_dir()
        if req.migrate_collection and old_dir.resolve(strict=False) != new_dir.resolve(strict=False):
            try:
                migration = await asyncio.to_thread(importer.migrate_cache_dir_sync, old_dir, new_dir)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        cache_stats = await asyncio.to_thread(metadata_store.disk_stats)
        cache_stats["cacheDir"] = str(new_dir)
        cache_stats["maxCacheMb"] = settings.max_collection_cache_mb
        return {
            "ok": True,
            "audioQuality": settings.audio_quality,
            "scrobbleHistory": settings.scrobble_history,
            "autoImportMetadata": settings.auto_import_metadata,
            "autoImportCollection": settings.auto_import_collection,
            "collectionDir": str(new_dir),
            "maxCollectionCacheMb": settings.max_collection_cache_mb,
            "searchGroupLevel1": settings.search_group_level1,
            "searchGroupLevel2": settings.search_group_level2,
            "searchSort": settings.search_sort,
            "searchScope": settings.search_scope,
            "ampacheSessionRotated": search_prefs_changed,
            "migration": migration,
            "cacheStats": cache_stats,
        }

    @app.get("/api/cache/tracks")
    async def api_cached_tracks(
        limit: int = Query(default=100, ge=1, le=500),
        q: str = Query(default=""),
        offline_only: bool = Query(default=False),
    ) -> dict[str, Any]:
        settings = settings_store.load()
        tracks = await asyncio.to_thread(metadata_store.list_tracks, limit, q, offline_only)
        stats = await asyncio.to_thread(metadata_store.disk_stats)
        stats["cacheDir"] = str(settings.resolved_collection_dir())
        stats["maxCacheMb"] = settings.max_collection_cache_mb
        return {
            "ok": True,
            "stats": stats,
            "items": [t.to_dict() for t in tracks],
        }

    @app.post("/api/cache/scan")
    async def api_scan_cache() -> dict[str, Any]:
        settings = settings_store.load()
        scan = await asyncio.to_thread(importer.scan_cache_dir_sync)
        stats = await asyncio.to_thread(metadata_store.disk_stats)
        stats["cacheDir"] = str(settings.resolved_collection_dir())
        stats["maxCacheMb"] = settings.max_collection_cache_mb
        return {"ok": True, "scan": scan, "stats": stats}

    @app.post("/api/cache/sync-missing")
    async def api_sync_missing_cache(limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:
        settings = settings_store.load()
        sync = await asyncio.to_thread(importer.sync_missing_tracks_sync, limit)
        stats = await asyncio.to_thread(metadata_store.disk_stats)
        stats["cacheDir"] = str(settings.resolved_collection_dir())
        stats["maxCacheMb"] = settings.max_collection_cache_mb
        return {"ok": True, "sync": sync, "stats": stats}

    @app.post("/api/tracks/{video_id}/import")
    async def api_import_track(video_id: str, refresh: bool = False) -> dict[str, Any]:
        try:
            track = await importer.on_track_played(
                video_id,
                record_play=False,
                force_collection_import=True,
                force_refresh=refresh,
            )
            if not track:
                raise HTTPException(status_code=404, detail="Could not import track metadata")
            return {"ok": True, "track": track.to_dict()}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.api_route("/cover/{video_id}", methods=["GET", "HEAD"])
    async def get_cover_art(video_id: str) -> Response:
        cached = metadata_store.get_track(video_id)
        if cached and cached.cover_local_path and Path(cached.cover_local_path).exists():
            return FileResponse(cached.cover_local_path)
        for ext in (".jpg", ".png"):
            p = settings_store.covers_cache_dir / f"{video_id}{ext}"
            if p.exists():
                return FileResponse(p)
        raise HTTPException(status_code=404, detail="Cover art not cached")

    @app.get("/api/now-playing")
    async def api_now_playing() -> dict[str, Any]:
        state = await mpris.refresh_once()
        return {**state.to_dict(), "sessionIssue": notifier.status_dict()}

    @app.post("/api/open-ui")
    async def api_open_ui() -> dict[str, Any]:
        url = await asyncio.to_thread(
            notifier.open_settings_ui,
            session_expired=bool(notifier.status_dict().get("active")),
        )
        return {"ok": True, "url": url}

    @app.post("/api/mpris/control")
    async def api_mpris_control(req: MPRISControlRequest) -> dict[str, Any]:
        if req.command not in ALLOWED_CONTROLS:
            raise HTTPException(status_code=400, detail=f"Unsupported command {req.command!r}")
        mpris.note_manual_control(req.command)
        ok = await asyncio.to_thread(mpris.control_sync, req.command)
        if not ok:
            raise HTTPException(status_code=503, detail="Amarok is not reachable over MPRIS2 D-Bus")
        state = await mpris.refresh_once(force=True)
        return {"ok": True, "nowPlaying": state.to_dict()}

    @app.post("/api/amarok/restart")
    async def api_restart_amarok() -> dict[str, Any]:
        catalog.clear_cache()
        resolver.clear_cache()
        ampache.rotate_session()
        try:
            result = await asyncio.to_thread(mpris.restart_amarok_sync)
        except (RuntimeError, OSError) as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        state = await mpris.refresh_once(force=True)
        return {**result, "nowPlaying": state.to_dict()}

    @app.post("/api/tracks/{video_id}/rate")
    async def api_rate_track(video_id: str, req: RateTrackRequest) -> dict[str, Any]:
        try:
            if req.amarok_rating is not None:
                clamped = max(0, min(10, int(req.amarok_rating)))
                like_status = amarok_rating_to_like_status(clamped)
                saved = await asyncio.to_thread(
                    metadata_store.set_user_rating, video_id, clamped, like_status
                )
                # Keep live MPRIS snapshot immediately consistent for the Current Track applet
                if mpris.state.video_id == video_id:
                    mpris.state.amarok_rating = saved.effective_amarok_rating()
                    mpris.state.user_rating = saved.amarok_rating_float()
                    mpris.state.like_status = saved.like_status

                # Sync to YouTube Music and local .m4a FMPS_Rating in the background so star clicks are instant
                async def _bg_sync() -> None:
                    if auth_manager.is_authenticated():
                        try:
                            await asyncio.to_thread(catalog.rate_track, video_id, like_status)
                        except Exception as exc:
                            log.warning("YouTube Music rating sync failed for %s: %s", video_id, exc)
                    try:
                        await asyncio.to_thread(importer.sync_tags_for_track_sync, video_id)
                    except Exception as exc:
                        log.warning("Local M4A rating tag sync failed for %s: %s", video_id, exc)

                asyncio.create_task(_bg_sync())
                return {
                    "ok": True,
                    "videoId": video_id,
                    "amarokRating": saved.effective_amarok_rating(),
                    "rating": like_status,
                    "playCount": saved.play_count,
                    "score": saved.score,
                    "scoreDisplay": int(round(saved.score)),
                    "lastPlayed": saved.last_played,
                    "lastPlayedDisplay": format_last_played(saved.last_played),
                }

            target_rating = req.rating or "LIKE"
            res = await asyncio.to_thread(catalog.rate_track, video_id, target_rating)
            saved = await asyncio.to_thread(metadata_store.update_like_status, video_id, res["rating"])
            await asyncio.to_thread(importer.sync_tags_for_track_sync, video_id)
            if saved:
                res["amarokRating"] = saved.effective_amarok_rating()
            return res
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/tracks/{video_id}/lyrics")
    async def api_track_lyrics(video_id: str) -> dict[str, Any]:
        cached = metadata_store.get_track(video_id)
        if cached and cached.lyrics:
            return {
                "videoId": video_id,
                "found": True,
                "lyrics": cached.lyrics,
                "source": cached.lyrics_source,
            }
        try:
            return await asyncio.to_thread(catalog.get_track_lyrics, video_id)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/cache/clear")
    async def api_clear_cache() -> dict[str, Any]:
        catalog.clear_cache()
        resolver.clear_cache()
        ampache.rotate_session()
        return {"ok": True}

    @app.get("/api/search")
    async def api_search(q: str = Query(..., min_length=1)) -> dict[str, Any]:
        try:
            settings = settings_store.load()
            spec = parse_search_query(
                q,
                default_level1=settings.search_group_level1,
                default_level2=settings.search_group_level2,
                default_sort=settings.search_sort,
                default_scope=settings.search_scope,
            )
            search_q = spec.query or q.strip()
            items = await asyncio.to_thread(catalog.search_songs_direct, search_q)
            if spec.sort == "title_asc":
                items = sorted(items, key=lambda t: str(t.get("itemName") or "").casefold())
            elif spec.sort == "title_desc":
                items = sorted(items, key=lambda t: str(t.get("itemName") or "").casefold(), reverse=True)
            return {"ok": True, "items": items, "sort": spec.sort}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    def _remaining_budget(deadline: float | None) -> float | None:
        if deadline is None:
            return None
        return deadline - time.monotonic()

    async def _resolve_within_deadline(
        video_id: str,
        *,
        force_refresh: bool = False,
        deadline: float | None = None,
    ) -> Any:
        rem = _remaining_budget(deadline)
        if rem is not None:
            if rem <= 0.2:
                raise StreamResolutionError(f"Exceeded startup deadline resolving {video_id}")
            try:
                return await asyncio.wait_for(
                    resolver.resolve(video_id, force_refresh=force_refresh),
                    timeout=rem,
                )
            except asyncio.TimeoutError as exc:
                raise StreamResolutionError(
                    f"Exceeded startup deadline resolving {video_id}"
                ) from exc
        return await resolver.resolve(video_id, force_refresh=force_refresh)

    async def _probe_stream_length(
        video_id: str, *, deadline: float | None = None
    ) -> tuple[Any, int | None, str]:
        """Resolve stream metadata and ensure total content_length is known for chunked Range fetching."""
        assert http_client is not None
        for attempt in range(2):
            stream = await _resolve_within_deadline(
                video_id, force_refresh=(attempt == 1), deadline=deadline
            )
            if stream.content_length and stream.content_length > 0:
                return stream, stream.content_length, stream.content_type

            upstream_headers = {
                k: v for k, v in stream.http_headers.items() if k.lower() not in ("host", "accept-encoding")
            }
            rem = _remaining_budget(deadline)
            if rem is not None and rem <= 0.2:
                raise StreamResolutionError(f"Exceeded startup deadline probing {video_id}")
            head_coro = http_client.head(stream.url, headers=upstream_headers)
            try:
                resp = (
                    await asyncio.wait_for(head_coro, timeout=rem)
                    if rem is not None
                    else await head_coro
                )
            except asyncio.TimeoutError as exc:
                raise StreamResolutionError(f"Timed out probing {video_id}") from exc
            if resp.status_code in (403, 410) and attempt == 0:
                rem_after = _remaining_budget(deadline)
                if rem_after is None or rem_after >= 3.0:
                    resolver.invalidate(video_id)
                    continue
                raise StreamResolutionError(
                    f"Upstream returned {resp.status_code} probing {video_id} with insufficient time to refresh"
                )
            cl = resp.headers.get("content-length")
            mime = resp.headers.get("content-type") or stream.content_type
            total = int(cl) if (cl and cl.isdigit()) else None
            if total:
                stream.content_length = total
            return stream, total, mime
        raise StreamResolutionError(f"Upstream rejected stream probe for {video_id}")

    async def _fetch_upstream_chunk(
        video_id: str,
        start: int,
        end: int,
        *,
        deadline: float | None = None,
    ) -> tuple[bytes, str]:
        """Fetch an exact byte range from YouTube's CDN with same-URL cold-edge 403 retry & URL refresh."""
        assert http_client is not None
        last_err: Exception | None = None
        max_resolve_attempts = 2
        for resolve_attempt in range(max_resolve_attempts):
            if resolve_attempt > 0:
                rem = _remaining_budget(deadline)
                if rem is not None and rem < 3.0:
                    break
            stream = await _resolve_within_deadline(
                video_id, force_refresh=(resolve_attempt > 0), deadline=deadline
            )
            upstream_headers = {
                k: v for k, v in stream.http_headers.items() if k.lower() not in ("host", "accept-encoding")
            }
            upstream_headers["Range"] = f"bytes={start}-{end}"
            is_fresh = (
                stream.resolved_at > 0.0
                and (time.time() - stream.resolved_at) < FRESH_URL_MAX_AGE_SECONDS
            )
            same_url_retries = len(SAME_URL_403_RETRY_DELAYS) if is_fresh else 0

            should_refresh_url = False
            for retry_idx in range(same_url_retries + 1):
                rem = _remaining_budget(deadline)
                if rem is not None and rem <= 0.2:
                    last_err = last_err or StreamResolutionError(
                        f"Exceeded startup deadline fetching chunk {start}-{end} for {video_id}"
                    )
                    break
                try:
                    get_coro = http_client.get(stream.url, headers=upstream_headers)
                    resp = (
                        await asyncio.wait_for(get_coro, timeout=rem)
                        if rem is not None
                        else await get_coro
                    )
                    if resp.status_code in (200, 206):
                        data = resp.content
                        mime = resp.headers.get("content-type") or stream.content_type
                        # Guard against upstream returning full body (200) instead of slice (206)
                        if resp.status_code == 200 and (start > 0 or len(data) > (end - start + 1)):
                            data = data[start : end + 1]
                        if data:
                            return data, mime
                        last_err = RuntimeError(f"Upstream HTTP {resp.status_code} empty body")
                        break
                    last_err = RuntimeError(f"Upstream HTTP {resp.status_code}")
                    if resp.status_code == 403 and retry_idx < same_url_retries:
                        delay = SAME_URL_403_RETRY_DELAYS[retry_idx]
                        rem_sleep = _remaining_budget(deadline)
                        if rem_sleep is not None and rem_sleep < delay + 0.5:
                            should_refresh_url = True
                            break
                        log.info(
                            "Upstream returned 403 on fresh URL for %s (chunk %d-%d); retrying same URL in %.2fs",
                            video_id,
                            start,
                            end,
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                    if resp.status_code in (403, 410):
                        should_refresh_url = True
                    break
                except asyncio.TimeoutError as exc:
                    last_err = exc
                    log.warning(
                        "Upstream chunk %d-%d timed out for %s (resolve=%d, retry=%d)",
                        start,
                        end,
                        video_id,
                        resolve_attempt + 1,
                        retry_idx,
                    )
                    break
                except httpx.HTTPError as exc:
                    last_err = exc
                    log.warning(
                        "Upstream chunk %d-%d failed for %s (resolve=%d, retry=%d): %s",
                        start,
                        end,
                        video_id,
                        resolve_attempt + 1,
                        retry_idx,
                        exc,
                    )
                    delay = 0.15 * (retry_idx + 1)
                    rem_sleep = _remaining_budget(deadline)
                    if rem_sleep is not None and rem_sleep < delay + 0.5:
                        should_refresh_url = True
                        break
                    if retry_idx < same_url_retries:
                        await asyncio.sleep(delay)
                        continue
                    should_refresh_url = True
                    break

            if should_refresh_url and resolve_attempt + 1 < max_resolve_attempts:
                resolver.invalidate(video_id)
                rem_after = _remaining_budget(deadline)
                if rem_after is None or rem_after >= 3.0:
                    log.info(
                        "Upstream returned %s on chunk %d-%d for %s; refreshing URL",
                        last_err,
                        start,
                        end,
                        video_id,
                    )
                    continue
            break

        raise StreamResolutionError(f"Failed fetching chunk {start}-{end} for {video_id}: {last_err}")

    def _parse_range_header(range_header: str | None, total_size: int) -> tuple[int, int, bool] | None:
        """Parse an HTTP Range header into (start, end, is_partial), or None if unsatisfiable."""
        if not range_header or not range_header.startswith("bytes="):
            return 0, total_size - 1, False
        spec = range_header.replace("bytes=", "", 1).split(",")[0].strip()
        if "-" not in spec:
            return 0, total_size - 1, False
        start_s, end_s = spec.split("-", 1)
        try:
            if start_s:
                start = int(start_s)
                end = int(end_s) if end_s else total_size - 1
            elif end_s:
                suffix = int(end_s)
                start = max(0, total_size - suffix)
                end = total_size - 1
            else:
                return 0, total_size - 1, False
        except ValueError:
            return 0, total_size - 1, False
        if start < 0 or start >= total_size or start > end:
            return None
        return start, min(end, total_size - 1), True

    async def _sleep_interruptible(seconds: float) -> bool:
        """Sleep up to `seconds`, returning True immediately if shutdown_event fires."""
        if shutdown_event.is_set():
            return True
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=max(0.01, seconds))
            return True
        except asyncio.TimeoutError:
            return shutdown_event.is_set()

    def _amarok_safe_skip_response(
        video_id: str,
        request: Request,
        reason: str,
        *,
        prefetch_hold: Any | None = None,
    ) -> Response | None:
        """If Amarok's GStreamer requests an unplayable track, return silent WAV so Amarok skips cleanly.

        Amarok 3.3.3's EngineGstPipeline::cb_error() never resets its GStreamer pipeline on HTTP 404/502,
        permanently wedging playback until restart. A valid silent WAV triggers clean EOS instead, while
        withholding its final bytes briefly ensures slotNewTrackPlaying clears m_nextTrackCandidate first.
        """
        if not _is_amarok_client(request):
            return None
        log.warning(
            "Track %s unavailable (%s); returning %dms silent WAV so Amarok advances without wedging",
            video_id,
            reason,
            SILENT_SKIP_DURATION_MS,
        )
        total = len(SILENT_SKIP_WAV)
        parsed = _parse_range_header(request.headers.get("range"), total)
        if parsed is None:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
        start, end, is_partial = parsed
        payload = SILENT_SKIP_WAV[start : end + 1]
        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
            "Content-Length": str(len(payload)),
        }
        if is_partial:
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            return Response(
                content=b"" if request.method == "HEAD" else payload,
                status_code=206,
                headers=headers,
                media_type="audio/wav",
            )
        if request.method == "HEAD":
            return Response(content=b"", status_code=200, headers=headers, media_type="audio/wav")

        hold_bytes = min(SILENT_SKIP_HOLD_BYTES, len(payload) // 4)
        if prefetch_hold is not None and hold_bytes > 0 and mpris.state.amarok_running:
            async def skip_prefetch_iter() -> AsyncIterator[bytes]:
                prefetch_hold.start_watcher()
                try:
                    yield payload[:-hold_bytes]
                    async for piece in prefetch_hold.drip_tail(payload[-hold_bytes:]):
                        yield piece
                finally:
                    prefetch_hold.stop_watcher()

            return StreamingResponse(
                skip_prefetch_iter(),
                status_code=200,
                headers=headers,
                media_type="audio/wav",
            )

        if mpris.state.amarok_running and SILENT_SKIP_DIRECT_HOLD_SECONDS > 0 and hold_bytes > 0:
            async def skip_direct_iter() -> AsyncIterator[bytes]:
                yield payload[:-hold_bytes]
                await _sleep_interruptible(SILENT_SKIP_DIRECT_HOLD_SECONDS)
                if await request.is_disconnected():
                    return
                yield payload[-hold_bytes:]

            return StreamingResponse(
                skip_direct_iter(),
                status_code=200,
                headers=headers,
                media_type="audio/wav",
            )

        return Response(
            content=payload,
            status_code=200,
            headers=headers,
            media_type="audio/wav",
        )

    class _GaplessPrefetchHold:
        """Coordinates pre-fetch cb_buffering freeze recovery and gapless EOF tail holding."""

        def __init__(
            self,
            video_id: str,
            request: Request,
            req_started_at: float,
            same_track_initial_pos: float,
            initial_vid: str,
            initial_dur_sec: float,
            initial_was_playing: bool,
        ) -> None:
            self.video_id = video_id
            self.request = request
            self.req_started_at = req_started_at
            self.same_track_initial_pos = same_track_initial_pos
            self.initial_vid = initial_vid
            self.initial_dur_sec = initial_dur_sec
            self.initial_was_playing = initial_was_playing
            self.nudge_sent = False
            self.paused_since: float | None = None
            self.paused_pos: float | None = None
            self.tail_phase = False
            self._watcher_task: asyncio.Task[None] | None = None

        def _track_has_entered(self, cur_snap: Any, now_mono: float) -> bool:
            if not cur_snap.amarok_running:
                return (now_mono - self.req_started_at) >= GAPLESS_FALLBACK_HOLD_SECONDS
            if cur_snap.playback_status == "Stopped":
                return True
            if self.same_track_initial_pos >= 0.0:
                return (
                    cur_snap.video_id != self.video_id
                    or cur_snap.position_sec < max(2.0, self.same_track_initial_pos - 1.5)
                )
            return cur_snap.video_id == self.video_id

        def _prefetch_was_abandoned(self, cur_snap: Any) -> bool:
            return bool(
                cur_snap.amarok_running
                and self.initial_vid
                and self.same_track_initial_pos < 0.0
                and cur_snap.video_id not in ("", self.initial_vid, self.video_id)
            )

        async def _get_fresh_snap(self) -> Any:
            if enable_mpris:
                try:
                    return await asyncio.wait_for(mpris.refresh_once(), timeout=0.5)
                except Exception:
                    return mpris.state
            return mpris.state

        async def _maybe_nudge_buffering_freeze(self, cur_snap: Any, now_mono: float) -> None:
            if (
                not self.initial_was_playing
                or self.nudge_sent
                or not cur_snap.amarok_running
                or mpris.recently_paused_by_control()
            ):
                self.paused_since = None
                self.paused_pos = None
                return

            if self.same_track_initial_pos >= 0.0:
                on_prev_track = (
                    cur_snap.video_id == self.video_id
                    and cur_snap.position_sec >= max(2.0, self.same_track_initial_pos - 1.5)
                )
            else:
                on_prev_track = bool(self.initial_vid and cur_snap.video_id == self.initial_vid)

            dur = cur_snap.duration_sec or self.initial_dur_sec
            near_end = (dur <= 0.0) or ((dur - cur_snap.position_sec) <= GAPLESS_FREEZE_END_WINDOW_SECONDS)

            if cur_snap.playback_status == "Paused" and on_prev_track and near_end:
                if self.paused_since is None or (
                    self.paused_pos is not None and abs(cur_snap.position_sec - self.paused_pos) >= 1.0
                ):
                    self.paused_since = now_mono
                    self.paused_pos = cur_snap.position_sec
                elif (now_mono - self.paused_since) >= max(0.0, GAPLESS_FREEZE_NUDGE_DELAY_SECONDS):
                    nudge_cmd: str | None
                    if (
                        self.same_track_initial_pos < 0.0
                        and cur_snap.can_go_next
                        and cur_snap.loop_status != "Track"
                    ):
                        nudge_cmd = "Next"
                    elif self.same_track_initial_pos >= 0.0 or (
                        cur_snap.url and not cur_snap.url.startswith("http")
                    ):
                        nudge_cmd = "Play"
                    else:
                        nudge_cmd = None

                    if nudge_cmd is not None:
                        self.nudge_sent = True
                        log.info(
                            "Detected Amarok cb_buffering PAUSE freeze during pre-fetch of %s while %s stalled at %.1fs/%.1fs; sending single MPRIS %s nudge",
                            self.video_id,
                            self.initial_vid or self.video_id,
                            cur_snap.position_sec,
                            dur,
                            nudge_cmd,
                        )
                        try:
                            await asyncio.to_thread(mpris.control_sync, nudge_cmd)
                        except Exception as exc:
                            log.debug("MPRIS %s nudge failed for %s: %s", nudge_cmd, self.video_id, exc)
            else:
                self.paused_since = None
                self.paused_pos = None

        def start_watcher(self) -> None:
            if (
                not self.initial_was_playing
                or GAPLESS_FREEZE_NUDGE_DELAY_SECONDS < 0
                or self._watcher_task is not None
            ):
                return

            async def _watch() -> None:
                try:
                    while not self.tail_phase and not self.nudge_sent and not shutdown_event.is_set():
                        if await _sleep_interruptible(GAPLESS_FREEZE_POLL_INTERVAL_SECONDS):
                            return
                        if self.tail_phase or await self.request.is_disconnected():
                            return
                        cur_snap = await self._get_fresh_snap()
                        now_mono = time.monotonic()
                        if self._track_has_entered(cur_snap, now_mono) or self._prefetch_was_abandoned(cur_snap):
                            return
                        if (now_mono - self.req_started_at) >= max(
                            GAPLESS_TAIL_MAX_HOLD_SECONDS, GAPLESS_PAUSED_MAX_HOLD_SECONDS
                        ):
                            return
                        await self._maybe_nudge_buffering_freeze(cur_snap, now_mono)
                except asyncio.CancelledError:
                    return

            self._watcher_task = asyncio.create_task(_watch())

        def stop_watcher(self) -> None:
            self.tail_phase = True
            if self._watcher_task is not None and not self._watcher_task.done():
                self._watcher_task.cancel()

        def drip_tail(self, tail_data: bytes) -> AsyncIterator[bytes]:
            async def _drip() -> AsyncIterator[bytes]:
                self.stop_watcher()
                if await self.request.is_disconnected():
                    return
                if shutdown_event.is_set():
                    yield tail_data
                    return
                cur_snap = await self._get_fresh_snap()
                if self._track_has_entered(cur_snap, time.monotonic()) or self._prefetch_was_abandoned(cur_snap):
                    yield tail_data
                    return

                hold_started = time.monotonic()
                last_drip_at = hold_started
                pos = 0
                n = len(tail_data)
                keepalive_bytes = max(1, min(GAPLESS_TAIL_KEEPALIVE_BYTES, max(1, n // 32)))

                while pos < n:
                    if await self.request.is_disconnected():
                        return
                    if shutdown_event.is_set():
                        yield tail_data[pos:]
                        return

                    now_mono = time.monotonic()
                    remaining = n - pos
                    if remaining > 1 and (now_mono - last_drip_at) >= max(
                        0.01, GAPLESS_TAIL_KEEPALIVE_INTERVAL_SECONDS
                    ):
                        step = min(keepalive_bytes, remaining - 1)
                        yield tail_data[pos : pos + step]
                        pos += step
                        last_drip_at = now_mono

                    await _sleep_interruptible(GAPLESS_TAIL_DRIP_INTERVAL_SECONDS)
                    if await self.request.is_disconnected():
                        return

                    now_mono = time.monotonic()
                    cur_snap = await self._get_fresh_snap()
                    await self._maybe_nudge_buffering_freeze(cur_snap, now_mono)
                    entered = self._track_has_entered(cur_snap, now_mono)
                    abandoned = self._prefetch_was_abandoned(cur_snap)
                    shutting_down = shutdown_event.is_set()
                    cap = (
                        max(GAPLESS_TAIL_MAX_HOLD_SECONDS, GAPLESS_PAUSED_MAX_HOLD_SECONDS)
                        if (
                            cur_snap.amarok_running
                            and cur_snap.playback_status == "Paused"
                            and (self.nudge_sent or mpris.recently_paused_by_control())
                        )
                        else GAPLESS_TAIL_MAX_HOLD_SECONDS
                    )
                    timed_out = (now_mono - hold_started) >= max(0.0, cap)

                    if entered or abandoned or timed_out or shutting_down:
                        if (
                            entered
                            and not abandoned
                            and not shutting_down
                            and cur_snap.amarok_running
                            and cur_snap.playback_status != "Stopped"
                            and GAPLESS_TAIL_SETTLE_SECONDS > 0
                        ):
                            await _sleep_interruptible(GAPLESS_TAIL_SETTLE_SECONDS)
                            if await self.request.is_disconnected():
                                return
                        if timed_out and not entered and not abandoned and not shutting_down:
                            log.warning(
                                "Gapless EOF tail hold timed out for %s after %.2fs (mpris=%s/%s, nudge_sent=%s); releasing EOF and marking poisoned",
                                self.video_id,
                                time.monotonic() - hold_started,
                                cur_snap.playback_status,
                                cur_snap.video_id,
                                self.nudge_sent,
                            )
                            mpris.mark_gapless_poisoned(self.video_id, reason="tail_hold_timeout")
                        else:
                            log.debug(
                                "Released gapless EOF tail for %s after %.2fs (entered=%s, abandoned=%s, shutdown=%s, mpris=%s/%s)",
                                self.video_id,
                                time.monotonic() - hold_started,
                                entered,
                                abandoned,
                                shutting_down,
                                cur_snap.playback_status,
                                cur_snap.video_id,
                            )
                        yield tail_data[pos:]
                        return

            return _drip()

    async def _plan_gapless_tail_hold(
        video_id: str,
        request: Request,
        req_started_at: float,
    ) -> _GaplessPrefetchHold | None:
        """Build a pre-fetch coordinator when Amarok is pre-fetching a gapless next track.

        Prevents GStreamer playbin3 from hitting HTTP EOF and firing about-to-finish *before*
        STREAM_START clears Playlist::Actions::m_nextTrackCandidate in Amarok 3.3.3, and
        auto-recovers from EngineGstPipeline::cb_buffering() PAUSE freezes.
        """
        if request.method != "GET" or not _is_amarok_client(request) or GAPLESS_TAIL_HOLD_BYTES <= 0:
            return None

        if enable_mpris:
            try:
                snap = await asyncio.wait_for(mpris.refresh_once(), timeout=0.5)
            except Exception:
                snap = mpris.state
        else:
            snap = mpris.state
            if not snap.amarok_running:
                return None

        same_track_initial_pos = -1.0
        if snap.amarok_running:
            if snap.playback_status == "Playing" and snap.video_id != video_id:
                same_track_initial_pos = -1.0
            elif snap.playback_status == "Playing" and snap.video_id == video_id and snap.position_sec >= 2.0:
                same_track_initial_pos = snap.position_sec
            else:
                return None
        elif last_amarok_stream_vid and (req_started_at - last_amarok_stream_at) < 900.0:
            same_track_initial_pos = -1.0
        else:
            return None

        return _GaplessPrefetchHold(
            video_id=video_id,
            request=request,
            req_started_at=req_started_at,
            same_track_initial_pos=same_track_initial_pos,
            initial_vid=snap.video_id if snap.amarok_running else "",
            initial_dur_sec=snap.duration_sec if snap.amarok_running else 0.0,
            initial_was_playing=bool(snap.amarok_running and snap.playback_status == "Playing"),
        )

    def _compute_upstream_pace_bps(
        stream: Any,
        request: Request,
        req_start: int,
        req_end: int,
        total_size: int,
    ) -> int:
        """Compute gentle post-burst pacing rate (bytes/sec) for Amarok live full-file streams."""
        if (
            request.method != "GET"
            or not _is_amarok_client(request)
            or req_start != 0
            or req_end != total_size - 1
            or UPSTREAM_PACED_BYTES_PER_SEC <= 0
            or total_size <= UPSTREAM_INITIAL_BURST_BYTES
            or (not enable_mpris and not mpris.state.amarok_running)
        ):
            return 0
        abr = getattr(stream, "abr", None)
        if abr is not None and abr > 0:
            est = int((float(abr) * 1000.0 / 8.0) * 3.5)
            return max(UPSTREAM_PACED_MIN_BYTES_PER_SEC, min(UPSTREAM_PACED_MAX_BYTES_PER_SEC, est))
        return UPSTREAM_PACED_BYTES_PER_SEC

    def _record_stream_failure(video_id: str, exc_or_reason: Exception | str) -> None:
        if isinstance(exc_or_reason, httpx.ConnectError) or (
            isinstance(exc_or_reason, Exception) and is_network_offline_error(exc_or_reason)
        ):
            resolver.mark_offline()
        else:
            resolver.mark_unplayable(video_id, str(exc_or_reason))

    def _schedule_background_import(video_id: str, request: Request) -> None:
        if request.method != "GET":
            return
        settings = settings_store.load()
        if settings.auto_import_collection or settings.auto_import_metadata:
            asyncio.create_task(importer.on_track_played(video_id, record_play=False))

    @app.api_route("/stream/{video_id}", methods=["GET", "HEAD"])
    async def stream_audio(video_id: str, request: Request) -> Response:
        nonlocal last_amarok_stream_vid, last_amarok_stream_at
        req_started_at = time.monotonic()
        prefetch_hold = await _plan_gapless_tail_hold(video_id, request, req_started_at)
        tail_drip_factory = prefetch_hold.drip_tail if prefetch_hold is not None else None
        if request.method == "GET" and _is_amarok_client(request):
            last_amarok_stream_vid = video_id
            last_amarok_stream_at = req_started_at

        # 1. Local-cache-first playback: serve directly from the offline cache folder whenever available.
        # On-the-fly 4-byte MP4 udta/meta -> free masking keeps exact byte offsets/seeking while preventing
        # Amarok's GStreamer MetaStream::Track from resetting HTTP stream duration to 0:00.
        local_path = importer.find_local_file(video_id)
        if local_path is not None:
            log.debug("Serving %s from local offline cache: %s", video_id, local_path)
            return _serve_local_file_with_range(
                local_path,
                request,
                mask_mp4_tags=True,
                cache_header="HIT",
                tail_drip_factory=tail_drip_factory,
                on_stream_start=prefetch_hold.start_watcher if prefetch_hold is not None else None,
                on_stream_close=prefetch_hold.stop_watcher if prefetch_hold is not None else None,
            )

        # 2. Cache MISS: resolve and proxy upstream YouTube audio within a strict startup deadline
        # so Amarok's GStreamer souphttpsrc never hits its 15s timeout and wedges the pipeline.
        start_deadline = time.monotonic() + STREAM_START_DEADLINE_SECONDS
        try:
            stream, total_size, media_type = await _probe_stream_length(
                video_id, deadline=start_deadline
            )
        except StreamResolutionError as exc:
            skip = _amarok_safe_skip_response(video_id, request, str(exc), prefetch_hold=prefetch_hold)
            if skip is not None:
                _record_stream_failure(video_id, exc)
                return skip
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (httpx.HTTPError, asyncio.TimeoutError) as exc:
            skip = _amarok_safe_skip_response(video_id, request, str(exc), prefetch_hold=prefetch_hold)
            if skip is not None:
                _record_stream_failure(video_id, exc)
                return skip
            raise HTTPException(status_code=502, detail=f"Upstream network error: {exc}") from exc

        range_header = request.headers.get("range")

        # Fast path: chunked 512 KiB Range fetching (bypasses YouTube single-stream throttling & pause timeouts!)
        if total_size and total_size > 0:
            parsed = _parse_range_header(range_header, total_size)
            if parsed is None:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{total_size}"})
            req_start, req_end, is_partial = parsed
            expected_len = req_end - req_start + 1

            resp_headers: dict[str, str] = {
                "Accept-Ranges": "bytes",
                "Cache-Control": "no-store",
                "Content-Length": str(expected_len),
                "X-Amarok-YTMusic-Cache": "MISS",
            }
            if is_partial:
                resp_headers["Content-Range"] = f"bytes {req_start}-{req_end}/{total_size}"
            status_code = 206 if is_partial else 200

            if request.method == "HEAD":
                return Response(status_code=status_code, headers=resp_headers, media_type=media_type)

            # Prefetch the very first chunk BEFORE sending 200/206 headers so if the cached URL expired (403)
            # or fails completely we can still refresh cleanly or return a proper HTTP error status!
            first_end = min(req_start + UPSTREAM_RANGE_CHUNK - 1, req_end)
            try:
                first_chunk, chunk_mime = await _fetch_upstream_chunk(
                    video_id, req_start, first_end, deadline=start_deadline
                )
                if chunk_mime:
                    media_type = chunk_mime
            except (StreamResolutionError, httpx.HTTPError, asyncio.TimeoutError) as exc:
                skip = _amarok_safe_skip_response(video_id, request, str(exc), prefetch_hold=prefetch_hold)
                if skip is not None:
                    _record_stream_failure(video_id, exc)
                    return skip
                raise HTTPException(status_code=502, detail=str(exc)) from exc

            # Defer background metadata + offline caching until upstream playback starts cleanly.
            _schedule_background_import(video_id, request)

            hold_tail_len = (
                min(GAPLESS_TAIL_HOLD_BYTES, expected_len // 8)
                if (
                    tail_drip_factory is not None
                    and req_start == 0
                    and req_end == total_size - 1
                    and expected_len >= GAPLESS_MIN_HOLD_FILE_BYTES
                    and GAPLESS_TAIL_HOLD_BYTES > 0
                )
                else 0
            )
            body_end = req_end - hold_tail_len
            pace_bps = _compute_upstream_pace_bps(stream, request, req_start, req_end, total_size)

            async def chunked_body_iter():
                if hold_tail_len > 0 and prefetch_hold is not None:
                    prefetch_hold.start_watcher()
                try:
                    tail_buf = bytearray()
                    body_sent = 0
                    pace_origin: float | None = None

                    async def _emit_chunk(chunk_start: int, data: bytes) -> AsyncIterator[bytes]:
                        nonlocal body_sent, pace_origin
                        if hold_tail_len > 0 and (chunk_start + len(data) - 1) > body_end:
                            body_take = max(0, (body_end + 1) - chunk_start)
                            body_part = data[:body_take]
                            tail_buf.extend(data[body_take:])
                        else:
                            body_part = data

                        if not body_part:
                            return
                        if pace_bps <= 0:
                            body_sent += len(body_part)
                            yield body_part
                            return

                        offset = 0
                        part_len = len(body_part)
                        while offset < part_len:
                            if await request.is_disconnected():
                                return
                            slice_data = body_part[offset : offset + CHUNK_SIZE]
                            offset += len(slice_data)
                            yield slice_data
                            body_sent += len(slice_data)
                            if body_sent > UPSTREAM_INITIAL_BURST_BYTES:
                                if pace_origin is None:
                                    pace_origin = time.monotonic()
                                paced_bytes = body_sent - UPSTREAM_INITIAL_BURST_BYTES
                                sleep_for = (paced_bytes / pace_bps) - (time.monotonic() - pace_origin)
                                if sleep_for > 0.01:
                                    await asyncio.sleep(sleep_for)

                    async for piece in _emit_chunk(req_start, first_chunk):
                        yield piece

                    cursor = req_start + len(first_chunk)
                    completed = True
                    while cursor <= req_end:
                        if await request.is_disconnected():
                            return
                        c_end = min(cursor + UPSTREAM_RANGE_CHUNK - 1, req_end)
                        try:
                            data, _ = await _fetch_upstream_chunk(video_id, cursor, c_end)
                        except (StreamResolutionError, httpx.HTTPError) as exc:
                            log.warning(
                                "Mid-stream chunk %d-%d failed for %s: %s", cursor, c_end, video_id, exc
                            )
                            completed = False
                            break
                        async for piece in _emit_chunk(cursor, data):
                            yield piece
                        cursor += len(data)

                    if not completed and _is_amarok_client(request):
                        mpris.mark_gapless_poisoned(video_id, reason="upstream_chunk_failed")

                    if tail_buf:
                        if await request.is_disconnected():
                            return
                        if completed and tail_drip_factory is not None:
                            async for piece in tail_drip_factory(bytes(tail_buf)):
                                yield piece
                        else:
                            yield bytes(tail_buf)
                finally:
                    if hold_tail_len > 0 and prefetch_hold is not None:
                        prefetch_hold.stop_watcher()

            return StreamingResponse(
                chunked_body_iter(),
                status_code=status_code,
                headers=resp_headers,
                media_type=media_type,
            )

        # Fallback when total content_length is unknown (e.g., live stream)
        assert http_client is not None
        upstream_headers = {
            k: v for k, v in stream.http_headers.items() if k.lower() not in ("host", "accept-encoding")
        }
        if range_header:
            upstream_headers["Range"] = range_header
        try:
            rem = _remaining_budget(start_deadline)
            if rem is not None and rem <= 0.2:
                raise asyncio.TimeoutError(f"Exceeded startup deadline for {video_id}")
            req = http_client.build_request(request.method, stream.url, headers=upstream_headers)
            send_coro = http_client.send(req, stream=True)
            upstream = (
                await asyncio.wait_for(send_coro, timeout=rem)
                if rem is not None
                else await send_coro
            )
        except (httpx.HTTPError, asyncio.TimeoutError) as exc:
            skip = _amarok_safe_skip_response(video_id, request, str(exc), prefetch_hold=prefetch_hold)
            if skip is not None:
                _record_stream_failure(video_id, exc)
                return skip
            raise HTTPException(status_code=502, detail=f"Upstream network error: {exc}") from exc

        fb_headers = {
            "Accept-Ranges": upstream.headers.get("accept-ranges", "bytes"),
            "Cache-Control": "no-store",
            "X-Amarok-YTMusic-Cache": "MISS",
        }
        fb_mime = upstream.headers.get("content-type") or media_type
        if upstream.status_code >= 400:
            st = upstream.status_code
            await upstream.aclose()
            reason = f"Upstream HTTP {st}"
            skip = _amarok_safe_skip_response(video_id, request, reason, prefetch_hold=prefetch_hold)
            if skip is not None:
                _record_stream_failure(video_id, reason)
                return skip
            return Response(status_code=st, headers=fb_headers, media_type=fb_mime)

        if request.method == "HEAD":
            st = upstream.status_code
            await upstream.aclose()
            return Response(status_code=st, headers=fb_headers, media_type=fb_mime)

        _schedule_background_import(video_id, request)

        async def fallback_iter():
            try:
                async for chunk in upstream.aiter_bytes(chunk_size=CHUNK_SIZE):
                    yield chunk
            except (httpx.HTTPError, asyncio.CancelledError):
                pass
            finally:
                await upstream.aclose()

        return StreamingResponse(
            fallback_iter(),
            status_code=upstream.status_code,
            headers=fb_headers,
            media_type=fb_mime,
        )

    return app
