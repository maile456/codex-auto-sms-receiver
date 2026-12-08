"""Proxy pool & built-in two-hop proxy chain routes extracted from webapp.py."""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import requests
from flask import Blueprint, jsonify, request

_ENV_WRITE_LOCK = threading.RLock()


def _write_env_proxy_pool(env_path: Path, new_val: str) -> None:
    with _ENV_WRITE_LOCK:
        lines = (
            env_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if env_path.is_file()
            else []
        )
        updated = False
        out: list[str] = []
        for line in lines:
            if line.startswith("PROXY_POOL="):
                out.append(f"PROXY_POOL={new_val}")
                updated = True
            else:
                out.append(line)
        if not updated:
            out.append(f"PROXY_POOL={new_val}")
        env_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = env_path.parent / f".{env_path.name}.{secrets.token_hex(6)}.tmp"
        tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
        os.replace(tmp, env_path)
        os.environ["PROXY_POOL"] = new_val


def create_proxy_blueprint(
    *,
    settings: Any,
    sms_config_store: Any,
    proxy_chain_manager: Any,
    sensitive_access_allowed: Callable[[], bool],
) -> Blueprint:
    bp = Blueprint("proxy_routes", __name__)

    @bp.post("/api/proxy-pool/probe")
    def probe_proxy_pool():
        if not sensitive_access_allowed():
            return jsonify({"ok": False, "error": "代理测活仅允许在已鉴权或本机 WebUI 执行"}), 403
        cfg = sms_config_store.snapshot()
        raw = str(cfg.get("proxy_pool") or "").strip()
        proxies: list[str] = []
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    proxies = [
                        str(x).strip()
                        for x in parsed
                        if str(x).strip() and "://" in str(x)
                    ]
            except Exception:
                proxies = []
        if not proxies and raw:
            for line in raw.splitlines():
                for part in line.split(","):
                    item = part.strip().strip('"').strip("'")
                    if item and "://" in item:
                        proxies.append(item)
        if not proxies:
            return jsonify({"ok": True, "total": 0, "healthy": 0, "dead": 0, "items": []})

        def _probe_one(proxy_url: str) -> dict[str, Any]:
            t0 = time.monotonic()
            sess = requests.Session()
            try:
                resp = sess.get(
                    "http://ip-api.com/json?fields=status,countryCode,city,query",
                    proxies={"http": proxy_url, "https": proxy_url},
                    timeout=6,
                )
                ms = int((time.monotonic() - t0) * 1000)
                if resp.status_code == 200:
                    d = resp.json()
                    if d.get("status") == "success":
                        return {
                            "proxy": proxy_url,
                            "ok": True,
                            "latency_ms": ms,
                            "ip": str(d.get("query") or ""),
                            "country": str(d.get("countryCode") or ""),
                            "city": str(d.get("city") or ""),
                            "error": "",
                        }
                return {
                    "proxy": proxy_url,
                    "ok": False,
                    "latency_ms": ms,
                    "ip": "",
                    "country": "",
                    "city": "",
                    "error": f"HTTP {resp.status_code}",
                }
            except Exception as exc:
                ms = int((time.monotonic() - t0) * 1000)
                return {
                    "proxy": proxy_url,
                    "ok": False,
                    "latency_ms": ms,
                    "ip": "",
                    "country": "",
                    "city": "",
                    "error": type(exc).__name__,
                }
            finally:
                sess.close()

        with ThreadPoolExecutor(max_workers=min(12, len(proxies))) as pool:
            items = list(pool.map(_probe_one, proxies))
        healthy = sum(1 for item in items if item["ok"])
        return jsonify(
            {
                "ok": True,
                "total": len(items),
                "healthy": healthy,
                "dead": len(items) - healthy,
                "items": items,
            }
        )

    @bp.post("/api/proxy-pool/prune")
    def prune_proxy_pool():
        if not sensitive_access_allowed():
            return jsonify({"ok": False, "error": "代理配置仅允许在已鉴权或本机 WebUI 修改"}), 403
        data = request.get_json(silent=True) or {}
        raw_list = data.get("healthy_proxies") if isinstance(data, dict) else None
        if not isinstance(raw_list, list):
            return jsonify({"ok": False, "error": "缺少 healthy_proxies 列表"}), 400
        cleaned = [
            str(item).strip()
            for item in raw_list
            if isinstance(item, str)
            and str(item).strip().startswith(("http://", "https://", "socks5://", "socks5h://"))
        ]
        if not cleaned:
            return jsonify({"ok": False, "error": "没有可保留的健康代理节点"}), 400
        new_val = json.dumps(cleaned, ensure_ascii=False)
        try:
            _write_env_proxy_pool(settings.project_root / ".env", new_val)
        except OSError as exc:
            return jsonify({"ok": False, "error": f"写入 .env 失败：{exc}"}), 500
        return jsonify({"ok": True, "count": len(cleaned), "proxy_pool": new_val})

    @bp.get("/api/proxy-chain")
    def get_proxy_chain():
        if not sensitive_access_allowed():
            return jsonify({"ok": False, "error": "链式代理配置仅允许在已鉴权或本机 WebUI 查看"}), 403
        return jsonify({"ok": True, "chain": proxy_chain_manager.status()})

    @bp.post("/api/proxy-chain")
    def save_proxy_chain():
        if not sensitive_access_allowed():
            return jsonify({"ok": False, "error": "链式代理配置仅允许在已鉴权或本机 WebUI 修改"}), 403
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "无效的请求格式"}), 400
        enabled = bool(data.get("enabled", True))
        first_hop = str(data.get("first_hop") or "").strip()
        base_port = data.get("base_port", 31200)
        upstreams = data.get("upstreams", "")
        apply_to_pool = bool(data.get("apply_to_pool", True))
        try:
            chain_state = proxy_chain_manager.configure(
                enabled=enabled,
                first_hop=first_hop,
                base_port=base_port,
                upstreams=upstreams,
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

        new_pool_val = None
        if enabled and apply_to_pool and chain_state.get("local_proxies"):
            new_pool_val = json.dumps(chain_state["local_proxies"], ensure_ascii=False)
            try:
                _write_env_proxy_pool(settings.project_root / ".env", new_pool_val)
            except OSError as exc:
                return (
                    jsonify(
                        {
                            "ok": False,
                            "error": f"链式代理已启动，但写入 PROXY_POOL 失败：{exc}",
                            "chain": chain_state,
                        }
                    ),
                    500,
                )
        return jsonify({"ok": True, "chain": chain_state, "proxy_pool": new_pool_val})

    return bp
