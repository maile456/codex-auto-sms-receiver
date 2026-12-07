from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from src.getatext_sms import GetatextSmsAdapter, install_getatext_sms_patch
from src.mailbox_store import MailboxStore


class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _FakeHttp:
    def __init__(self):
        self.calls = []
        self.proxies = {}

    def post(self, url: str, headers=None, data=None):
        body = json.loads(data or "{}")
        self.calls.append(("POST", url, headers, body))
        if url.endswith("/rent-a-number"):
            return _FakeResp(
                201,
                {
                    "id": 98765,
                    "status": "success",
                    "number": "2125550199",
                    "price": "0.09",
                },
            )
        if url.endswith("/rental-status"):
            return _FakeResp(
                200,
                {"id": 98765, "status": "active", "code": "654321", "codes": ["654321"]},
            )
        if url.endswith("/cancel-rental"):
            return _FakeResp(200, {"status": "success"})
        return _FakeResp(404, {"status": "error", "message": "not found"})

    def close(self):
        pass


def test_password_totp_supports_four_dash_separator(tmp_path: Path):
    store = MailboxStore(tmp_path)
    result = store.import_text(
        "password_totp",
        "demo@example.com----MyPass@@123----UCGB7VRCZXB2OXQ4XK4WT6REZ7LR5PMK",
    )
    assert result["parsed"] == 1
    assert result["invalid"] == 0
    secret = store.get_secret(email="demo@example.com")
    assert secret is not None
    assert secret["email"] == "demo@example.com"
    assert secret["password"] == "MyPass@@123"
    assert secret["totp_secret"] == "UCGB7VRCZXB2OXQ4XK4WT6REZ7LR5PMK"


def test_getatext_adapter_rent_poll_cancel():
    http = _FakeHttp()
    adapter = GetatextSmsAdapter("test-key", service="chatgpt", max_price=0.2, proxy_url="")
    activation_id, phone, price = adapter.rent_number(http)
    assert activation_id == "98765"
    assert phone == "12125550199"
    assert price == "0.09"
    assert adapter.rental_status(http, activation_id) == "STATUS_OK:654321"
    cancel_res = adapter.cancel_rental(http, activation_id)
    assert cancel_res["status"] == "success"
    assert http.calls[0][2]["Auth"] == "test-key"
    assert http.calls[0][3] == {"service": "chatgpt", "max_price": 0.2}


def test_install_getatext_sms_patch_and_restore(monkeypatch):
    monkeypatch.setenv("GETATEXT_API_KEY", "test-key")
    http = _FakeHttp()
    fake_mod = SimpleNamespace(
        SmsProviderError=RuntimeError,
        SmsNoNumbersError=RuntimeError,
        SmsNoBalanceError=RuntimeError,
        _ACQUIRED_AT={},
        _http=lambda: http,
        _request_grizzly=lambda *a, **kw: "ORIGINAL",
        acquire_number=lambda *a, **kw: ("orig", "0"),
        set_status=lambda *a, **kw: "ORIG",
        complete=lambda *a, **kw: None,
        cancel=lambda *a, **kw: None,
        logger=None,
    )
    patch = install_getatext_sms_patch(fake_mod)
    try:
        aid, phone = fake_mod.acquire_number()
        assert aid == "98765"
        assert phone == "12125550199"
        assert fake_mod._request_grizzly(http, {"action": "getStatus", "id": aid}) == "STATUS_OK:654321"
        fake_mod.cancel(aid, http=http, background=False)
    finally:
        patch.restore()
    assert fake_mod._request_grizzly(http, {}) == "ORIGINAL"
