from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from src.codex_service import CodexJobManager
from src.mailbox_store import MailboxStore


def test_session_invalid_409_schedules_fresh_login_with_hero(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "SMS_PROVIDER=getatext",
                "GETATEXT_API_KEY=gt-key",
                "HERO_SMS_API_KEY=hero-key",
                "SMS_FALLBACK_HERO_ON_409=1",
                "SMS_FALLBACK_HERO_COUNTRY=54",
                "SMS_FALLBACK_HERO_MAX_PRICE=0.13",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    settings = SimpleNamespace(project_root=tmp_path, data_dir=data_dir, log_dir=log_dir)
    store = MailboxStore(data_dir)
    store.import_text("password_totp", "alice@example.com----pass123----JBSWY3DPEHPK3PXP")
    mgr = CodexJobManager(settings, store)

    job = {
        "id": "job-1",
        "email": "alice@example.com",
        "attempt": 1,
        "max_attempts": 1,
        "reauth": False,
        "stop_requested": False,
    }
    pipeline = {"id": "pipe-1", "retry_backoff_seconds": 10, "stop_requested": False}

    # First attempt fails with session_invalid (409) -> should schedule fresh login with force_sms_provider="hero"
    mgr._handle_result_locked(
        job,
        {
            "error_type": "SmartSmsStop",
            "error": "[smart_sms:session_invalid] 登录会话已失效：需人工登录该账号完成手机验证后重跑",
        },
        pipeline,
    )
    assert job["status"] == "retry_wait"
    assert job["force_sms_provider"] == "hero"
    assert job["max_attempts"] == 2

    # Second attempt (already using hero) fails again with session_invalid -> should stop permanently
    job["attempt"] = 2
    mgr._handle_result_locked(
        job,
        {
            "error_type": "SmartSmsStop",
            "error": "[smart_sms:session_invalid] 登录会话已失效：需人工登录该账号完成手机验证后重跑",
        },
        pipeline,
    )
    assert job["status"] == "failed"
    assert job["retryable"] is False


def test_session_invalid_409_degrades_to_cloak_and_hero(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "CODEX_OAUTH_DRIVER=protocol",
                "SMS_PROVIDER=getatext",
                "GETATEXT_API_KEY=gt-key",
                "HERO_SMS_API_KEY=hero-key",
                "CLOAK_LICENSE_KEY=cb_test_key",
                "AUTO_CLOAK_FALLBACK_ON_409=1",
                "SMS_FALLBACK_HERO_COUNTRY=54",
                "SMS_FALLBACK_HERO_MAX_PRICE=0.13",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    settings = SimpleNamespace(project_root=tmp_path, data_dir=data_dir, log_dir=log_dir)
    store = MailboxStore(data_dir)
    store.import_text("password_totp", "bob@example.com----pass123----JBSWY3DPEHPK3PXP")
    mgr = CodexJobManager(settings, store)

    job = {
        "id": "job-2",
        "email": "bob@example.com",
        "attempt": 1,
        "max_attempts": 1,
        "reauth": False,
        "stop_requested": False,
    }
    pipeline = {"id": "pipe-2", "retry_backoff_seconds": 10, "stop_requested": False}

    mgr._handle_result_locked(
        job,
        {
            "error_type": "SmartSmsStop",
            "error": "[smart_sms:session_invalid] 登录会话已失效：需人工登录该账号完成手机验证后重跑",
        },
        pipeline,
    )
    assert job["status"] == "retry_wait"
    assert job["force_driver"] == "cloak"
    assert job["force_sms_provider"] == "hero"
    assert job["max_attempts"] == 2

    # If cloak also fails with session_invalid, stop permanently
    job["attempt"] = 2
    mgr._handle_result_locked(
        job,
        {
            "error_type": "SmartSmsStop",
            "error": "[smart_sms:session_invalid] 登录会话已失效：需人工登录该账号完成手机验证后重跑",
        },
        pipeline,
    )
    assert job["status"] == "failed"
    assert job["retryable"] is False
