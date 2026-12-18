"""Unit tests for HeroSMS smart scoring/tier stepping, phone pre-validation,
dual-provider failover + webhook alerts, and proxy-chain EWMA failover.
"""
from __future__ import annotations

import json
import os
import sys
import types
from decimal import Decimal
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.hero_sms import (
    HeroSmsAdapter,
    HeroSmsError,
    HeroSmsNoBalanceError,
    HeroSmsNoNumbersError,
    _RuntimeSmsCoordinator,
    validate_e164_phone,
)
from src.notifier import _build_payload, alert_config_snapshot, send_webhook_alert
from src.proxy_chain import (
    _HOP_COOLDOWN_UNTIL,
    _HOP_HEALTH,
    _mark_hop_failed,
    _mark_hop_ok,
    _sort_hops_by_health,
)


class _DummyLogger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def info(self, msg: str, *args) -> None:
        self.messages.append(msg % args if args else msg)

    def warning(self, msg: str, *args) -> None:
        self.messages.append(msg % args if args else msg)


def _dummy_sms_module() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        SmsProviderError=HeroSmsError,
        SmsNoNumbersError=HeroSmsNoNumbersError,
        SmsNoBalanceError=HeroSmsNoBalanceError,
        _ACQUIRED_AT={},
        _MIN_CANCEL_DELAY=0,
        logger=_DummyLogger(),
        _http=lambda: mock.MagicMock(),
    )


def test_validate_e164_phone_rejects_overlong_and_malformed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SMS_MAX_PHONE_DIGITS", "13")
    assert validate_e164_phone("40721123456")[0] is True  # 11 digits Romania
    assert validate_e164_phone("12025550123")[0] is True  # 11 digits US
    ok, reason = validate_e164_phone("62812345678901")  # 14 digits Indonesia
    assert ok is False
    assert "超长" in reason
    assert validate_e164_phone("12345")[0] is False
    assert validate_e164_phone("11111111111")[0] is False


def test_hero_smart_ranking_and_zero_rate_auto_cooldown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cooldown_file = tmp_path / "hero-country-cooldown.json"
    monkeypatch.setenv("HERO_SMS_COOLDOWN_FILE", str(cooldown_file))
    monkeypatch.setenv("HERO_SMS_COUNTRIES", "56,32,43")
    monkeypatch.setenv("HERO_SMS_SMART_RANK", "1")

    mod = _dummy_sms_module()
    adapter = HeroSmsAdapter("test-key")
    coord = _RuntimeSmsCoordinator(mod, adapter, {})

    # Record 5 failures and 0 successes for country 56 -> should trigger 60m cooldown
    for _ in range(5):
        coord._record_country_outcome("56", ok=False)
    # Record 3 successes for country 43 -> should outrank untested 32
    for _ in range(3):
        coord._record_country_outcome("43", ok=True)

    saved = json.loads(cooldown_file.read_text(encoding="utf-8"))
    assert saved["56"]["fail_count"] == 5
    assert saved["56"]["until"] > 0
    assert coord._country_score(saved["43"]) > coord._country_score(saved.get("32"))
    assert coord._country_score(saved["32"] if "32" in saved else None) > coord._country_score(saved["56"])


def test_hero_phone_prevalidation_rejects_and_moves_to_next_country(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cooldown_file = tmp_path / "hero-country-cooldown.json"
    monkeypatch.setenv("HERO_SMS_COOLDOWN_FILE", str(cooldown_file))
    monkeypatch.setenv("HERO_SMS_COUNTRIES", "6,32")
    monkeypatch.setenv("HERO_SMS_MAX_PRICE", "0.25")
    monkeypatch.setenv("SMS_MAX_PHONE_DIGITS", "13")
    monkeypatch.setenv("HERO_SMS_SMART_RANK", "0")

    mod = _dummy_sms_module()
    adapter = HeroSmsAdapter("test-key")
    coord = _RuntimeSmsCoordinator(mod, adapter, {})

    cancelled: list[str] = []
    coord.cancel = lambda aid, **kw: cancelled.append(str(aid))  # type: ignore[method-assign]
    coord._hero_price_candidates = lambda http, cid: ([Decimal("0.15")], True)  # type: ignore[method-assign]

    def fake_request(http, params):
        if params.get("country") == "6":
            return "ACCESS_NUMBER:bad-1:62812345678901"  # 14 digits -> reject
        return "ACCESS_NUMBER:good-2:40721123456"  # 11 digits -> accept

    adapter.request = fake_request  # type: ignore[method-assign]
    aid, phone, route = coord.acquire_hero(mock.MagicMock())
    assert aid == "good-2"
    assert phone == "40721123456"
    assert route.country == "32"
    assert cancelled == ["bad-1"]


def test_hero_tier_step_up_on_stale_cheap_tier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cooldown_file = tmp_path / "hero-country-cooldown.json"
    monkeypatch.setenv("HERO_SMS_COOLDOWN_FILE", str(cooldown_file))
    monkeypatch.setenv("HERO_SMS_COUNTRIES", "54")
    monkeypatch.setenv("HERO_SMS_MAX_PRICE", "0.25")
    monkeypatch.setenv("HERO_SMS_TIER_STEP_UP", "1")
    monkeypatch.delenv("HERO_SMS_MIN_PRICE", raising=False)

    mod = _dummy_sms_module()
    adapter = HeroSmsAdapter("test-key")
    coord = _RuntimeSmsCoordinator(mod, adapter, {})
    coord._hero_price_candidates = lambda http, cid: ([Decimal("0.10")], True)  # type: ignore[method-assign]

    calls: list[dict] = []

    def fake_request(http, params):
        calls.append(dict(params))
        if params.get("fixedPrice") == "true":
            raise HeroSmsNoNumbersError("NO_NUMBERS")
        return "ACCESS_NUMBER:step-1:525512345678"

    adapter.request = fake_request  # type: ignore[method-assign]
    aid, phone, _ = coord.acquire_hero(mock.MagicMock())
    assert aid == "step-1"
    assert phone == "525512345678"
    # Should have attempted fixedPrice=true at 0.10, then stepped up to maxPrice=0.25 without fixedPrice
    assert any(c.get("fixedPrice") == "true" and c.get("maxPrice") == "0.1" for c in calls)
    assert any("fixedPrice" not in c and c.get("maxPrice") == "0.25" for c in calls)


def test_webhook_payload_formats_and_rate_limit(tmp_path: Path) -> None:
    assert _build_payload("https://open.feishu.cn/open-apis/bot/v2/hook/abc", "T", "M")["msg_type"] == "text"
    assert _build_payload("https://oapi.dingtalk.com/robot/send?access_token=x", "T", "M")["msgtype"] == "text"
    tg = _build_payload("https://api.telegram.org/bot123/sendMessage", "T", "M", telegram_chat_id="999")
    assert tg["chat_id"] == "999"

    with mock.patch("src.notifier.requests.post") as mock_post:
        mock_post.return_value = types.SimpleNamespace(status_code=200)
        r1 = send_webhook_alert(
            "Test",
            "Body",
            webhook_url="https://example.com/hook",
            dedupe_key="unit-test-key",
            min_interval_seconds=60.0,
            async_send=False,
        )
        r2 = send_webhook_alert(
            "Test",
            "Body",
            webhook_url="https://example.com/hook",
            dedupe_key="unit-test-key",
            min_interval_seconds=60.0,
            async_send=False,
        )
        assert r1["ok"] is True
        assert r2.get("skipped") is True
        assert r2.get("reason") == "rate_limited"
        assert mock_post.call_count == 1

    cfg = alert_config_snapshot(tmp_path)
    assert cfg["sms_auto_failover"] is True


def test_proxy_chain_ewma_sorting() -> None:
    _HOP_COOLDOWN_UNTIL.clear()
    _HOP_HEALTH.clear()
    slow_hop = ("127.0.0.1", 20001, "")
    fast_hop = ("127.0.0.1", 7897, "")
    dead_hop = ("127.0.0.1", 20002, "")

    _mark_hop_ok(slow_hop, latency_ms=250.0)
    _mark_hop_ok(fast_hop, latency_ms=20.0)
    _mark_hop_failed(dead_hop, error="TimeoutError")

    ordered = _sort_hops_by_health([slow_hop, dead_hop, fast_hop], hop_offset=0)
    assert ordered[0] == fast_hop
    assert ordered[1] == slow_hop
    assert ordered[2] == dead_hop


def test_hero_cost_efficiency_ranking_prefers_best_value_country(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cooldown_file = tmp_path / "hero-country-cooldown.json"
    # Country 10 is cheap ($0.05) but terrible rate (0 ok, 4 fail -> score 0.285 -> eff 0.175)
    # Country 43 is $0.075 with great rate (4 ok, 0 fail -> score 0.857 -> eff 0.0875)
    # Country 54 is $0.10 untested (score 0.667 -> eff 0.15)
    cooldown_file.write_text(
        json.dumps(
            {
                "10": {"ok_count": 0, "fail_count": 4, "bad_phone_count": 0, "streak": 1, "until": 0, "updated_at": 9999999999},
                "43": {"ok_count": 4, "fail_count": 0, "bad_phone_count": 0, "streak": 0, "until": 0, "updated_at": 9999999999},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HERO_SMS_COOLDOWN_FILE", str(cooldown_file))
    monkeypatch.setenv("HERO_SMS_COUNTRIES", "10,54,43")
    monkeypatch.setenv("HERO_SMS_ACQUIRE_PRIORITY", "price")
    monkeypatch.setenv("HERO_SMS_SMART_RANK", "1")
    monkeypatch.setenv("HERO_SMS_MAX_PRICE", "0.12")

    mod = _dummy_sms_module()
    adapter = HeroSmsAdapter("test-key")
    coord = _RuntimeSmsCoordinator(mod, adapter, {})
    price_map = {"10": [Decimal("0.05")], "54": [Decimal("0.10")], "43": [Decimal("0.075")]}
    coord._hero_price_candidates = lambda http, cid: (price_map[cid], True)  # type: ignore[method-assign]

    tried: list[str] = []

    def fake_request(http, params):
        tried.append(str(params.get("country")))
        return "ACCESS_NUMBER:ok-43:491783724750"

    adapter.request = fake_request  # type: ignore[method-assign]
    aid, phone, route = coord.acquire_hero(mock.MagicMock())
    assert aid == "ok-43"
    assert route.country == "43"
    assert tried == ["43"]
