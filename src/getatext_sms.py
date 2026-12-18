"""Getatext SMS API adapter for the upstream SMS provider lifecycle.

API Docs: https://getatext.com/api-docs
Authentication: HTTP header ``Auth: <API_KEY>``
Endpoints:
    - GET  /api/v1/me
    - GET  /api/v1/prices-info
    - POST /api/v1/rent-a-number   {"service": "chatgpt", ...}
    - POST /api/v1/rental-status   {"id": <rental_id>}
    - POST /api/v1/cancel-rental   {"id": <rental_id>}
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any, Mapping


GETATEXT_API_BASE = "https://getatext.com/api/v1"
GETATEXT_DEFAULT_SERVICE = "chatgpt"


class GetatextSmsError(RuntimeError):
    """Base error for Getatext SMS requests."""


class GetatextNoNumbersError(GetatextSmsError):
    pass


class GetatextNoBalanceError(GetatextSmsError):
    pass


def _phone_digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _normalize_us_phone(value: Any) -> str:
    """Getatext rents US numbers (usually 10-digit NANP); ensure leading country code 1."""
    digits = _phone_digits(value)
    if len(digits) == 10:
        return "1" + digits
    return digits


def _extract_code(payload: Mapping[str, Any]) -> str:
    code = str(payload.get("code") or "").strip()
    if code:
        return code
    codes = payload.get("codes")
    if isinstance(codes, list):
        for item in reversed(codes):
            if isinstance(item, Mapping):
                candidate = str(item.get("code") or item.get("text") or "").strip()
            else:
                candidate = str(item or "").strip()
            if candidate:
                match = re.search(r"\b(\d{4,8})\b", candidate)
                return match.group(1) if match else candidate
    return ""


def _parse_int_id(activation_id: Any) -> int | str:
    raw = str(activation_id or "").strip()
    try:
        return int(raw)
    except ValueError:
        return raw


def _first_proxy(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return next((str(item).strip() for item in value if str(item).strip()), "")
    text = str(value or "").strip()
    if not text or text == "[]":
        return ""
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, list):
            return _first_proxy(parsed)
    return next(
        (item.strip() for item in re.split(r"[\r\n,;]+", text) if item.strip()),
        "",
    )


def _getatext_proxy_url() -> str:
    explicit = _first_proxy(os.getenv("GETATEXT_PROXY", ""))
    if explicit:
        return explicit
    return _first_proxy(os.getenv("PROXY_POOL", ""))


class GetatextSmsAdapter:
    """Authenticated client for Getatext v1 REST API."""

    def __init__(
        self,
        api_key: str,
        *,
        service: str | None = None,
        max_price: float | None = None,
        proxy_url: str | None = None,
        provider_error: type[Exception] = GetatextSmsError,
        no_numbers_error: type[Exception] = GetatextNoNumbersError,
        no_balance_error: type[Exception] = GetatextNoBalanceError,
    ) -> None:
        self._api_key = str(api_key or "").strip()
        self._service = (
            str(service or os.getenv("GETATEXT_SERVICE", GETATEXT_DEFAULT_SERVICE) or GETATEXT_DEFAULT_SERVICE)
            .strip()
            .lower()
        )
        if self._service in {"", "dr", "openai"}:
            self._service = GETATEXT_DEFAULT_SERVICE
        if max_price is None:
            raw_max = str(os.getenv("GETATEXT_MAX_PRICE", "") or "").strip()
            try:
                self._max_price = float(raw_max) if raw_max else None
            except ValueError:
                self._max_price = None
        else:
            self._max_price = float(max_price)
        self._proxy_url = _getatext_proxy_url() if proxy_url is None else _first_proxy(proxy_url)
        self._provider_error = provider_error
        self._no_numbers_error = no_numbers_error
        self._no_balance_error = no_balance_error

    def _headers(self) -> dict[str, str]:
        if not self._api_key:
            raise self._provider_error("Getatext API key is empty")
        return {
            "Auth": self._api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _configure_http(self, http: Any) -> None:
        if not self._proxy_url:
            return
        try:
            current = getattr(http, "proxies", None)
            proxies = dict(current) if isinstance(current, Mapping) else {}
            proxies.update({"http": self._proxy_url, "https": self._proxy_url})
            http.proxies = proxies
        except Exception as exc:
            raise self._provider_error(
                f"Getatext proxy configuration failed ({type(exc).__name__})"
            ) from exc

    def _call(self, http: Any, method: str, endpoint: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        self._configure_http(http)
        url = f"{GETATEXT_API_BASE}/{endpoint.lstrip('/')}"
        try:
            if method.upper() == "GET":
                response = http.get(url, headers=self._headers())
            else:
                response = http.post(url, headers=self._headers(), data=json.dumps(dict(payload or {})))
        except Exception as exc:
            raise self._provider_error(f"Getatext request failed ({type(exc).__name__})") from exc

        status_code = int(getattr(response, "status_code", 0) or 0)
        raw_text = str(getattr(response, "text", "") or "").strip()
        try:
            data = response.json()
        except Exception:
            try:
                data = json.loads(raw_text) if raw_text else {}
            except ValueError:
                data = {}
        if not isinstance(data, dict):
            data = {"raw": data}

        error_text = self._extract_error_text(data, raw_text)
        if status_code in {401, 403}:
            raise self._provider_error(f"Getatext API key invalid (HTTP {status_code})")
        if status_code >= 400 or str(data.get("status") or "").lower() == "error":
            self._raise_classified_error(error_text, status_code)
        return data

    @staticmethod
    def _extract_error_text(data: Mapping[str, Any], raw_text: str) -> str:
        parts: list[str] = []
        msg = data.get("message")
        if msg:
            parts.append(str(msg))
        errors = data.get("errors")
        if errors:
            parts.append(json.dumps(errors, ensure_ascii=False) if not isinstance(errors, str) else errors)
        if not parts and raw_text:
            parts.append(raw_text[:200])
        return " | ".join(parts).strip()

    def _raise_classified_error(self, error_text: str, status_code: int) -> None:
        lower = error_text.casefold()
        if any(k in lower for k in ("insufficient", "balance", "funds", "credit")):
            raise self._no_balance_error(f"Getatext 余额不足：{error_text or f'HTTP {status_code}'}")
        if any(k in lower for k in ("no number", "out of stock", "unavailable", "no stock", "not available")):
            raise self._no_numbers_error(f"Getatext 暂无可用号码：{error_text or f'HTTP {status_code}'}")
        if any(k in lower for k in ("unauthorized", "invalid api", "invalid auth", "bad key", "forbidden")):
            raise self._provider_error(f"Getatext API Key 无效：{error_text or f'HTTP {status_code}'}")
        raise self._provider_error(f"Getatext 请求失败 (HTTP {status_code})：{error_text[:200]}")

    def rent_number(self, http: Any, *, service: str | None = None) -> tuple[str, str, str]:
        svc = str(service or "").strip().lower()
        if svc in {"", "dr", "openai"}:
            svc = self._service
        body: dict[str, Any] = {"service": svc}
        if self._max_price is not None and self._max_price > 0:
            body["max_price"] = self._max_price
        data = self._call(http, "POST", "/rent-a-number", body)
        activation_id = str(data.get("id") or "").strip()
        phone = _normalize_us_phone(data.get("number") or data.get("phone"))
        price = str(data.get("price") or "auto").strip()
        if not activation_id or not phone:
            raise self._provider_error("Getatext rent-a-number returned invalid id/number")
        return activation_id, phone, price

    def rental_status(self, http: Any, activation_id: Any) -> str:
        data = self._call(http, "POST", "/rental-status", {"id": _parse_int_id(activation_id)})
        code = _extract_code(data)
        if code:
            return f"STATUS_OK:{code}"
        status = str(data.get("status") or "").strip().lower()
        if status in {"cancelled", "canceled", "expired", "refunded"}:
            return "STATUS_CANCEL"
        return "STATUS_WAIT_CODE"

    def cancel_rental(self, http: Any, activation_id: Any) -> dict[str, Any]:
        return self._call(http, "POST", "/cancel-rental", {"id": _parse_int_id(activation_id)})

    def get_me(self, http: Any) -> dict[str, Any]:
        return self._call(http, "GET", "/me")

    def get_prices(self, http: Any) -> dict[str, Any]:
        return self._call(http, "GET", "/prices-info")


class _RuntimeGetatextCoordinator:
    def __init__(self, module: Any, adapter: GetatextSmsAdapter) -> None:
        self.module = module
        self.adapter = adapter

    def request_dispatch(self, http: Any, params: Mapping[str, Any]) -> str:
        action = str(params.get("action") or "").strip()
        if action in {"getStatus", "getStatusV2"}:
            return self.adapter.rental_status(http, params.get("id"))
        if action == "setStatus":
            status = str(params.get("status") or "").strip()
            if status == "8":
                self.adapter.cancel_rental(http, params.get("id"))
                return "ACCESS_CANCEL"
            if status == "6":
                return "ACCESS_ACTIVATION"
            return "ACCESS_READY"
        raise self.adapter._provider_error(f"Getatext unsupported action: {action}")

    def acquire_number(self, http: Any = None, service: str | None = None, country: str | None = None):
        own_http = http is None
        http = http or self.module._http()
        try:
            activation_id, phone, price = self.adapter.rent_number(http, service=service)
            if len(phone) != 11 or not phone.startswith("1"):
                logger = getattr(self.module, "logger", None)
                if logger is not None:
                    logger.warning(
                        "[SMS:Getatext] 拒绝不合规 US 号码 len=%s，秒取消换号 activation_id=%s",
                        len(phone),
                        activation_id,
                    )
                self.cancel(activation_id, http=http, background=True)
                raise self.adapter._no_numbers_error(
                    f"Getatext 返回不合规 US 号码 (len={len(phone)})"
                )
            acquired = getattr(self.module, "_ACQUIRED_AT", None)
            if isinstance(acquired, dict):
                acquired[activation_id] = time.time()
            logger = getattr(self.module, "logger", None)
            if logger is not None:
                logger.info(
                    "[SMS:Getatext] acquired country=US price=%s action=rent-a-number activation_id=%s",
                    price,
                    activation_id,
                )
            return activation_id, phone
        finally:
            if own_http:
                try:
                    http.close()
                except Exception:
                    pass

    def set_status(self, activation_id: Any, status: int, http: Any = None) -> str:
        if int(status) == 8:
            self.cancel(activation_id, http=http, background=False)
            return "ACCESS_CANCEL"
        return "ACCESS_READY"

    def complete(self, activation_id: Any, http: Any = None) -> None:
        acquired = getattr(self.module, "_ACQUIRED_AT", None)
        if isinstance(acquired, dict):
            acquired.pop(str(activation_id), None)
        logger = getattr(self.module, "logger", None)
        if logger is not None:
            logger.info("[SMS:Getatext] completed activation_id=%s", activation_id)

    def cancel(self, activation_id: Any, http: Any = None, background: bool = True) -> None:
        def do_cancel() -> None:
            client = http if (not background and http is not None) else self.module._http()
            own_client = client is not http
            try:
                for attempt in range(2):
                    try:
                        self.adapter.cancel_rental(client, activation_id)
                        acquired = getattr(self.module, "_ACQUIRED_AT", None)
                        if isinstance(acquired, dict):
                            acquired.pop(str(activation_id), None)
                        logger = getattr(self.module, "logger", None)
                        if logger is not None:
                            logger.info("[SMS:Getatext] cancelled activation_id=%s", activation_id)
                        return
                    except Exception as exc:
                        if attempt == 0:
                            time.sleep(3)
                        else:
                            logger = getattr(self.module, "logger", None)
                            if logger is not None:
                                logger.warning("[SMS:Getatext] cancel failed (%s)", type(exc).__name__)
            finally:
                if own_client:
                    try:
                        client.close()
                    except Exception:
                        pass

        if background:
            threading.Thread(
                target=do_cancel,
                name=f"sms-cancel-getatext-{activation_id}",
                daemon=True,
            ).start()
            return
        do_cancel()


_PATCH_LOCK = threading.RLock()


@dataclass
class GetatextSmsPatch:
    module: ModuleType | Any
    original_request: Any
    patched_request: Any
    original_functions: dict[str, Any] = field(default_factory=dict)
    patched_functions: dict[str, Any] = field(default_factory=dict)
    _restored: bool = field(default=False, init=False, repr=False)

    def restore(self) -> None:
        with _PATCH_LOCK:
            if self._restored:
                return
            for name, original in self.original_functions.items():
                if getattr(self.module, name, None) is self.patched_functions.get(name):
                    setattr(self.module, name, original)
            if getattr(self.module, "_request_grizzly", None) is self.patched_request:
                self.module._request_grizzly = self.original_request
            self._restored = True


def install_getatext_sms_patch(sms_provider: ModuleType | Any) -> GetatextSmsPatch:
    """Install Getatext SMS adapter over the upstream sms_provider lifecycle."""

    adapter = GetatextSmsAdapter(
        os.getenv("GETATEXT_API_KEY", ""),
        provider_error=sms_provider.SmsProviderError,
        no_numbers_error=sms_provider.SmsNoNumbersError,
        no_balance_error=sms_provider.SmsNoBalanceError,
    )
    logger = getattr(sms_provider, "logger", None)
    if logger is not None:
        logger.info(
            "[SMS:Getatext] API transport=%s service=%s",
            "proxy" if adapter._proxy_url else "direct",
            adapter._service,
        )

    with _PATCH_LOCK:
        original_request = sms_provider._request_grizzly
        lifecycle_names = ("acquire_number", "set_status", "complete", "cancel")
        original_functions = {
            name: getattr(sms_provider, name)
            for name in lifecycle_names
            if callable(getattr(sms_provider, name, None))
        }
        coordinator = _RuntimeGetatextCoordinator(sms_provider, adapter)

        def getatext_request(http: Any, params: Mapping[str, Any]) -> str:
            return coordinator.request_dispatch(http, params)

        sms_provider._request_grizzly = getatext_request
        patched_functions: dict[str, Any] = {}
        for name in lifecycle_names:
            if name not in original_functions:
                continue
            patched = getattr(coordinator, name)
            patched_functions[name] = patched
            setattr(sms_provider, name, patched)

        return GetatextSmsPatch(
            module=sms_provider,
            original_request=original_request,
            patched_request=getatext_request,
            original_functions=original_functions,
            patched_functions=patched_functions,
        )


__all__ = [
    "GETATEXT_API_BASE",
    "GETATEXT_DEFAULT_SERVICE",
    "GetatextNoBalanceError",
    "GetatextNoNumbersError",
    "GetatextSmsAdapter",
    "GetatextSmsError",
    "GetatextSmsPatch",
    "install_getatext_sms_patch",
]
