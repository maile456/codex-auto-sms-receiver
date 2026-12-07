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


def test_getatext_no_numbers_reports_getatext_label_when_fallback_disabled(monkeypatch) -> None:
    import logging
    import pytest
    from manager import sms_runtime_overlay as overlay

    monkeypatch.setenv("SMS_FALLBACK_HERO_ON_NO_NUMBERS", "0")
    monkeypatch.setenv("HERO_SMS_API_KEY", "")

    class SmsProviderError(RuntimeError):
        pass

    class SmsNoNumbersError(SmsProviderError):
        pass

    class SmsNoBalanceError(SmsProviderError):
        pass

    class SmsCodeTimeout(SmsProviderError):
        pass

    class FakeHttp:
        def close(self) -> None:
            pass

    class FakeGetatextProvider:
        pass

    FakeGetatextProvider.SmsProviderError = SmsProviderError
    FakeGetatextProvider.SmsNoNumbersError = SmsNoNumbersError
    FakeGetatextProvider.SmsNoBalanceError = SmsNoBalanceError
    FakeGetatextProvider.SmsCodeTimeout = SmsCodeTimeout
    FakeGetatextProvider._http = staticmethod(lambda: FakeHttp())
    FakeGetatextProvider.acquire_number = staticmethod(
        lambda http: (_ for _ in ()).throw(SmsNoNumbersError("Getatext 暂无可用号码：Service is out of stock"))
    )
    FakeGetatextProvider.cancel = staticmethod(lambda aid, http: None)

    fake_module = SimpleNamespace(
        sms_provider=FakeGetatextProvider,
        _cfg=SimpleNamespace(SMS_MAX_RETRIES=1),
        _sms_provider_name=lambda: "getatext",
        logger=logging.getLogger("test_getatext_label"),
    )

    with pytest.raises(overlay.SmartSmsStop) as exc_info:
        overlay._managed_phone_verification(fake_module, SimpleNamespace())

    assert exc_info.value.code == "sms_no_numbers"
    assert "Getatext 无可用号码" in str(exc_info.value)
    assert "HeroSMS" not in str(exc_info.value)


def test_getatext_no_numbers_auto_fallbacks_to_hero_seamlessly(monkeypatch) -> None:
    import logging
    from manager import sms_runtime_overlay as overlay

    monkeypatch.setenv("SMS_FALLBACK_HERO_ON_NO_NUMBERS", "1")
    monkeypatch.setenv("HERO_SMS_API_KEY", "hero-test-key")
    monkeypatch.setenv("HERO_SMS_COUNTRIES", "54,33")
    monkeypatch.setenv("HERO_SMS_MAX_PRICE", "0.13")

    class SmsProviderError(RuntimeError):
        pass

    class SmsNoNumbersError(SmsProviderError):
        pass

    class SmsNoBalanceError(SmsProviderError):
        pass

    class SmsCodeTimeout(SmsProviderError):
        pass

    class FakeHttp:
        def close(self) -> None:
            pass

    class FakeGetatextProvider:
        pass

    FakeGetatextProvider.SmsProviderError = SmsProviderError
    FakeGetatextProvider.SmsNoNumbersError = SmsNoNumbersError
    FakeGetatextProvider.SmsNoBalanceError = SmsNoBalanceError
    FakeGetatextProvider.SmsCodeTimeout = SmsCodeTimeout
    FakeGetatextProvider._http = staticmethod(lambda: FakeHttp())
    FakeGetatextProvider.acquire_number = staticmethod(
        lambda http: (_ for _ in ()).throw(SmsNoNumbersError("Service is out of stock"))
    )
    FakeGetatextProvider.cancel = staticmethod(lambda aid, http: None)

    hero_calls: list[str] = []

    class FakeHeroFallback:
        def __init__(self, base_provider, *, api_key, country, max_price, logger, countries=None, country_max_prices=None):
            hero_calls.append(f"init:{','.join(countries or [country])}:{max_price}")

        def acquire_number(self, http):
            hero_calls.append("acquire")
            return "hero-act-1", "5491112345678"

        def set_status(self, aid, status, http=None):
            hero_calls.append(f"status:{aid}:{status}")

        def wait_for_sms_code(self, aid, http):
            hero_calls.append(f"wait:{aid}")
            return "654321"

        def complete(self, aid, http):
            hero_calls.append(f"complete:{aid}")

        def cancel(self, aid, http):
            hero_calls.append(f"cancel:{aid}")

    monkeypatch.setattr(overlay, "_HeroFallbackProvider", FakeHeroFallback)

    class FakeResp:
        def __init__(self, status_code=200, payload=None):
            self.status_code = status_code
            self._payload = payload or {"ok": True}
            self.text = "{}"

        def json(self):
            return self._payload

    fake_module = SimpleNamespace(
        sms_provider=FakeGetatextProvider,
        _cfg=SimpleNamespace(SMS_MAX_RETRIES=1),
        _sms_provider_name=lambda: "getatext",
        logger=logging.getLogger("test_getatext_fallback"),
        _post_json=lambda session, url, payload, referer="": FakeResp(200, {"verified": True}),
        _response_text=lambda resp: resp.text,
        _phone_failure_reason=lambda text, status: "",
        _response_json=lambda resp: resp.json(),
    )

    result = overlay._managed_phone_verification(fake_module, SimpleNamespace())
    assert result == {"verified": True}
    assert hero_calls == [
        "init:54,33:0.13",
        "acquire",
        "status:hero-act-1:1",
        "wait:hero-act-1",
        "complete:hero-act-1",
    ]
