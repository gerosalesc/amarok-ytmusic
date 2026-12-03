"""Desktop notification and browser auto-open helper for session issues."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
import webbrowser
from typing import Any, Callable

from jeepney import DBusAddress, new_method_call
from jeepney.io.blocking import open_dbus_connection
from jeepney.wrappers import unwrap_msg

log = logging.getLogger("amarok_ytmusic.notifier")

DEFAULT_ALERT_COOLDOWN_SECONDS = 600.0
NOTIFICATIONS_ADDR = DBusAddress(
    "/org/freedesktop/Notifications",
    bus_name="org.freedesktop.Notifications",
    interface="org.freedesktop.Notifications",
)


def _summarize_session_reason(reason: str) -> str:
    """Convert raw ytmusicapi / yt-dlp exception text into a concise desktop message."""
    raw = " ".join(str(reason or "").split()).strip()
    low = raw.lower()
    if not raw:
        return "Your YouTube Music session has expired or signed out."
    if any(
        marker in low
        for marker in (
            "unable to find 'header'",
            "get music premium",
            "session has expired",
            "logged out",
            "please sign in",
            "401",
            "unauthorized",
        )
    ):
        return "Your YouTube Music session has expired or signed out."
    if any(
        marker in low
        for marker in (
            "sign in to confirm",
            "not a bot",
            "cookies are no longer valid",
            "login required",
        )
    ):
        return "YouTube rejected your browser cookies (sign-in / bot check required)."
    if len(raw) > 160:
        return raw[:157].rstrip() + "..."
    return raw


def _send_desktop_notification(
    title: str,
    body: str,
    replaces_id: int = 0,
    app_icon: str = "amarok",
    expire_timeout_ms: int = 10000,
) -> int:
    """Send a native KDE / FreeDesktop desktop notification via D-Bus with notify-send fallback."""
    try:
        with open_dbus_connection(bus="SESSION") as conn:
            msg = new_method_call(
                NOTIFICATIONS_ADDR,
                "Notify",
                "susssasa{sv}i",
                (
                    "Amarok YouTube Music",
                    max(0, int(replaces_id)),
                    app_icon,
                    title,
                    body,
                    [],
                    {"urgency": ("y", 1), "desktop-entry": ("s", "org.kde.amarok")},
                    int(expire_timeout_ms),
                ),
            )
            reply = conn.send_and_get_reply(msg, timeout=2.0)
            res = unwrap_msg(reply)
            if res:
                return int(res[0])
            return 0
    except Exception as exc:
        log.debug("D-Bus desktop notification failed, trying notify-send fallback: %s", exc)

    notify_bin = shutil.which("notify-send")
    if notify_bin:
        try:
            subprocess.Popen(
                [notify_bin, "-a", "Amarok YouTube Music", "-i", app_icon, title, body],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            log.debug("notify-send launch failed: %s", exc)
    return 0


def _close_desktop_notification(notification_id: int) -> None:
    """Best-effort dismissal of an active FreeDesktop notification."""
    if not notification_id or notification_id <= 0:
        return
    try:
        with open_dbus_connection(bus="SESSION") as conn:
            msg = new_method_call(
                NOTIFICATIONS_ADDR,
                "CloseNotification",
                "u",
                (int(notification_id),),
            )
            reply = conn.send_and_get_reply(msg, timeout=1.5)
            unwrap_msg(reply)
    except Exception:
        pass


def open_browser_url(url: str) -> bool:
    """Open a local Web UI URL in the user's desktop browser."""
    for cmd_args in (
        ("kde-open", url),
        ("xdg-open", url),
        ("kioclient", "exec", url),
    ):
        exe = shutil.which(cmd_args[0])
        if not exe:
            continue
        try:
            subprocess.Popen(
                [exe, *cmd_args[1:]],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        except OSError as exc:
            log.debug("Failed to launch %s: %s", cmd_args[0], exc)

    try:
        return bool(webbrowser.open(url))
    except Exception as exc:
        log.warning("Could not open browser URL %s: %s", url, exc)
        return False


class SessionAlertManager:
    """Coordinates desktop session-expired notifications and browser auto-open with cooldown."""

    def __init__(
        self,
        base_url_getter: Callable[[], str],
        *,
        cooldown_seconds: float = DEFAULT_ALERT_COOLDOWN_SECONDS,
        enabled: bool | None = None,
        notify_fn: Callable[..., int] | None = None,
        close_fn: Callable[[int], None] | None = None,
        open_url_fn: Callable[[str], bool] | None = None,
    ) -> None:
        self._base_url_getter = base_url_getter
        self._cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.enabled = (
            (not bool(os.environ.get("PYTEST_CURRENT_TEST")))
            if enabled is None
            else bool(enabled)
        )
        self._notify_fn = notify_fn or _send_desktop_notification
        self._close_fn = close_fn or _close_desktop_notification
        self._open_url_fn = open_url_fn or open_browser_url

        self._lock = threading.Lock()
        self._active_issue = False
        self._last_reason = ""
        self._last_alert_at = 0.0
        self._last_notification_id = 0

    def _clean_base_url(self) -> str:
        base = str(self._base_url_getter() or "http://127.0.0.1:18732").strip()
        return base.rstrip("/") or "http://127.0.0.1:18732"

    def notify_session_issue(self, reason: str, *, open_browser: bool = True) -> bool:
        """Record an expired-session issue, show a desktop notification, and open the setup UI."""
        summary = _summarize_session_reason(reason)
        with self._lock:
            self._active_issue = True
            self._last_reason = summary
            if not self.enabled:
                return False
            now = time.monotonic()
            if self._last_alert_at > 0.0 and (now - self._last_alert_at) < self._cooldown_seconds:
                return False
            self._last_alert_at = now
            replaces_id = self._last_notification_id

        base = self._clean_base_url()
        url = f"{base}/?session_expired=1"
        body = (
            f"{summary}\nOpening {base}/ so you can re-sync your browser session."
            if open_browser
            else f"{summary}\nOpen {base}/ to re-sync your browser session."
        )
        try:
            nid = int(
                self._notify_fn(
                    "YouTube Music Session Expired",
                    body,
                    replaces_id=replaces_id,
                )
                or 0
            )
        except Exception as exc:
            log.debug("Notification callback raised: %s", exc)
            nid = 0

        if nid > 0:
            with self._lock:
                if self._active_issue:
                    self._last_notification_id = nid

        if open_browser:
            try:
                self._open_url_fn(url)
            except Exception as exc:
                log.debug("Open-browser callback raised: %s", exc)
        return True

    def clear_session_issue(self) -> None:
        """Clear any active session-expired alert and close the open desktop notification."""
        with self._lock:
            self._active_issue = False
            self._last_reason = ""
            self._last_alert_at = 0.0
            old_id = self._last_notification_id
            self._last_notification_id = 0
        if self.enabled and old_id > 0:
            try:
                self._close_fn(old_id)
            except Exception:
                pass

    def open_settings_ui(self, *, session_expired: bool = False) -> str:
        """Open the Amarok YouTube Music Web UI in the user's browser and return the URL."""
        base = self._clean_base_url()
        url = f"{base}/?session_expired=1" if session_expired else f"{base}/"
        if self.enabled:
            try:
                self._open_url_fn(url)
            except Exception as exc:
                log.debug("Open-settings callback raised: %s", exc)
        return url

    def status_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active": self._active_issue,
                "reason": self._last_reason,
            }
