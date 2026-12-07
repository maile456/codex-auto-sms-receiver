from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
import threading
from typing import Any

from .sms_retry_policy import (
    RetryAction,
    SmsFailure,
    classify_provider_failure,
    classify_send_failure,
    decide_retry,
)


_PATCH_ATTRIBUTE = "_manager_smart_sms_patch"
_PATCH_LOCK = threading.RLock()
_PROVIDER_ABORT_STATE = threading.local()


class SmartSmsStop(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = str(code)
        super().__init__(f"[smart_sms:{self.code}] {message}")


class TerminalSmsProviderAbort(BaseException):
    def __init__(self, failure: SmsFailure):
        self.failure = failure
        super().__init__(failure.value)


def terminal_provider_abort_enabled() -> bool:
    return bool(getattr(_PROVIDER_ABORT_STATE, "enabled", False))


@contextmanager
def _terminal_provider_abort_scope():
    previous = terminal_provider_abort_enabled()
    _PROVIDER_ABORT_STATE.enabled = True
    try:
        yield
    finally:
        _PROVIDER_ABORT_STATE.enabled = previous


@dataclass
class CodexSmsPatch:
    module: Any
    original: Any
    patched: Any
    original_mfa: Any = None
    patched_mfa: Any = None
    restored: bool = False

    def __enter__(self) -> "CodexSmsPatch":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.restore()

    def restore(self) -> None:
        with _PATCH_LOCK:
            if self.restored:
                return
            if getattr(self.module, "_do_phone_verification", None) is self.patched:
                setattr(self.module, "_do_phone_verification", self.original)
            if (
                self.patched_mfa is not None
                and getattr(self.module, "_submit_mfa_totp", None) is self.patched_mfa
            ):
                setattr(self.module, "_submit_mfa_totp", self.original_mfa)
            if getattr(self.module, _PATCH_ATTRIBUTE, None) is self:
                delattr(self.module, _PATCH_ATTRIBUTE)
            self.restored = True


def _extract_continue_url(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    containers = [payload]
    nested = payload.get("data")
    if isinstance(nested, dict):
        containers.append(nested)
    for container in containers:
        for key in ("continue_url", "continueUrl", "redirect_url", "url"):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        page = container.get("page")
        if isinstance(page, dict):
            page_payload = page.get("payload")
            if isinstance(page_payload, dict):
                val = page_payload.get("url")
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return ""


def _follow_mfa_continue_url(module: Any, session: Any, continue_url: str) -> None:
    if not continue_url or not callable(getattr(session, "get", None)):
        return
    url = continue_url
    if url.startswith("/"):
        url = f"https://auth.openai.com{url}"
    if not url.startswith("https://"):
        return
    try:
        from urllib.parse import urljoin

        current = url
        for hop in range(6):
            if current.startswith(("http://localhost", "http://127.0.0.1")):
                module.logger.info("[Codex] MFA 跟随 continue_url 命中本地回调，停止跳转 hop=%s", hop)
                return
            resp = session.get(current, allow_redirects=False)
            status = int(getattr(resp, "status_code", 0) or 0)
            headers = getattr(resp, "headers", None) or {}
            loc = headers.get("location") or headers.get("Location") or ""
            module.logger.info(
                "[Codex] MFA 跟随 continue_url hop=%s status=%s url=%s",
                hop,
                status,
                current[:120],
            )
            if "/add-phone" in current and status == 200:
                setattr(session, "_codex_add_phone_visited", True)
            if status in {301, 302, 303, 307, 308} and loc:
                next_url = urljoin(current, str(loc).strip())
                if next_url.startswith(("http://localhost", "http://127.0.0.1")):
                    module.logger.info("[Codex] MFA 跟随重定向命中本地回调，停止跳转 hop=%s", hop)
                    return
                current = next_url
                continue
            return
    except Exception as exc:
        module.logger.debug("[Codex] MFA 跟随 continue_url 忽略异常: %s", type(exc).__name__)


def _cancel_without_masking(
    provider: Any,
    activation_id: str | None,
    http: Any,
    logger: Any,
) -> None:
    if not activation_id:
        return
    try:
        provider.cancel(activation_id, http)
    except Exception as exc:
        logger.warning(
            "[Codex] smart_sms cancel failed (%s)",
            type(exc).__name__,
        )


import os
import re
import time


class _HeroFallbackProvider:
    """Lightweight Hero-SMS provider used when Getatext is out of stock or hits HTTP 409."""

    def __init__(
        self,
        base_provider: Any,
        *,
        api_key: str,
        country: str,
        max_price: str,
        logger: Any,
        countries: list[str] | None = None,
        country_max_prices: dict[str, str] | None = None,
    ):
        from src.hero_sms import HeroSmsAdapter

        self._base = base_provider
        parsed_countries: list[str] = []
        for item in (countries or []):
            token = str(item or "").strip()
            if token and token not in parsed_countries:
                parsed_countries.append(token)
        primary = str(country or "").strip()
        if primary and primary not in parsed_countries:
            parsed_countries.insert(0, primary)
        if not parsed_countries:
            parsed_countries = ["54"]
        self._countries = parsed_countries
        self._country = parsed_countries[0]
        self._max_price = str(max_price or "0.13").strip() or "0.13"
        self._country_max_prices = {
            str(k).strip(): str(v).strip()
            for k, v in (country_max_prices or {}).items()
            if str(k).strip() and str(v).strip()
        }
        self._logger = logger
        self._adapter = HeroSmsAdapter(
            api_key,
            provider_error=base_provider.SmsProviderError,
            no_numbers_error=base_provider.SmsNoNumbersError,
            no_balance_error=base_provider.SmsNoBalanceError,
        )

    def acquire_number(self, http: Any) -> tuple[str, str]:
        last_no_numbers: Exception | None = None
        for idx, country_id in enumerate(self._countries):
            country_max = self._country_max_prices.get(country_id, self._max_price)
            try:
                resp = self._adapter.request(
                    http,
                    {
                        "action": "getNumber",
                        "service": "dr",
                        "country": country_id,
                        "maxPrice": country_max,
                    },
                )
            except self._base.SmsNoNumbersError as exc:
                last_no_numbers = exc
                self._logger.info(
                    "[SMS:HeroFallback] country=%s max_price=%s 无可用号码 (%s/%s)",
                    country_id,
                    country_max,
                    idx + 1,
                    len(self._countries),
                )
                continue
            parts = str(resp or "").strip().split(":")
            if len(parts) < 3 or parts[0] != "ACCESS_NUMBER":
                raise self._base.SmsProviderError(
                    f"Hero-SMS unexpected getNumber response: {resp}"
                )
            activation_id = parts[1].strip()
            phone = "".join(ch for ch in parts[2] if ch.isdigit())
            self._country = country_id
            self._logger.info(
                "[SMS:HeroFallback] acquired country=%s max_price=%s activation_id=%s",
                country_id,
                country_max,
                activation_id,
            )
            return activation_id, phone
        if last_no_numbers is not None:
            raise last_no_numbers
        raise self._base.SmsNoNumbersError("Hero-SMS 无可用号码")

    def set_status(self, activation_id: str, status: int, http: Any = None) -> None:
        if http is None:
            return
        self._adapter.request(
            http,
            {"action": "setStatus", "id": activation_id, "status": int(status)},
        )

    def wait_for_sms_code(self, activation_id: str, http: Any) -> str:
        timeout = 120
        try:
            timeout = max(30, int(os.getenv("SMS_TIMEOUT", "120") or 120))
        except ValueError:
            timeout = 120
        started = time.monotonic()
        deadline = started + timeout
        round_no = 0
        while time.monotonic() < deadline:
            round_no += 1
            text = str(
                self._adapter.request(
                    http, {"action": "getStatus", "id": activation_id}
                )
                or ""
            ).strip()
            if text.startswith("STATUS_OK:"):
                raw_code = text.split(":", 1)[1].strip()
                m = re.search(r"\b(\d{4,8})\b", raw_code)
                code = m.group(1) if m else raw_code
                self._logger.info(
                    "[SMS:HeroFallback] 第 %s 轮收到验证码 activation_id=%s",
                    round_no,
                    activation_id,
                )
                return code
            if text in {"STATUS_CANCEL", "NO_ACTIVATION"}:
                raise self._base.SmsProviderError(f"Hero-SMS activation cancelled: {text}")
            remaining = max(0, int(deadline - time.monotonic()))
            if remaining <= 0:
                break
            poll_interval = 2 if (time.monotonic() - started) < 15 else 4
            time.sleep(min(poll_interval, remaining))
        raise self._base.SmsCodeTimeout(f"Hero-SMS 等待验证码超时 activation_id={activation_id}")

    def complete(self, activation_id: str, http: Any) -> None:
        self.set_status(activation_id, 6, http=http)

    def cancel(self, activation_id: str, http: Any) -> None:
        self.set_status(activation_id, 8, http=http)


def _hero_409_fallback_enabled() -> bool:
    flag = str(os.getenv("SMS_FALLBACK_HERO_ON_409", "") or "").strip().lower()
    return flag in {"1", "true", "yes", "on"} and bool(
        str(os.getenv("HERO_SMS_API_KEY", "") or "").strip()
    )


def _hero_no_numbers_fallback_enabled() -> bool:
    flag = str(os.getenv("SMS_FALLBACK_HERO_ON_NO_NUMBERS", "1") or "1").strip().lower()
    return flag not in {"0", "false", "no", "off"} and bool(
        str(os.getenv("HERO_SMS_API_KEY", "") or "").strip()
    )


def _hero_fallback_country_max_prices() -> dict[str, str]:
    raw = str(os.getenv("HERO_SMS_COUNTRY_MAX_PRICES", "") or "").strip()
    if not raw:
        return {}
    result: dict[str, str] = {}
    for entry in re.split(r"[,\s;，；]+", raw):
        token = entry.strip()
        if not token or ":" not in token:
            continue
        cid, price = token.split(":", 1)
        cid = cid.strip()
        price = price.strip()
        if cid.isdigit() and price:
            result[str(int(cid))] = price
    return result


def _hero_fallback_countries_and_price() -> tuple[list[str], str]:
    raw_list = (
        str(os.getenv("HERO_SMS_COUNTRIES", "") or "").strip()
        or str(os.getenv("SMS_FALLBACK_HERO_COUNTRY", "") or "").strip()
        or str(os.getenv("HERO_SMS_COUNTRY", "") or "").strip()
        or str(os.getenv("SMS_COUNTRY", "") or "").strip()
        or "54"
    )
    countries: list[str] = []
    for token in re.split(r"[,\s;]+", raw_list):
        token = token.strip()
        if token and token not in countries:
            countries.append(token)
    if not countries:
        countries = ["54"]
    max_price = (
        str(os.getenv("HERO_SMS_MAX_PRICE", "") or "").strip()
        or str(os.getenv("SMS_FALLBACK_HERO_MAX_PRICE", "") or "").strip()
        or "0.15"
    )
    return countries, max_price


def _configured_attempt_limits() -> dict[SmsFailure, int] | None:
    overrides: dict[SmsFailure, int] = {}
    mapping = {
        "SMS_RETRY_FRAUD_GUARD": SmsFailure.FRAUD_GUARD,
        "SMS_RETRY_UNKNOWN_SEND": SmsFailure.UNKNOWN_SEND,
        "SMS_RETRY_NUMBER_IN_USE": SmsFailure.NUMBER_IN_USE,
        "SMS_RETRY_NUMBER_REJECTED": SmsFailure.NUMBER_REJECTED,
        "SMS_RETRY_SMS_TIMEOUT": SmsFailure.SMS_TIMEOUT,
    }
    for env_key, failure in mapping.items():
        raw = str(os.getenv(env_key, "") or "").strip()
        if not raw:
            continue
        try:
            value = int(raw)
        except ValueError:
            continue
        if value >= 1:
            overrides[failure] = min(10, value)
    return overrides or None


def _retry_or_stop(
    module: Any,
    failure: SmsFailure,
    counters: Counter[SmsFailure],
    total_attempts: int,
    max_attempts: int,
) -> None:
    counters[failure] += 1
    decision = decide_retry(
        failure,
        occurrence=counters[failure],
        total_attempts=total_attempts,
        max_attempts=max_attempts,
        attempt_limits=_configured_attempt_limits(),
    )
    module.logger.warning(
        "[Codex] add-phone/send 未成功 reason=smart_sms smart_sms_code=%s",
        failure.value,
    )
    module.logger.warning(
        "[Codex] smart_sms reason=%s action=%s message=%s",
        failure.value,
        decision.action.value,
        decision.message,
    )
    if decision.action is RetryAction.STOP:
        raise SmartSmsStop(decision.code, decision.message)
    module._sleep_before_phone_retry(total_attempts, max_attempts)


def _provider_display_name(provider_name: str = "") -> str:
    lowered = str(provider_name or "").strip().lower()
    if "getatext" in lowered:
        return "Getatext"
    return "HeroSMS"


def _stop_for_provider_failure(
    failure: SmsFailure,
    provider_name: str = "",
) -> SmartSmsStop:
    label = _provider_display_name(provider_name)
    messages = {
        SmsFailure.NO_NUMBERS: f"{label} 无可用号码：已扫描配置队列，停止任务",
        SmsFailure.NO_BALANCE: f"{label} 余额不足：停止当前账号任务",
        SmsFailure.BAD_KEY: f"{label} API Key 无效：停止当前账号任务",
    }
    return SmartSmsStop(failure.value, messages[failure])


def _managed_phone_verification(module: Any, session: Any) -> None:
    provider = module.sms_provider
    http = provider._http()
    try:
        max_attempts = max(
            1,
            int(getattr(module._cfg, "SMS_MAX_RETRIES", 1) or 1),
        )
    except (TypeError, ValueError):
        max_attempts = 1
    counters: Counter[SmsFailure] = Counter()
    session_proxies = getattr(session, "proxies", None)
    if session_proxies:
        module.logger.info("[Codex] 当前接码会话代理: %s", session_proxies)
    if callable(getattr(session, "get", None)) and not getattr(session, "_codex_add_phone_visited", False):
        try:
            page_resp = session.get("https://auth.openai.com/add-phone", allow_redirects=True)
            module.logger.info(
                "[Codex] 预访 add-phone 页面 status=%s url=%s",
                getattr(page_resp, "status_code", "-"),
                str(getattr(page_resp, "url", "") or "")[:120],
            )
        except Exception as exc:
            module.logger.debug("[Codex] 预访 add-phone 页面忽略异常: %s", type(exc).__name__)

    active_provider: Any = provider
    active_provider_name = str(module._sms_provider_name() or "").strip().lower()
    hero_fallback_used = False

    try:
        attempt = 0
        while attempt < max_attempts:
            attempt += 1
            activation_id: str | None = None
            try:
                with _terminal_provider_abort_scope():
                    activation_id, phone = active_provider.acquire_number(http)
                module.logger.info(
                    "[Codex] 手机号验证尝试 %s/%s provider=%s activation_id=%s",
                    attempt,
                    max_attempts,
                    active_provider_name,
                    activation_id,
                )

                send_response = module._post_json(
                    session,
                    "https://auth.openai.com/api/accounts/add-phone/send",
                    {"phone_number": f"+{phone}", "channel": "sms"},
                    referer="https://auth.openai.com/add-phone",
                )
                send_text = module._response_text(send_response)
                upstream_reason = module._phone_failure_reason(
                    send_text,
                    send_response.status_code,
                )
                failure = classify_send_failure(
                    send_text,
                    send_response.status_code,
                    upstream_reason,
                )
                if failure is not None:
                    err_code = ""
                    err_type = ""
                    err_msg = ""
                    err_keys: list[str] = []
                    try:
                        parsed_err = _resp_json(send_response)
                        if isinstance(parsed_err, dict):
                            err_keys = [str(k) for k in list(parsed_err.keys())[:8]]
                            err_obj = parsed_err.get("error")
                            if isinstance(err_obj, dict):
                                err_code = str(err_obj.get("code") or "")[:64]
                                err_type = str(err_obj.get("type") or "")[:64]
                                err_msg = str(err_obj.get("message") or "")[:160]
                            elif isinstance(err_obj, str):
                                err_msg = err_obj[:160]
                            if not err_code and isinstance(parsed_err.get("code"), str):
                                err_code = str(parsed_err.get("code") or "")[:64]
                            if not err_msg:
                                for key in ("message", "detail", "reason"):
                                    val = parsed_err.get(key)
                                    if isinstance(val, str) and val.strip():
                                        err_msg = val.strip()[:160]
                                        break
                    except Exception:
                        pass
                    if phone:
                        err_msg = err_msg.replace(str(phone), "[REDACTED]")
                    module.logger.warning(
                        "[Codex] add-phone/send 详情 status=%s upstream_reason=%s keys=%s err_type=%s err_code=%s err_msg=%s",
                        send_response.status_code,
                        upstream_reason or "-",
                        err_keys or "-",
                        err_type or "-",
                        err_code or "-",
                        err_msg or "-",
                    )
                    _cancel_without_masking(
                        active_provider,
                        activation_id,
                        http,
                        module.logger,
                    )
                    activation_id = None
                    _retry_or_stop(
                        module,
                        failure,
                        counters,
                        attempt,
                        max_attempts,
                    )
                    continue

                active_provider.set_status(activation_id, 1, http=http)
                module.logger.info(
                    "[Codex] 短信已发送，开始轮询验证码 activation_id=%s",
                    activation_id,
                )
                sms_code = active_provider.wait_for_sms_code(activation_id, http)

                validate_response = module._post_json(
                    session,
                    "https://auth.openai.com/api/accounts/phone-otp/validate",
                    {"code": sms_code},
                    referer="https://auth.openai.com/phone-verification",
                )
                validate_text = module._response_text(validate_response)
                validate_upstream_reason = module._phone_failure_reason(
                    validate_text,
                    validate_response.status_code,
                )
                validate_failure = classify_send_failure(
                    validate_text,
                    validate_response.status_code,
                    validate_upstream_reason,
                )
                if validate_response.status_code != 200 or validate_failure is not None:
                    terminal_validation_failure = (
                        validate_failure
                        if validate_failure
                        in {
                            SmsFailure.FRAUD_GUARD,
                            SmsFailure.PHONE_RATE_LIMITED,
                        }
                        else SmsFailure.OTP_REJECTED
                    )
                    _cancel_without_masking(
                        active_provider,
                        activation_id,
                        http,
                        module.logger,
                    )
                    activation_id = None
                    _retry_or_stop(
                        module,
                        terminal_validation_failure,
                        counters,
                        attempt,
                        max_attempts,
                    )
                    continue

                active_provider.complete(activation_id, http)
                activation_id = None
                setattr(module, "_manager_phone_verified", True)
                module.logger.info("[Codex] 手机号验证通过")
                resp_json_fn = getattr(module, "_resp_json", None)
                if callable(resp_json_fn):
                    return resp_json_fn(validate_response)
                try:
                    data = validate_response.json()
                    return data if isinstance(data, dict) else {}
                except Exception:
                    return {}

            except SmartSmsStop:
                raise
            except TerminalSmsProviderAbort as exc:
                _cancel_without_masking(
                    active_provider,
                    activation_id,
                    http,
                    module.logger,
                )
                raise _stop_for_provider_failure(exc.failure, active_provider_name)
            except provider.SmsNoNumbersError:
                _cancel_without_masking(
                    active_provider,
                    activation_id,
                    http,
                    module.logger,
                )
                activation_id = None
                if (
                    active_provider_name == "getatext"
                    and not hero_fallback_used
                    and _hero_no_numbers_fallback_enabled()
                ):
                    countries, max_price = _hero_fallback_countries_and_price()
                    active_provider = _HeroFallbackProvider(
                        provider,
                        api_key=str(os.getenv("HERO_SMS_API_KEY", "") or "").strip(),
                        country=countries[0],
                        countries=countries,
                        max_price=max_price,
                        country_max_prices=_hero_fallback_country_max_prices(),
                        logger=module.logger,
                    )
                    active_provider_name = "hero"
                    hero_fallback_used = True
                    attempt = max(0, attempt - 1)
                    module.logger.warning(
                        "[Codex] Getatext 暂无可用号码，自动无缝回退 HeroSMS（countries=%s max_price=%s）",
                        ",".join(countries),
                        max_price,
                    )
                    continue
                raise _stop_for_provider_failure(SmsFailure.NO_NUMBERS, active_provider_name)
            except provider.SmsNoBalanceError:
                _cancel_without_masking(
                    active_provider,
                    activation_id,
                    http,
                    module.logger,
                )
                raise _stop_for_provider_failure(SmsFailure.NO_BALANCE, active_provider_name)
            except provider.SmsCodeTimeout:
                _cancel_without_masking(
                    active_provider,
                    activation_id,
                    http,
                    module.logger,
                )
                activation_id = None
                _retry_or_stop(
                    module,
                    SmsFailure.SMS_TIMEOUT,
                    counters,
                    attempt,
                    max_attempts,
                )
                continue
            except provider.SmsProviderError as exc:
                _cancel_without_masking(
                    active_provider,
                    activation_id,
                    http,
                    module.logger,
                )
                activation_id = None
                failure = classify_provider_failure(str(exc))
                if (
                    failure is SmsFailure.NO_NUMBERS
                    and active_provider_name == "getatext"
                    and not hero_fallback_used
                    and _hero_no_numbers_fallback_enabled()
                ):
                    countries, max_price = _hero_fallback_countries_and_price()
                    active_provider = _HeroFallbackProvider(
                        provider,
                        api_key=str(os.getenv("HERO_SMS_API_KEY", "") or "").strip(),
                        country=countries[0],
                        countries=countries,
                        max_price=max_price,
                        country_max_prices=_hero_fallback_country_max_prices(),
                        logger=module.logger,
                    )
                    active_provider_name = "hero"
                    hero_fallback_used = True
                    attempt = max(0, attempt - 1)
                    module.logger.warning(
                        "[Codex] Getatext 暂无可用号码，自动无缝回退 HeroSMS（countries=%s max_price=%s）",
                        ",".join(countries),
                        max_price,
                    )
                    continue
                if failure in {
                    SmsFailure.NO_NUMBERS,
                    SmsFailure.NO_BALANCE,
                    SmsFailure.BAD_KEY,
                }:
                    raise _stop_for_provider_failure(failure, active_provider_name)
                _retry_or_stop(
                    module,
                    failure,
                    counters,
                    attempt,
                    max_attempts,
                )
                continue
            except Exception:
                _cancel_without_masking(
                    active_provider,
                    activation_id,
                    http,
                    module.logger,
                )
                raise

        raise SmartSmsStop(
            SmsFailure.UNKNOWN_SEND.value,
            "短信验证达到配置总上限：停止当前账号任务",
        )
    finally:
        http.close()


def install_codex_sms_overlay(codex_oauth: Any) -> CodexSmsPatch:
    with _PATCH_LOCK:
        existing = getattr(codex_oauth, _PATCH_ATTRIBUTE, None)
        if isinstance(existing, CodexSmsPatch) and not existing.restored:
            return existing

        required = (
            "_do_phone_verification",
            "_post_json",
            "_response_text",
            "_phone_failure_reason",
            "_sleep_before_phone_retry",
            "_sms_provider_name",
            "_cfg",
            "sms_provider",
            "logger",
        )
        missing = [name for name in required if not hasattr(codex_oauth, name)]
        if missing:
            raise RuntimeError(
                "智能接码覆盖不兼容，缺少上游接口: " + ", ".join(missing)
            )

        provider_required = (
            "_http",
            "acquire_number",
            "cancel",
            "set_status",
            "wait_for_sms_code",
            "complete",
            "SmsProviderError",
            "SmsNoNumbersError",
            "SmsNoBalanceError",
            "SmsCodeTimeout",
        )
        provider_missing = [
            name
            for name in provider_required
            if not hasattr(codex_oauth.sms_provider, name)
        ]
        if provider_missing:
            raise RuntimeError(
                "智能接码覆盖不兼容，缺少短信接口: "
                + ", ".join(provider_missing)
            )

        original = codex_oauth._do_phone_verification

        def patched(session: Any) -> Any:
            return _managed_phone_verification(codex_oauth, session)

        original_mfa = getattr(codex_oauth, "_submit_mfa_totp", None)
        patched_mfa = None
        if callable(original_mfa):
            def _wrapped_mfa(session: Any, *args: Any, **kwargs: Any) -> Any:
                payload = original_mfa(session, *args, **kwargs)
                continue_url = _extract_continue_url(payload)
                if continue_url:
                    _follow_mfa_continue_url(codex_oauth, session, continue_url)
                return payload

            patched_mfa = _wrapped_mfa

        patch = CodexSmsPatch(
            module=codex_oauth,
            original=original,
            patched=patched,
            original_mfa=original_mfa,
            patched_mfa=patched_mfa,
        )
        codex_oauth._do_phone_verification = patched
        if patched_mfa is not None:
            codex_oauth._submit_mfa_totp = patched_mfa
        setattr(codex_oauth, _PATCH_ATTRIBUTE, patch)
        return patch


__all__ = [
    "CodexSmsPatch",
    "SmartSmsStop",
    "TerminalSmsProviderAbort",
    "install_codex_sms_overlay",
    "terminal_provider_abort_enabled",
]
