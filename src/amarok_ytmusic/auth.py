"""Web authentication manager for YouTube Music (Browser cookie sync, headers, and OAuth)."""

from __future__ import annotations

import http.cookiejar
import json
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ytmusicapi import OAuthCredentials, YTMusic
from ytmusicapi.auth.browser import setup_browser
from ytmusicapi.helpers import get_authorization, initialize_headers

from .config import AppSettings, SettingsStore

YTMUSIC_ORIGIN = "https://music.youtube.com"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)


@dataclass
class DetectedBrowser:
    id: str
    label: str
    available: bool
    profile_hint: str = ""


class AuthError(RuntimeError):
    """Raised when YouTube Music authentication fails."""


_TRANSIENT_NETWORK_MARKERS = (
    "getaddrinfo failed",
    "temporary failure in name resolution",
    "name or service not known",
    "network is unreachable",
    "failed to resolve",
    "no route to host",
    "connection refused",
    "failed to establish a new connection",
    "timed out",
    "timeout",
    "connection reset",
    "connection aborted",
    "remote end closed",
    "unable to download webpage",
    "urlopen error",
    "ssl:",
    "proxyerror",
)

_SESSION_EXPIRED_MARKERS = (
    "unable to find 'header'",
    "get music premium",
    "session has expired",
    "logged out",
    "login required",
    "sign in to confirm",
    "not a bot",
    "cookies are no longer valid",
    "401",
    "unauthorized",
    "please sign in",
)


def is_session_issue_error(exc_or_msg: Exception | str) -> bool:
    """Return True when an error indicates expired/logged-out YouTube Music auth rather than network failure."""
    msg = str(exc_or_msg or "").lower()
    if not msg:
        return False
    if any(marker in msg for marker in _TRANSIENT_NETWORK_MARKERS):
        return False
    return any(marker in msg for marker in _SESSION_EXPIRED_MARKERS)


def detect_browsers() -> list[DetectedBrowser]:
    """Detect locally installed Linux browsers that yt-dlp can read cookies from."""
    home = Path.home()
    candidates = [
        (
            "chrome",
            "Google Chrome",
            ["google-chrome", "google-chrome-stable"],
            [
                home / ".config/google-chrome",
                home / ".var/app/com.google.Chrome/config/google-chrome",
            ],
        ),
        (
            "chromium",
            "Chromium",
            ["chromium", "chromium-browser"],
            [
                home / ".config/chromium",
                home / ".var/app/org.chromium.Chromium/config/chromium",
                home / "snap/chromium/common/chromium",
            ],
        ),
        (
            "firefox",
            "Firefox",
            ["firefox"],
            [
                home / ".config/mozilla/firefox",
                home / ".mozilla/firefox",
                home / ".var/app/org.mozilla.firefox/.mozilla/firefox",
                home / ".var/app/org.mozilla.firefox/config/mozilla/firefox",
                home / "snap/firefox/common/.mozilla/firefox",
            ],
        ),
        (
            "brave",
            "Brave",
            ["brave-browser", "brave"],
            [
                home / ".config/BraveSoftware/Brave-Browser",
                home / ".var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser",
            ],
        ),
        (
            "vivaldi",
            "Vivaldi",
            ["vivaldi", "vivaldi-stable"],
            [
                home / ".config/vivaldi",
                home / ".var/app/com.vivaldi.Vivaldi/config/vivaldi",
            ],
        ),
        (
            "edge",
            "Microsoft Edge",
            ["microsoft-edge", "microsoft-edge-stable"],
            [
                home / ".config/microsoft-edge",
                home / ".var/app/com.microsoft.Edge/config/microsoft-edge",
            ],
        ),
        (
            "opera",
            "Opera",
            ["opera"],
            [
                home / ".config/opera",
                home / ".var/app/com.opera.Opera/config/opera",
            ],
        ),
    ]
    found: list[DetectedBrowser] = []
    for bid, label, bins, dirs in candidates:
        existing_dir = next((str(d) for d in dirs if d.exists()), "")
        has_bin = any(shutil.which(b) is not None for b in bins)
        if existing_dir or has_bin:
            found.append(DetectedBrowser(id=bid, label=label, available=bool(existing_dir), profile_hint=existing_dir))
    return found


def detect_browser_from_user_agent(user_agent: str, sec_ch_ua: str = "") -> str:
    """Identify which supported browser opened the Web UI using Client Hints and User-Agent."""
    ch = (sec_ch_ua or "").lower()
    if ch:
        for marker, browser_id in (
            ("brave", "brave"),
            ("microsoft edge", "edge"),
            ("vivaldi", "vivaldi"),
            ("opera", "opera"),
            ("google chrome", "chrome"),
            ("chromium", "chromium"),
        ):
            if marker in ch:
                return browser_id

    ua = (user_agent or "").lower()
    if not ua:
        return ""
    for markers, browser_id in (
        (("firefox/", "fxios/"), "firefox"),
        (("edg/", "edga/", "edgios/"), "edge"),
        (("vivaldi/",), "vivaldi"),
        (("opr/", "opera/"), "opera"),
        (("brave",), "brave"),
        (("chromium/",), "chromium"),
        (("chrome/", "crios/"), "chrome"),
    ):
        if any(m in ua for m in markers):
            return browser_id
    return ""


def _is_cookie_expired(cookie: http.cookiejar.Cookie, now: float | None = None) -> bool:
    """Return True if cookie has a positive expiration timestamp in the past."""
    if cookie.expires is None or cookie.expires <= 0:
        return False
    ref = time.time() if now is None else now
    return cookie.expires <= ref


def _is_ephemeral_youtube_cookie(name: str) -> bool:
    """Return True for short-lived YouTube ST-* telemetry/state cookies that bloat headers."""
    return not name or name.startswith("ST-")


def _sanitize_cookie_header(cookie_header: str) -> str:
    """Strip ephemeral ST-* entries and empty segments from a raw Cookie header string."""
    kept: list[str] = []
    for part in cookie_header.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if _is_ephemeral_youtube_cookie(name):
            continue
        kept.append(f"{name}={value.strip()}")
    return "; ".join(kept)


def cookies_to_netscape(cookies: list[http.cookiejar.Cookie]) -> str:
    """Serialize Cookie objects to a Netscape cookies.txt string for yt-dlp."""
    lines = ["# Netscape HTTP Cookie File", "# Generated by amarok-ytmusic", ""]
    for c in cookies:
        domain = c.domain or ".youtube.com"
        include_subdomains = "TRUE" if domain.startswith(".") else "FALSE"
        path = c.path or "/"
        secure = "TRUE" if c.secure else "FALSE"
        expires = str(int(c.expires)) if c.expires else "0"
        name = c.name
        value = c.value or ""
        lines.append("\t".join([domain, include_subdomains, path, secure, expires, name, value]))
    return "\n".join(lines) + "\n"


def raw_cookie_header_to_netscape(cookie_header: str) -> str:
    """Convert a raw Cookie HTTP header string into a minimal Netscape cookies.txt for yt-dlp."""
    lines = ["# Netscape HTTP Cookie File", "# Generated by amarok-ytmusic", ""]
    far_future = str(int(time.time()) + 365 * 86400)
    for part in cookie_header.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if _is_ephemeral_youtube_cookie(name):
            continue
        secure = "TRUE" if name.startswith("__Secure-") or name.startswith("__Host-") else "FALSE"
        domain = "music.youtube.com" if name.startswith("__Host-") else ".youtube.com"
        include_subdomains = "FALSE" if name.startswith("__Host-") else "TRUE"
        lines.append("\t".join([domain, include_subdomains, "/", secure, far_future, name, value]))
    return "\n".join(lines) + "\n"


def build_browser_headers_from_cookies(
    cookie_map: dict[str, str],
    authuser: str = "0",
    user_agent: str = DEFAULT_USER_AGENT,
) -> dict[str, str]:
    """Construct a ytmusicapi-compatible browser.json header dict from YouTube cookies."""
    filtered_map = {k: v for k, v in cookie_map.items() if not _is_ephemeral_youtube_cookie(k)}
    sapisid = filtered_map.get("__Secure-3PAPISID") or filtered_map.get("SAPISID")
    if not sapisid:
        raise AuthError(
            "No YouTube Music session cookie (__Secure-3PAPISID / SAPISID) found. "
            "Please open https://music.youtube.com in your browser, sign in, and try again."
        )

    # ytmusicapi.helpers.sapisid_from_cookie specifically looks up __Secure-3PAPISID
    normalized_cookies = dict(filtered_map)
    if "__Secure-3PAPISID" not in normalized_cookies:
        normalized_cookies["__Secure-3PAPISID"] = sapisid

    cookie_header = "; ".join(f"{k}={v}" for k, v in normalized_cookies.items())
    auth_header = get_authorization(f"{sapisid} {YTMUSIC_ORIGIN}")

    headers: dict[str, str] = {
        "user-agent": user_agent,
        "accept": "*/*",
        "accept-language": "en-US,en;q=0.9",
        "content-type": "application/json",
        "origin": YTMUSIC_ORIGIN,
        "x-origin": YTMUSIC_ORIGIN,
        "x-goog-authuser": str(authuser),
        "cookie": cookie_header,
        "authorization": auth_header,
    }
    headers.update(initialize_headers())
    return headers


def _write_secret_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


class AuthManager:
    """Manages YouTube Music authentication state, browser cookie sync, headers, and OAuth."""

    def __init__(self, store: SettingsStore | None = None) -> None:
        self.store = store or SettingsStore()
        self._pending_oauth: dict[str, Any] | None = None

    def get_settings(self) -> AppSettings:
        return self.store.load()

    def is_authenticated(self) -> bool:
        settings = self.store.load()
        if settings.auth_mode == "browser" and self.store.browser_auth_path.exists():
            return True
        if settings.auth_mode == "oauth" and self.store.oauth_auth_path.exists():
            return True
        return False

    def _self_heal_browser_auth(self) -> None:
        """Strip bloated ST-* cookies from an existing browser.json file in place."""
        try:
            data = json.loads(self.store.browser_auth_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        cookie_key = "cookie" if "cookie" in data else ("Cookie" if "Cookie" in data else "")
        if not cookie_key or not isinstance(data.get(cookie_key), str):
            return
        raw_cookie = data[cookie_key]
        sanitized = _sanitize_cookie_header(raw_cookie)
        if sanitized != raw_cookie:
            data[cookie_key] = sanitized
            _write_secret_file(self.store.browser_auth_path, json.dumps(data, indent=2))

    def create_ytmusic(self) -> YTMusic:
        """Create a YTMusic instance using the configured auth (or anonymous fallback)."""
        settings = self.store.load()
        if settings.auth_mode == "browser" and self.store.browser_auth_path.exists():
            self._self_heal_browser_auth()
            return YTMusic(str(self.store.browser_auth_path))
        if (
            settings.auth_mode == "oauth"
            and self.store.oauth_auth_path.exists()
            and settings.oauth_client_id
            and settings.oauth_client_secret
        ):
            creds = OAuthCredentials(
                client_id=settings.oauth_client_id,
                client_secret=settings.oauth_client_secret,
            )
            return YTMusic(str(self.store.oauth_auth_path), oauth_credentials=creds)
        return YTMusic()

    @staticmethod
    def _verify_ytmusic(yt: YTMusic, *, saved: bool = True) -> dict[str, Any]:
        """Call get_account_info() on a YTMusic instance and normalize AuthError reporting."""
        try:
            info = yt.get_account_info()
            return {
                "authenticated": True,
                "accountName": info.get("accountName", "YouTube Music User"),
                "channelHandle": info.get("channelHandle", ""),
                "accountPhotoUrl": info.get("accountPhotoUrl", ""),
            }
        except Exception as exc:
            if is_session_issue_error(exc):
                raise AuthError(
                    "Your YouTube Music session has expired or signed out. "
                    "Click Re-sync / Connect Browser Session below to sign in again."
                ) from exc
            label = "Saved credentials" if saved else "Browser credentials"
            raise AuthError(f"{label} could not be verified: {exc}") from exc

    def verify_account(self) -> dict[str, Any]:
        """Verify stored credentials against YouTube Music and return account metadata."""
        if not self.is_authenticated():
            return {"authenticated": False}
        return self._verify_ytmusic(self.create_ytmusic(), saved=True)

    def authenticate_from_browser(
        self,
        browser_name: str,
        profile: str | None = None,
        keyring: str | None = None,
        authuser: str = "0",
    ) -> dict[str, Any]:
        """Extract YouTube Music cookies directly from a local browser, verify, and save credentials."""
        import yt_dlp.cookies

        browser_key = browser_name.strip().lower()
        if browser_key not in yt_dlp.cookies.SUPPORTED_BROWSERS:
            raise AuthError(f"Unsupported browser: {browser_name}")

        jar = self._extract_browser_jar(browser_key, profile=profile, keyring=keyring)

        now = time.time()
        yt_cookies: list[http.cookiejar.Cookie] = []
        cookie_map: dict[str, str] = {}
        # Prefer music.youtube.com cookies over generic .youtube.com duplicates
        for c in jar:
            domain = (c.domain or "").lower()
            if domain == "youtube.com" or domain.endswith(".youtube.com"):
                if _is_cookie_expired(c, now) or _is_ephemeral_youtube_cookie(c.name):
                    continue
                yt_cookies.append(c)
                if c.name not in cookie_map or "music.youtube.com" in domain:
                    cookie_map[c.name] = c.value or ""

        if not yt_cookies:
            raise AuthError(
                f"No active youtube.com cookies found in {browser_name}. "
                "Open https://music.youtube.com in that browser, sign in, and click Connect again."
            )

        headers = build_browser_headers_from_cookies(cookie_map, authuser=authuser)
        info = self._verify_ytmusic(YTMusic(auth=json.dumps(headers)), saved=False)

        _write_secret_file(self.store.browser_auth_path, json.dumps(headers, indent=2))
        _write_secret_file(self.store.cookies_txt_path, cookies_to_netscape(yt_cookies))

        settings = self.store.load()
        settings.auth_mode = "browser"
        settings.browser_source = browser_key
        settings.authuser = str(authuser)
        self.store.save(settings)

        return info

    @staticmethod
    def _extract_browser_jar(
        browser_key: str,
        profile: str | None = None,
        keyring: str | None = None,
    ) -> http.cookiejar.CookieJar:
        import yt_dlp.cookies

        if keyring:
            return yt_dlp.cookies.extract_cookies_from_browser(
                browser_key, profile=profile or None, keyring=keyring.upper()
            )

        # On KDE / Linux Mint, Chromium-based browsers may use KWallet, GNOME Keyring, or basictext.
        last_err: Exception | None = None
        if browser_key == "firefox":
            try:
                return yt_dlp.cookies.extract_cookies_from_browser(browser_key, profile=profile or None)
            except Exception as exc:
                raise AuthError(f"Could not read Firefox cookies: {exc}") from exc

        now = time.time()
        for kr in (None, "KWALLET5", "KWALLET6", "GNOMEKEYRING", "BASICTEXT"):
            try:
                jar = yt_dlp.cookies.extract_cookies_from_browser(
                    browser_key, profile=profile or None, keyring=kr
                )
                # Verify we actually decrypted non-empty, active cookie values
                has_yt = any(
                    (c.domain or "").lower().endswith("youtube.com")
                    and (c.value or "")
                    and not _is_cookie_expired(c, now)
                    and not _is_ephemeral_youtube_cookie(c.name)
                    for c in jar
                )
                if has_yt:
                    return jar
            except Exception as exc:
                last_err = exc
                continue

        if last_err:
            raise AuthError(
                f"Could not extract cookies from {browser_key} ({last_err}). "
                "You can use the 'Paste Request Headers' tab as an instant fallback."
            ) from last_err
        raise AuthError(
            f"No decrypted YouTube cookies found in {browser_key}. "
            "Make sure you are signed in to https://music.youtube.com, or use 'Paste Request Headers'."
        )

    def authenticate_from_raw_headers(self, raw_headers: str) -> dict[str, Any]:
        """Parse pasted DevTools request headers, verify, and save credentials."""
        if not raw_headers or not raw_headers.strip():
            raise AuthError("Please paste the request headers copied from music.youtube.com.")

        try:
            parsed_json = setup_browser(headers_raw=raw_headers)
            headers = json.loads(parsed_json)
        except Exception as exc:
            raise AuthError(f"Could not parse headers: {exc}") from exc

        cookie_key = "cookie" if "cookie" in headers else ("Cookie" if "Cookie" in headers else "cookie")
        cookie_str = _sanitize_cookie_header(headers.get(cookie_key) or "")
        if not cookie_str:
            raise AuthError("Missing 'Cookie' header. Copy the Request Headers from a /browse request on music.youtube.com.")
        headers[cookie_key] = cookie_str

        # Ensure authorization header is present so ytmusicapi.is_browser() passes
        if "authorization" not in {k.lower() for k in headers}:
            cookie_map: dict[str, str] = {}
            for part in cookie_str.split(";"):
                if "=" in part:
                    k, v = part.strip().split("=", 1)
                    cookie_map[k.strip()] = v.strip()
            sapisid = cookie_map.get("__Secure-3PAPISID") or cookie_map.get("SAPISID")
            if not sapisid:
                raise AuthError("Cookie header does not contain __Secure-3PAPISID or SAPISID. Make sure you are signed in.")
            headers["authorization"] = get_authorization(f"{sapisid} {YTMUSIC_ORIGIN}")

        info = self._verify_ytmusic(YTMusic(auth=json.dumps(headers)), saved=False)

        _write_secret_file(self.store.browser_auth_path, json.dumps(headers, indent=2))
        _write_secret_file(self.store.cookies_txt_path, raw_cookie_header_to_netscape(cookie_str))

        settings = self.store.load()
        settings.auth_mode = "browser"
        settings.browser_source = "headers"
        self.store.save(settings)

        return info

    def start_oauth_device_flow(self, client_id: str, client_secret: str) -> dict[str, Any]:
        """Start Google OAuth TV device-code flow (requires user's Google Cloud TV client credentials)."""
        cid = client_id.strip()
        csec = client_secret.strip()
        if not cid or not csec:
            raise AuthError("Both Google Cloud OAuth Client ID and Client Secret are required.")
        try:
            creds = OAuthCredentials(client_id=cid, client_secret=csec)
            code_resp = creds.get_code()
        except Exception as exc:
            raise AuthError(f"Failed to start Google OAuth device flow: {exc}") from exc

        self._pending_oauth = {
            "client_id": cid,
            "client_secret": csec,
            "device_code": code_resp["device_code"],
            "expires_at": time.time() + int(code_resp.get("expires_in", 1800)),
        }
        return {
            "verification_url": code_resp.get("verification_url", "https://www.google.com/device"),
            "user_code": code_resp["user_code"],
            "expires_in": code_resp.get("expires_in", 1800),
            "interval": code_resp.get("interval", 5),
        }

    def complete_oauth_device_flow(self) -> dict[str, Any]:
        """Exchange the authorized OAuth device code for refresh/access tokens."""
        if not self._pending_oauth:
            raise AuthError("No active OAuth sign-in flow. Start a new device code first.")
        if time.time() > self._pending_oauth["expires_at"]:
            self._pending_oauth = None
            raise AuthError("OAuth device code expired. Please start again.")

        cid = self._pending_oauth["client_id"]
        csec = self._pending_oauth["client_secret"]
        device_code = self._pending_oauth["device_code"]

        try:
            creds = OAuthCredentials(client_id=cid, client_secret=csec)
            raw_token = creds.token_from_code(device_code)
            if "access_token" not in raw_token:
                raise AuthError(
                    raw_token.get("error_description")
                    or raw_token.get("error")
                    or "Authorization is still pending. Complete sign-in in your browser first."
                )
            token_data = dict(raw_token)
            token_data["expires_at"] = int(time.time()) + int(token_data.get("expires_in", 3600))
        except AuthError:
            raise
        except Exception as exc:
            raise AuthError(f"OAuth token exchange failed: {exc}") from exc

        _write_secret_file(self.store.oauth_auth_path, json.dumps(token_data, indent=2))
        settings = self.store.load()
        settings.auth_mode = "oauth"
        settings.browser_source = "oauth"
        settings.oauth_client_id = cid
        settings.oauth_client_secret = csec
        self.store.save(settings)
        self._pending_oauth = None
        return self.verify_account()

    def logout(self) -> None:
        """Remove stored credentials and reset auth state."""
        for p in (self.store.browser_auth_path, self.store.oauth_auth_path, self.store.cookies_txt_path):
            if p.exists():
                p.unlink()
        settings = self.store.load()
        settings.auth_mode = "none"
        settings.browser_source = ""
        self.store.save(settings)
        self._pending_oauth = None
