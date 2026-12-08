from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from src.artifact_store import ArtifactStore
from src.codex_service import CodexJobManager
from src.mailbox_store import MailboxStore
from src.sms_config import SmsConfigStore
from src.webapp import create_app


def _make_client(tmp_path: Path):
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    data_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    settings = SimpleNamespace(
        project_root=Path(__file__).resolve().parents[1],
        data_dir=data_dir,
        log_dir=log_dir,
        browser_executable="",
        host="127.0.0.1",
        port=5015,
    )
    store = MailboxStore(data_dir)
    sms_store = SmsConfigStore(tmp_path / ".env")
    mgr = CodexJobManager(settings, store)
    app = create_app(
        settings,
        mailbox_store=store,
        sms_config_store=sms_store,
        codex_manager=mgr,
    )
    return app.test_client(), store, log_dir


def test_overview_and_index_etag_304(tmp_path: Path) -> None:
    client, _, _ = _make_client(tmp_path)

    r1 = client.get("/")
    assert r1.status_code == 200
    etag_index = r1.headers.get("ETag")
    assert etag_index
    r2 = client.get("/", headers={"If-None-Match": etag_index})
    assert r2.status_code == 304

    ov1 = client.get("/api/overview")
    assert ov1.status_code == 200
    etag_ov = ov1.headers.get("ETag")
    assert etag_ov
    ov2 = client.get("/api/overview", headers={"If-None-Match": etag_ov})
    assert ov2.status_code == 304


def test_cooldown_retry_schedule_and_cancel(tmp_path: Path) -> None:
    client, store, _ = _make_client(tmp_path)
    store.import_text("password_totp", "cool@example.com----pass123----JBSWY3DPEHPK3PXP")
    acct_id = store.list_accounts()[0]["id"]

    resp = client.post(
        f"/api/accounts/{acct_id}/cooldown-retry",
        json={"delay_seconds": 900},
    )
    assert resp.status_code == 200
    assert resp.get_json()["delay_seconds"] == 900

    ov = client.get("/api/overview").get_json()
    assert acct_id in ov["cooldown_retries"]
    assert ov["cooldown_retries"][acct_id] > 800

    cancel = client.delete(f"/api/accounts/{acct_id}/cooldown-retry")
    assert cancel.status_code == 200
    ov2 = client.get("/api/overview").get_json()
    assert acct_id not in ov2["cooldown_retries"]


def test_sms_statistics_incremental_cache_and_cost_metrics(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    today = datetime.now().strftime("%Y-%m-%d")
    log_file = log_dir / "codex-acct1-run1-a1.log"
    log_file.write_text(
        "\n".join(
            [
                f"{today} 10:00:01,000 [INFO] [SMS:Hero] acquired country=52 price=0.13 action=getNumber activation_id=1001",
                f"{today} 10:00:02,000 [INFO] [Codex] 短信已发送，开始轮询验证码 activation_id=1001",
                f"{today} 10:00:08,000 [INFO] [SMS] 第 2 轮手机 OTP 收到 [REDACTED]",
                f"{today} 10:00:10,000 [INFO] [Codex] 手机号验证通过",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    store = ArtifactStore(data_dir, log_dir)
    stats1 = store.sms_statistics()
    assert stats1["summary"]["today_cost"] == "0.13"
    assert stats1["summary"]["today_verified"] == 1
    assert stats1["summary"]["cost_per_verified"] == "0.13"

    # Add a second log file and verify first file is served from incremental cache
    parse_calls: list[str] = []
    import src.artifact_store as artifact_mod

    orig_parse = artifact_mod._parse_sms_log

    def tracking_parse(text: str, *, relative: str):
        parse_calls.append(relative)
        return orig_parse(text, relative=relative)

    monkeypatch.setattr(artifact_mod, "_parse_sms_log", tracking_parse)

    log_file2 = log_dir / "codex-acct2-run2-a1.log"
    log_file2.write_text(
        "\n".join(
            [
                f"{today} 10:05:01,000 [INFO] [SMS:Hero] acquired country=56 price=0.0975 action=getNumber activation_id=1002",
                f"{today} 10:05:02,000 [INFO] [Codex] 短信已发送，开始轮询验证码 activation_id=1002",
                f"{today} 10:05:08,000 [INFO] [SMS] 第 2 轮手机 OTP 收到 [REDACTED]",
                f"{today} 10:05:10,000 [INFO] [Codex] 手机号验证通过",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    stats2 = store.sms_statistics()
    assert parse_calls == ["codex-acct2-run2-a1.log"]
    assert stats2["summary"]["today_verified"] == 2
    assert stats2["summary"]["today_cost"] == "0.2275"


def test_api_status_and_server_paginated_accounts(tmp_path: Path) -> None:
    client, store, _ = _make_client(tmp_path)
    store.import_text(
        "password_totp",
        "\n".join(
            [
                "alpha@example.com----p1----JBSWY3DPEHPK3PXP",
                "beta@example.com----p2----JBSWY3DPEHPK3PXP",
                "gamma@example.com----p3----JBSWY3DPEHPK3PXP",
            ]
        ),
    )

    st1 = client.get("/api/status")
    assert st1.status_code == 200
    st_json = st1.get_json()
    assert st_json["counts"]["total"] == 3
    etag = st1.headers.get("ETag")
    assert etag
    assert client.get("/api/status", headers={"If-None-Match": etag}).status_code == 304

    p1 = client.get("/api/accounts?page=1&size=2").get_json()
    assert p1["total"] == 3
    assert p1["total_pages"] == 2
    assert len(p1["items"]) == 2

    p2 = client.get("/api/accounts?page=2&size=2").get_json()
    assert len(p2["items"]) == 1

    searched = client.get("/api/accounts?q=beta").get_json()
    assert searched["total"] == 1
    assert searched["items"][0]["email"] == "beta@example.com"


def test_recover_interrupted_does_not_overwrite_succeeded_accounts(tmp_path: Path):
    import json

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    settings = SimpleNamespace(
        project_root=Path(__file__).resolve().parents[1],
        data_dir=data_dir,
        log_dir=log_dir,
    )
    store = MailboxStore(data_dir)
    store.import_text(
        "password_totp",
        "\n".join(
            [
                "already_ok@example.com----p1----JBSWY3DPEHPK3PXP",
                "active_one@example.com----p2----JBSWY3DPEHPK3PXP",
            ]
        ),
    )
    cred_file = tmp_path / "already_ok.json"
    cred_file.write_text('{"access_token":"tok"}', encoding="utf-8")
    store.update_codex(
        "already_ok@example.com",
        status="success",
        message="已完成",
        credential_path=str(cred_file),
    )
    store.update_codex("active_one@example.com", status="running", message="运行中")

    state_path = data_dir / "pipeline-state.json"
    state_path.write_text(
        json.dumps(
            {
                "pipelines": {
                    "pipe1": {"id": "pipe1", "status": "running", "job_ids": ["j2"]},
                },
                "jobs": {
                    "j1": {
                        "id": "j1",
                        "email": "already_ok@example.com",
                        "status": "failed",
                        "failure_code": "service_restarted",
                    },
                    "j2": {
                        "id": "j2",
                        "email": "active_one@example.com",
                        "pipeline_id": "pipe1",
                        "status": "running",
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    CodexJobManager(settings=settings, mailbox_store=store)

    ok_acc = store.get_secret(email="already_ok@example.com")
    active_acc = store.get_secret(email="active_one@example.com")
    assert ok_acc is not None
    assert ok_acc["codex_status"] == "success"
    assert ok_acc["codex_message"] == "已完成"
    assert active_acc is not None
    assert active_acc["codex_status"] == "failed"
    assert "服务重启中断" in active_acc["codex_message"]


def test_sqlite_wal_migration_and_crud(tmp_path: Path):
    import json

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    legacy_id = MailboxStore._id("legacy@example.com")
    (data_dir / "mailboxes.json").write_text(
        json.dumps(
            {
                legacy_id: {
                    "id": legacy_id,
                    "email": "legacy@example.com",
                    "source": "password_totp",
                    "password": "secret",
                    "totp_secret": "JBSWY3DPEHPK3PXP",
                    "codex_status": "success",
                    "codex_message": "已完成",
                    "phone_verified": True,
                }
            }
        ),
        encoding="utf-8",
    )

    store = MailboxStore(data_dir)
    rows = store.list_accounts()
    assert len(rows) == 1
    assert rows[0]["email"] == "legacy@example.com"
    assert (data_dir / "state.db").is_file()

    assert store.update_codex("legacy@example.com", status="success", message="已验证")
    reloaded = MailboxStore(data_dir)
    assert reloaded.get_secret(email="legacy@example.com")["codex_message"] == "已验证"
    assert reloaded.delete(legacy_id) is True
    assert reloaded.list_accounts() == []


def test_sse_events_endpoint_once(tmp_path: Path):
    client, store, _ = _make_client(tmp_path)
    store.import_text("password_totp", "sse@example.com----p1----JBSWY3DPEHPK3PXP")
    resp = client.get("/api/events?once=1")
    assert resp.status_code == 200
    assert resp.mimetype == "text/event-stream"
    body = resp.get_data(as_text=True)
    assert "event: status" in body
    assert '"total":1' in body


def test_proxy_chain_hop_cooldown_and_http_200(tmp_path: Path):
    import pytest
    from src.proxy_chain import (
        ProxyChainManager,
        _is_hop_in_cooldown,
        _is_http_200,
        _mark_hop_failed,
        _mark_hop_ok,
    )

    assert _is_http_200("HTTP/1.1 200 Connection established") is True
    assert _is_http_200("HTTP/1.0 200 OK") is True
    assert _is_http_200("HTTP/1.1 502 Bad Gateway 200") is False
    assert _is_http_200("garbage 200") is False

    hop = ("127.0.0.1", 29999, "")
    _mark_hop_ok(hop)
    assert _is_hop_in_cooldown(hop) is False
    _mark_hop_failed(hop)
    assert _is_hop_in_cooldown(hop) is True
    _mark_hop_ok(hop)
    assert _is_hop_in_cooldown(hop) is False

    mgr = ProxyChainManager(tmp_path / "proxy-chain.json")
    with pytest.raises(ValueError, match="65000"):
        mgr.configure(
            enabled=True,
            first_hop="http://127.0.0.1:20001",
            base_port=65001,
            upstreams=["http://u:p@h1:1000", "http://u:p@h2:1000"],
        )


def test_free_cloak_409_fallback_without_license_and_fast_5s_delay(
    tmp_path: Path, monkeypatch
):
    import importlib.util

    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "CODEX_OAUTH_DRIVER=protocol",
                "SMS_PROVIDER=getatext",
                "GETATEXT_API_KEY=gt-key",
                "AUTO_CLOAK_FALLBACK_ON_409=1",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    orig_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a, **kw: object() if name == "cloakbrowser" else orig_find_spec(name, *a, **kw),
    )
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    settings = SimpleNamespace(project_root=tmp_path, data_dir=data_dir, log_dir=log_dir)
    store = MailboxStore(data_dir)
    store.import_text("password_totp", "freecloak@example.com----pass123----JBSWY3DPEHPK3PXP")
    mgr = CodexJobManager(settings, store)

    job = {
        "id": "job-free-cloak",
        "email": "freecloak@example.com",
        "attempt": 1,
        "max_attempts": 1,
        "reauth": False,
        "stop_requested": False,
    }
    pipeline = {"id": "pipe-fc", "retry_backoff_seconds": 30, "stop_requested": False}
    mgr._handle_result_locked(
        job,
        {
            "error_type": "SmartSmsStop",
            "error": "[smart_sms:session_invalid] 登录会话已失效",
        },
        pipeline,
    )
    assert job["status"] == "retry_wait"
    assert job["force_driver"] == "cloak"
    assert not job.get("force_sms_provider")
    assert "5 秒后重试" in job["message"]


def test_stale_mailboxes_json_cannot_rollback_sqlite_credential(tmp_path: Path):
    import json

    data_dir = tmp_path / "data"
    store = MailboxStore(data_dir)
    store.import_text("password_totp", "safe@example.com----pass123----JBSWY3DPEHPK3PXP")
    stale_snapshot = (data_dir / "mailboxes.json").read_text(encoding="utf-8")

    cred = tmp_path / "safe.json"
    cred.write_text('{"access_token":"tok"}', encoding="utf-8")
    store.update_codex(
        "safe@example.com",
        status="success",
        message="已完成",
        credential_path=str(cred),
        phone_verified=True,
    )

    # Simulate an external tool touching/rewriting the stale mailboxes.json
    parsed = json.loads(stale_snapshot)
    for row in parsed.values():
        row["codex_message"] = "stale_edit"
    (data_dir / "mailboxes.json").write_text(json.dumps(parsed), encoding="utf-8")

    acc = store.get_secret(email="safe@example.com")
    assert acc is not None
    assert acc["codex_status"] == "success"
    assert acc["credential_path"] == str(cred)


def test_hero_country_timeout_auto_cooldown(tmp_path: Path, monkeypatch):
    import time as _time
    from src.hero_sms import HeroSmsAdapter, _ActivationRoute, _RuntimeSmsCoordinator

    cd_file = tmp_path / "hero-cooldown.json"
    monkeypatch.setenv("HERO_SMS_COOLDOWN_FILE", str(cd_file))
    adapter = HeroSmsAdapter(api_key="k")
    dummy_mod = SimpleNamespace(logger=None)
    coord = _RuntimeSmsCoordinator(dummy_mod, adapter, {"wait_for_sms_code": lambda *a, **k: None})
    coord.remember("act-1", _ActivationRoute(country="56"))
    coord.remember("act-2", _ActivationRoute(country="56"))

    assert coord.wait_for_sms_code("act-1") is None
    assert not coord._is_country_cooling("56", _time.monotonic(), coord._load_shared_timeout_cooldowns())
    assert coord.wait_for_sms_code("act-2") is None
    assert coord._is_country_cooling("56", _time.monotonic(), coord._load_shared_timeout_cooldowns())
    assert cd_file.is_file()

    # Cross-process / fresh coordinator immediately sees country 56 in cooldown
    coord2 = _RuntimeSmsCoordinator(dummy_mod, adapter, {"wait_for_sms_code": lambda *a, **k: "123456"})
    assert coord2._is_country_cooling("56", _time.monotonic(), coord2._load_shared_timeout_cooldowns())

    # Receiving a valid code clears the cooldown
    coord2.remember("act-3", _ActivationRoute(country="56"))
    assert coord2.wait_for_sms_code("act-3") == "123456"
    assert not coord2._is_country_cooling("56", _time.monotonic(), coord2._load_shared_timeout_cooldowns())




