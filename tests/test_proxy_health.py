from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from src.codex_service import CodexJobManager
from src.mailbox_store import MailboxStore
from src.proxy_health import ProxyHealthRouter, parse_proxy_pool


def test_proxy_health_router_cooldown_and_lru_spread() -> None:
    now = [1000.0]
    router = ProxyHealthRouter(clock=lambda: now[0])
    pool = [
        "http://127.0.0.1:31100",
        "http://127.0.0.1:31101",
        "http://127.0.0.1:31102",
    ]

    # Spreads across all healthy nodes via LRU
    p1 = router.pick(pool)
    now[0] += 1.0
    p2 = router.pick(pool)
    now[0] += 1.0
    p3 = router.pick(pool)
    assert {p1, p2, p3} == set(pool)

    # Mark p1 as 403 -> enters 300s cooldown, excluded from next picks
    cd = router.record_failure(p1, "proxy_cf_403 status=403")
    assert cd == 300.0
    for _ in range(5):
        now[0] += 1.0
        assert router.pick(pool) != p1

    # Exclude p2 as well -> must pick p3
    assert router.pick(pool, exclude={p2}) == p3

    # After 301s, p1 cooldown expires and can be picked again
    now[0] += 305.0
    snap = {row["proxy"]: row for row in router.snapshot(pool)}
    assert snap[p1]["healthy"] is True

    # Recording success clears consecutive failures
    router.record_success(p1)
    snap2 = {row["proxy"]: row for row in router.snapshot(pool)}
    assert snap2[p1]["consecutive_failures"] == 0
    assert snap2[p1]["successes"] == 1


def test_parse_proxy_pool_formats() -> None:
    assert parse_proxy_pool('["http://127.0.0.1:31100", "http://127.0.0.1:31101"]') == [
        "http://127.0.0.1:31100",
        "http://127.0.0.1:31101",
    ]
    assert parse_proxy_pool("http://127.0.0.1:1,http://127.0.0.1:2\nhttp://127.0.0.1:1") == [
        "http://127.0.0.1:1",
        "http://127.0.0.1:2",
    ]


def test_codex_manager_cools_down_403_proxy(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        'PROXY_POOL=["http://127.0.0.1:31100","http://127.0.0.1:31101"]\n',
        encoding="utf-8",
    )
    settings = SimpleNamespace(
        project_root=tmp_path,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
    )
    store = MailboxStore(tmp_path / "data")
    store.import_text("password_totp", "cf@example.com----pass123----JBSWY3DPEHPK3PXP")
    mgr = CodexJobManager(settings, store)

    job = {
        "id": "job-cf",
        "email": "cf@example.com",
        "attempt": 1,
        "max_attempts": 2,
        "reauth": False,
        "stop_requested": False,
        "assigned_proxy": "http://127.0.0.1:31100",
        "tried_proxies": ["http://127.0.0.1:31100"],
    }
    pipeline = {"id": "pipe-cf", "retry_backoff_seconds": 10, "stop_requested": False}
    mgr._handle_result_locked(
        job,
        {"error_type": "RuntimeError", "error": "chatgpt-login status=403, body=<html>"},
        pipeline,
    )
    snap = {row["proxy"]: row for row in mgr.proxy_health_snapshot()}
    assert snap["http://127.0.0.1:31100"]["healthy"] is False
    assert snap["http://127.0.0.1:31100"]["cooldown_remaining"] > 200
    assert snap["http://127.0.0.1:31101"]["healthy"] is True


def test_pipeline_circuit_breaker_on_no_balance_and_proxy_storm(tmp_path: Path) -> None:
    settings = SimpleNamespace(
        project_root=tmp_path,
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
    )
    store = MailboxStore(tmp_path / "data")
    store.import_text("password_totp", "cb@example.com----pass123----JBSWY3DPEHPK3PXP")
    mgr = CodexJobManager(settings, store)

    # 1) NO_BALANCE immediately pauses running pipeline
    pipe1 = {"id": "p1", "status": "running", "retry_backoff_seconds": 10, "stop_requested": False}
    job1 = {"id": "j1", "email": "cb@example.com", "attempt": 1, "max_attempts": 1, "reauth": False, "stop_requested": False}
    mgr._handle_result_locked(
        job1,
        {"error_type": "SmartSmsStop", "error": "[smart_sms:sms_no_balance] HeroSMS 余额不足"},
        pipe1,
    )
    assert pipe1["status"] == "paused"
    assert "余额不足" in pipe1.get("circuit_breaker_reason", "")

    # 2) 5 consecutive proxy errors pause running pipeline
    pipe2 = {"id": "p2", "status": "running", "retry_backoff_seconds": 10, "stop_requested": False}
    for idx in range(5):
        job_i = {"id": f"jp-{idx}", "email": "cb@example.com", "attempt": 1, "max_attempts": 1, "reauth": False, "stop_requested": False}
        mgr._handle_result_locked(
            job_i,
            {"error_type": "ProxyError", "error": "ProxyError: curl: (56) Proxy CONNECT aborted"},
            pipe2,
        )
    assert pipe2["status"] == "paused"
    assert "连续 5 次代理连接中断" in pipe2.get("circuit_breaker_reason", "")
