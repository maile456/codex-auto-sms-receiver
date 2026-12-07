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

