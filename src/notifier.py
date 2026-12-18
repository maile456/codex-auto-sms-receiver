"""Lightweight multi-platform Webhook notifier (Feishu / DingTalk / Telegram / Generic)."""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import requests
from dotenv import dotenv_values

LOGGER = logging.getLogger("notifier")

_RATE_LOCK = threading.RLock()
_LAST_SENT: dict[str, float] = {}


def _read_env(project_root: Path | None, key: str, default: str = "") -> str:
    if project_root is not None:
        env_path = Path(project_root) / ".env"
        if env_path.is_file():
            try:
                vals = dotenv_values(env_path)
                val = vals.get(key)
                if val is not None and str(val).strip():
                    return str(val).strip()
            except Exception:
                pass
    return str(os.getenv(key, default) or default).strip()


def _bool_env(project_root: Path | None, key: str, default: bool = True) -> bool:
    raw = _read_env(project_root, key, "1" if default else "0").lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _float_env(project_root: Path | None, key: str, default: float) -> float:
    raw = _read_env(project_root, key, str(default))
    try:
        return float(raw)
    except ValueError:
        return default


def alert_config_snapshot(project_root: Path | None = None) -> dict[str, Any]:
    webhook_url = _read_env(project_root, "ALERT_WEBHOOK_URL", "")
    tg_chat_id = _read_env(project_root, "ALERT_TELEGRAM_CHAT_ID", "")
    return {
        "webhook_configured": bool(webhook_url),
        "webhook_url_masked": _mask_webhook(webhook_url),
        "telegram_chat_id": tg_chat_id,
        "low_balance_usd": _float_env(project_root, "ALERT_LOW_BALANCE_USD", 2.0),
        "on_batch_complete": _bool_env(project_root, "ALERT_ON_BATCH_COMPLETE", True),
        "on_circuit_breaker": _bool_env(project_root, "ALERT_ON_CIRCUIT_BREAKER", True),
        "sms_auto_failover": _bool_env(project_root, "SMS_AUTO_FAILOVER", True),
    }


def _mask_webhook(url: str) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    if len(text) <= 24:
        return text[:8] + "***"
    return f"{text[:20]}...{text[-6:]}"


def _build_payload(webhook_url: str, title: str, message: str, *, telegram_chat_id: str = "") -> dict[str, Any]:
    lower = webhook_url.lower()
    full_text = f"[{title}]\n{message}" if title else message
    if "open.feishu.cn" in lower or "open.larksuite.com" in lower:
        return {
            "msg_type": "text",
            "content": {"text": full_text},
        }
    if "oapi.dingtalk.com" in lower:
        return {
            "msgtype": "text",
            "text": {"content": full_text},
        }
    if "api.telegram.org" in lower:
        payload: dict[str, Any] = {"text": full_text}
        if telegram_chat_id:
            payload["chat_id"] = telegram_chat_id
        return payload
    return {
        "title": title,
        "message": message,
        "text": full_text,
        "timestamp": int(time.time()),
    }


def send_webhook_alert(
    title: str,
    message: str,
    *,
    project_root: Path | None = None,
    dedupe_key: str = "",
    min_interval_seconds: float = 300.0,
    async_send: bool = True,
    webhook_url: str = "",
) -> dict[str, Any]:
    """Send a notification to the configured Webhook URL with rate-limiting."""

    url = str(webhook_url or "").strip() or _read_env(project_root, "ALERT_WEBHOOK_URL", "")
    if not url:
        return {"ok": False, "skipped": True, "reason": "webhook_not_configured"}

    now = time.monotonic()
    if dedupe_key and min_interval_seconds > 0:
        with _RATE_LOCK:
            last = _LAST_SENT.get(dedupe_key, 0.0)
            if last > 0 and (now - last) < min_interval_seconds:
                return {"ok": False, "skipped": True, "reason": "rate_limited"}
            _LAST_SENT[dedupe_key] = now

    tg_chat_id = _read_env(project_root, "ALERT_TELEGRAM_CHAT_ID", "")
    payload = _build_payload(url, title, message, telegram_chat_id=tg_chat_id)

    def _deliver() -> dict[str, Any]:
        try:
            resp = requests.post(url, json=payload, timeout=8)
            ok = 200 <= resp.status_code < 300
            if not ok:
                LOGGER.warning("Webhook alert failed: HTTP %s", resp.status_code)
            return {"ok": ok, "status_code": resp.status_code}
        except Exception as exc:
            LOGGER.warning("Webhook alert error: %s", type(exc).__name__)
            return {"ok": False, "error": type(exc).__name__}

    if async_send:
        threading.Thread(
            target=_deliver,
            name=f"webhook-alert-{dedupe_key or 'once'}",
            daemon=True,
        ).start()
        return {"ok": True, "queued": True}
    return _deliver()


__all__ = ["alert_config_snapshot", "send_webhook_alert"]
