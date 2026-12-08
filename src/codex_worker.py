from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .artifact_store import _redact_log_text
from .upstream_bridge import run_codex_only


_SENSITIVE_TRANSPORT_LOGGERS = (
    "urllib3",
    "requests.packages.urllib3",
    "httpcore",
    "httpx",
)


@dataclass(frozen=True)
class WorkerSettings:
    """Only the two paths needed by the isolated upstream worker."""

    project_root: Path
    data_dir: Path


def _safe_result(result: Any) -> dict[str, Any]:
    """Return only scheduler fields; OAuth callback data never crosses the worker queue."""

    value = result if isinstance(result, dict) else {}
    return {
        "ok": bool(value.get("ok")),
        "status": str(value.get("status") or "failed")[:80],
        "message": _redact_log_text(str(value.get("message") or ""))[:500],
        "file_path": str(value.get("file_path") or "")[:4096],
        "http_status": value.get("http_status"),
    }


_STAGE_MARKERS: tuple[tuple[str, str], ...] = (
    ("[预检]", "网络预检"),
    ("启动 cloakbrowser", "启动真实浏览器"),
    ("跟随 codex authorize url", "建立 OAuth 会话"),
    ("已提交邮箱", "已提交邮箱"),
    ("账号密码验证通过", "密码验证通过"),
    ("密码已提交", "密码已提交"),
    ("flow=mfa_verify", "2FA 验证中"),
    ("已填写 totp 验证码", "已提交 2FA"),
    ("邮箱 otp 收到", "已收邮箱验证码"),
    ("acquired country=", "已获取手机号"),
    ("已进入手机验证码页", "等待短信验证码"),
    ("短信已发送", "等待短信验证码"),
    ("手机 otp 收到", "校验短信验证码"),
    ("收到验证码", "校验短信验证码"),
    ("手机号验证通过", "手机号验证通过"),
    ("手机 otp 提交后状态：callback", "手机号验证通过"),
    ("已捕获 callback code", "获取 OAuth 凭证"),
    ("换 token 成功", "获取 OAuth 凭证"),
)


class _StageForwardHandler(logging.Handler):
    def __init__(self, result_queue, dispatch_id: str, job_id: str, worker_thread: str):
        super().__init__(level=logging.INFO)
        self._result_queue = result_queue
        self._dispatch_id = dispatch_id
        self._job_id = job_id
        self._worker_thread = worker_thread
        self._last_stage = ""

    def emit(self, record: logging.LogRecord) -> None:
        if record.threadName != self._worker_thread:
            return
        try:
            msg = record.getMessage()
        except Exception:
            return
        lowered = msg.casefold()
        for marker, stage in _STAGE_MARKERS:
            if marker in lowered and stage != self._last_stage:
                self._last_stage = stage
                try:
                    self._result_queue.put_nowait(
                        {
                            "kind": "stage",
                            "dispatch_id": self._dispatch_id,
                            "job_id": self._job_id,
                            "stage": stage,
                        }
                    )
                except Exception:
                    pass
                return


def worker_main(settings, task_queue, result_queue) -> None:
    """Long-lived, single-task worker process isolating upstream module globals."""

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)
    # Transport DEBUG records include full request targets.  Generic mailbox
    # access tokens may live in the URL path, so never persist these records.
    for logger_name in _SENSITIVE_TRANSPORT_LOGGERS:
        logging.getLogger(logger_name).setLevel(logging.WARNING)
    # Pre-warm upstream imports once when the reusable worker process boots
    # so the first task starts executing with zero cold-import delay.
    try:
        from .upstream_bridge import _ensure_upstream_imports

        _ensure_upstream_imports(settings)
    except Exception:
        pass
    while True:
        task = task_queue.get()
        if task is None:
            return
        dispatch_id = str(task.get("dispatch_id") or "")
        job_id = str(task.get("job_id") or "")
        attempt = int(task.get("attempt") or 1)
        mailbox = task.get("mailbox") if isinstance(task.get("mailbox"), dict) else {}
        log_path = Path(str(task.get("log_path") or ""))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(log_path, encoding="utf-8")
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        worker_thread = threading.current_thread().name
        handler.addFilter(lambda record, name=worker_thread: record.threadName == name)
        stage_handler = _StageForwardHandler(result_queue, dispatch_id, job_id, worker_thread)
        root_logger.addHandler(handler)
        root_logger.addHandler(stage_handler)
        try:
            # Report ownership before entering upstream network code.  The
            # scheduler uses this PID to terminate only the worker whose
            # current attempt exceeds the hard deadline, then provisions a
            # replacement without disturbing other concurrent accounts.
            result_queue.put(
                {
                    "kind": "started",
                    "dispatch_id": dispatch_id,
                    "job_id": job_id,
                    "attempt": attempt,
                    "worker_pid": os.getpid(),
                }
            )
            reauth = bool(task.get("reauth"))
            force_sms_provider = str(task.get("force_sms_provider") or "").strip().lower()
            force_driver = str(task.get("force_driver") or "").strip().lower()
            assigned_proxy = str(task.get("assigned_proxy") or "").strip()
            proxy_tag = f":{assigned_proxy.rsplit(':', 1)[-1]}" if ":" in assigned_proxy else "-"
            logging.getLogger(__name__).info(
                "Pipeline worker start: source=%s attempt=%s reauth=%s driver_override=%s sms_override=%s proxy_route=%s",
                mailbox.get("source"),
                attempt,
                reauth,
                force_driver or "-",
                force_sms_provider or "-",
                proxy_tag,
            )
            env_snapshot = os.environ.copy()
            if force_sms_provider:
                os.environ["CODEX_FORCE_SMS_PROVIDER"] = force_sms_provider
            else:
                os.environ.pop("CODEX_FORCE_SMS_PROVIDER", None)
            if force_driver:
                os.environ["CODEX_FORCE_DRIVER"] = force_driver
            else:
                os.environ.pop("CODEX_FORCE_DRIVER", None)
            if assigned_proxy:
                os.environ["CODEX_ASSIGNED_PROXY"] = assigned_proxy
            else:
                os.environ.pop("CODEX_ASSIGNED_PROXY", None)
            try:
                codex_result = run_codex_only(settings, mailbox, reauth=reauth)
            finally:
                for key in list(os.environ.keys()):
                    if key not in env_snapshot:
                        os.environ.pop(key, None)
                for key, val in env_snapshot.items():
                    if os.environ.get(key) != val:
                        os.environ[key] = val
            result_queue.put(
                {
                    "dispatch_id": dispatch_id,
                    "job_id": job_id,
                    "attempt": attempt,
                    "result": _safe_result(codex_result),
                }
            )
        except Exception as exc:
            logging.getLogger(__name__).exception("Pipeline worker job failed")
            result_queue.put(
                {
                    "dispatch_id": dispatch_id,
                    "job_id": job_id,
                    "attempt": attempt,
                    "error_type": type(exc).__name__,
                    "error": _redact_log_text(str(exc))[:500],
                }
            )
        finally:
            root_logger.removeHandler(stage_handler)
            root_logger.removeHandler(handler)
            handler.close()
            if str(task.get("force_driver") or "").strip().lower() in {"cloak", "cloakbrowser"}:
                return


__all__ = ["WorkerSettings", "worker_main"]
