"""Tests for desktop session-expiry notifications and browser auto-open logic."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from amarok_ytmusic.auth import is_session_issue_error
from amarok_ytmusic.notifier import SessionAlertManager


def test_is_session_issue_error_distinguishes_auth_from_offline_and_unavailable() -> None:
    assert is_session_issue_error(KeyError("Unable to find 'header' using path ['actions', 0]")) is True
    assert is_session_issue_error("Sign in to confirm you're not a bot") is True
    assert is_session_issue_error("HTTP 401 Unauthorized") is True

    # Offline / DNS / timeout / video-specific errors must NOT be treated as session expiry
    assert is_session_issue_error("Temporary failure in name resolution") is False
    assert is_session_issue_error("Unable to download webpage: <urlopen error [Errno -3]>") is False
    assert is_session_issue_error("Timed out contacting server") is False
    assert is_session_issue_error("ERROR: [youtube] xyz: This video is unavailable") is False


def test_session_alert_manager_notifies_opens_url_respects_cooldown_and_clears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import amarok_ytmusic.notifier as notifier_mod

    now_val = 1000.0
    monkeypatch.setattr(notifier_mod.time, "monotonic", lambda: now_val)

    notify_mock = MagicMock(return_value=42)
    close_mock = MagicMock()
    open_mock = MagicMock(return_value=True)

    mgr = SessionAlertManager(
        lambda: "http://127.0.0.1:18732/",
        cooldown_seconds=600.0,
        enabled=True,
        notify_fn=notify_mock,
        close_fn=close_mock,
        open_url_fn=open_mock,
    )

    assert mgr.status_dict() == {"active": False, "reason": ""}

    # 1st session issue: sends notification and auto-opens ?session_expired=1
    triggered = mgr.notify_session_issue("Unable to find 'header' ... Get Music Premium")
    assert triggered is True
    assert mgr.status_dict() == {
        "active": True,
        "reason": "Your YouTube Music session has expired or signed out.",
    }
    notify_mock.assert_called_once()
    args, kwargs = notify_mock.call_args
    assert args[0] == "YouTube Music Session Expired"
    assert "http://127.0.0.1:18732/" in args[1]
    assert kwargs["replaces_id"] == 0
    open_mock.assert_called_once_with("http://127.0.0.1:18732/?session_expired=1")

    # 2nd issue within cooldown: keeps state updated without spamming notifications or browser tabs
    now_val += 30.0
    triggered2 = mgr.notify_session_issue("Sign in to confirm you're not a bot")
    assert triggered2 is False
    assert notify_mock.call_count == 1
    assert open_mock.call_count == 1
    assert mgr.status_dict()["active"] is True
    assert "bot check" in mgr.status_dict()["reason"].lower()

    # After cooldown expires: sends updated notification (reusing replaces_id=42) and opens browser
    now_val += 601.0
    triggered3 = mgr.notify_session_issue("Unable to find 'header'")
    assert triggered3 is True
    assert notify_mock.call_count == 2
    assert notify_mock.call_args[1]["replaces_id"] == 42
    assert open_mock.call_count == 2

    # Clearing session issue closes open desktop notification and resets cooldown
    mgr.clear_session_issue()
    assert mgr.status_dict() == {"active": False, "reason": ""}
    close_mock.assert_called_once_with(42)

    assert mgr.open_settings_ui(session_expired=False) == "http://127.0.0.1:18732/"
    assert open_mock.call_args[0][0] == "http://127.0.0.1:18732/"


def test_session_alert_manager_auto_disables_under_pytest() -> None:
    mgr = SessionAlertManager(lambda: "http://127.0.0.1:18732")
    assert mgr.enabled is False
    assert mgr.notify_session_issue("Unable to find 'header'") is False
    assert mgr.status_dict()["active"] is True
    mgr.clear_session_issue()
    assert mgr.status_dict() == {"active": False, "reason": ""}
