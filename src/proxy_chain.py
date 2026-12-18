"""Built-in two-hop HTTP proxy chain manager (Client -> First Hop -> Residential Upstream).

Allows users on restricted networks (e.g. domestic servers or local Clash/Mihomo)
to route residential/ISP upstream proxies through a first-hop HTTP proxy without
external scripts or manual port forwarding.
"""
from __future__ import annotations

import asyncio
import atexit
import base64
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

LOGGER = logging.getLogger("proxy_chain")

DEFAULT_BASE_PORT = 31200
MAX_CHAIN_UPSTREAMS = 50


def normalize_proxy_entry(raw: str) -> str:
    """Normalize common proxy formats into 'http://[user:pass@]host:port'."""

    text = str(raw or "").strip().strip('"').strip("'")
    if not text or text.startswith("#"):
        return ""
    if "://" in text:
        parsed = urlparse(text)
        if not parsed.hostname or not parsed.port:
            raise ValueError(f"代理格式无效: {text[:80]}")
        scheme = (parsed.scheme or "http").lower()
        if scheme not in {"http", "https"}:
            raise ValueError(f"链式转发仅支持 http/https 代理: {scheme}")
        auth = ""
        if parsed.username is not None:
            pwd = parsed.password or ""
            auth = f"{parsed.username}:{pwd}@"
        return f"http://{auth}{parsed.hostname}:{parsed.port}"

    # user:pass@host:port
    if "@" in text:
        creds, _, hostport = text.rpartition("@")
        host, sep, port = hostport.rpartition(":")
        if not sep or not host or not port.isdigit():
            raise ValueError(f"代理格式无效: {text[:80]}")
        return f"http://{creds}@{host}:{int(port)}"

    parts = text.split(":")
    # host:port
    if len(parts) == 2 and parts[0] and parts[1].isdigit():
        return f"http://{parts[0]}:{int(parts[1])}"
    # host:port:user:pass
    if len(parts) == 4 and parts[0] and parts[1].isdigit():
        return f"http://{parts[2]}:{parts[3]}@{parts[0]}:{int(parts[1])}"
    raise ValueError(f"无法识别的代理格式: {text[:80]}")


def parse_proxy_lines(value: Any) -> list[str]:
    """Parse newline/comma/JSON-array proxy inputs into deduplicated normalized URLs."""

    raw_items: list[str] = []
    if isinstance(value, (list, tuple)):
        raw_items = [str(item or "") for item in value]
    else:
        text = str(value or "").strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                loaded = json.loads(text)
                if isinstance(loaded, list):
                    raw_items = [str(item or "") for item in loaded]
            except json.JSONDecodeError:
                pass
        if not raw_items:
            raw_items = re.split(r"[\r\n,;]+", text)

    result: list[str] = []
    for item in raw_items:
        normalized = normalize_proxy_entry(item)
        if normalized and normalized not in result:
            result.append(normalized)
        if len(result) > MAX_CHAIN_UPSTREAMS:
            raise ValueError(f"链式代理最多支持 {MAX_CHAIN_UPSTREAMS} 条上游节点")
    return result


def mask_proxy_url(url: str) -> str:
    try:
        parsed = urlparse(url)
        if not parsed.hostname:
            return url
        port = f":{parsed.port}" if parsed.port else ""
        if parsed.username:
            user = parsed.username
            short_user = user if len(user) <= 12 else f"{user[:6]}…{user[-4:]}"
            return f"{parsed.scheme}://{short_user}:***@{parsed.hostname}{port}"
        return f"{parsed.scheme}://{parsed.hostname}{port}"
    except Exception:
        return url


def _split_upstream(url: str) -> tuple[str, int, str]:
    parsed = urlparse(url)
    host = str(parsed.hostname or "")
    port = int(parsed.port or 80)
    auth_header = ""
    if parsed.username is not None:
        creds = f"{parsed.username}:{parsed.password or ''}"
        token = base64.b64encode(creds.encode("utf-8")).decode("ascii")
        auth_header = f"Proxy-Authorization: Basic {token}\r\n"
    return host, port, auth_header


def _split_hop(url: str) -> tuple[str, int, str] | None:
    if not url:
        return None
    return _split_upstream(url)


_HOP_COOLDOWN_SECONDS = 60.0
_HOP_PROBE_INTERVAL_SECONDS = 30.0
_PIPE_IDLE_TIMEOUT = 300.0
_HOP_COOLDOWN_UNTIL: dict[tuple[str, int], float] = {}
_HOP_HEALTH: dict[tuple[str, int], dict[str, Any]] = {}


def _hop_key(hop: tuple[str, int, str]) -> tuple[str, int]:
    return (hop[0], hop[1])


def _is_hop_in_cooldown(hop: tuple[str, int, str] | None) -> bool:
    if hop is None:
        return False
    until = _HOP_COOLDOWN_UNTIL.get(_hop_key(hop), 0.0)
    return until > time.monotonic()


def _mark_hop_failed(hop: tuple[str, int, str] | None, error: str = "") -> None:
    if hop is not None:
        key = _hop_key(hop)
        now = time.monotonic()
        _HOP_COOLDOWN_UNTIL[key] = now + _HOP_COOLDOWN_SECONDS
        rec = _HOP_HEALTH.setdefault(
            key,
            {"healthy": False, "ewma_ms": None, "consecutive_failures": 0, "last_probe_at": 0.0, "last_error": ""},
        )
        rec["healthy"] = False
        rec["consecutive_failures"] = int(rec.get("consecutive_failures") or 0) + 1
        rec["last_probe_at"] = time.time()
        if error:
            rec["last_error"] = error[:120]


def _mark_hop_ok(hop: tuple[str, int, str] | None, latency_ms: float | None = None) -> None:
    if hop is not None:
        key = _hop_key(hop)
        _HOP_COOLDOWN_UNTIL.pop(key, None)
        rec = _HOP_HEALTH.setdefault(
            key,
            {"healthy": True, "ewma_ms": None, "consecutive_failures": 0, "last_probe_at": 0.0, "last_error": ""},
        )
        rec["healthy"] = True
        rec["consecutive_failures"] = 0
        rec["last_probe_at"] = time.time()
        rec["last_error"] = ""
        if latency_ms is not None and latency_ms >= 0:
            prev = rec.get("ewma_ms")
            rec["ewma_ms"] = round(latency_ms if prev is None else (0.3 * latency_ms + 0.7 * float(prev)), 1)


def _sort_hops_by_health(
    hop_pool: list[tuple[str, int, str] | None],
    hop_offset: int,
) -> list[tuple[str, int, str] | None]:
    """Order healthy hops by lowest EWMA latency first, cooling hops last."""
    rotated = [
        hop_pool[(hop_offset + idx) % len(hop_pool)]
        for idx in range(len(hop_pool))
    ]
    if len(rotated) <= 1:
        return rotated

    def _rank(item: tuple[int, tuple[str, int, str] | None]) -> tuple[int, float, int]:
        idx, hop = item
        if hop is None:
            return (0, 0.0, idx)
        cooling = 1 if _is_hop_in_cooldown(hop) else 0
        rec = _HOP_HEALTH.get(_hop_key(hop))
        ewma = float(rec["ewma_ms"]) if rec and rec.get("ewma_ms") is not None else 500.0
        return (cooling, ewma, idx)

    return [hop for _, hop in sorted(enumerate(rotated), key=_rank)]


async def _probe_single_hop(hop: tuple[str, int, str], timeout: float = 4.0) -> tuple[bool, float, str]:
    t0 = time.monotonic()
    writer: asyncio.StreamWriter | None = None
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(hop[0], hop[1]), timeout=timeout)
        ms = (time.monotonic() - t0) * 1000.0
        _mark_hop_ok(hop, latency_ms=ms)
        return True, ms, ""
    except Exception as exc:
        ms = (time.monotonic() - t0) * 1000.0
        err = type(exc).__name__
        _mark_hop_failed(hop, error=err)
        return False, ms, err
    finally:
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass


def _is_http_200(status_line: str) -> bool:
    parts = status_line.strip().split()
    return len(parts) >= 2 and parts[0].upper().startswith("HTTP/") and parts[1] == "200"


async def _read_head(
    reader: asyncio.StreamReader,
    limit: int = 65536,
    timeout: float = 30.0,
) -> bytes:
    data = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
    if len(data) > limit:
        raise ValueError("HTTP header too large")
    return data


async def _open_through_hop(
    hop: tuple[str, int, str],
    target: str,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(hop[0], hop[1]),
        timeout=8,
    )
    writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{hop[2]}\r\n".encode())
    await writer.drain()
    head = await _read_head(reader, timeout=8)
    status = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    if not _is_http_200(status):
        writer.close()
        raise ConnectionError(f"first-hop CONNECT failed: {status}")
    return reader, writer


async def _handshake_upstream(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    target: str,
    auth_header: str,
) -> None:
    writer.write(
        f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{auth_header}\r\n".encode()
    )
    await writer.drain()
    head = await _read_head(reader, timeout=10)
    status = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    if not _is_http_200(status):
        raise ConnectionError(f"upstream CONNECT failed: {status}")


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await asyncio.wait_for(reader.read(65536), timeout=_PIPE_IDLE_TIMEOUT)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (
        ConnectionResetError,
        BrokenPipeError,
        asyncio.IncompleteReadError,
        asyncio.TimeoutError,
        OSError,
    ):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _handle_client(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    hops: list[tuple[str, int, str] | None],
    hop_offset: int,
    upstream: tuple[str, int, str],
) -> None:
    try:
        head = await _read_head(client_reader)
    except Exception:
        client_writer.close()
        return

    up_reader: asyncio.StreamReader | None = None
    up_writer: asyncio.StreamWriter | None = None
    try:
        first_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        method, _, rest = first_line.partition(" ")
        target = rest.split(" ")[0]
        is_connect = method.upper() == "CONNECT"
        connect_target = ""
        if is_connect:
            host, _, port = target.rpartition(":")
            if not host:
                host, port = target, "443"
            connect_target = f"{host}:{port}"

        hop_pool = hops or [None]
        ordered_hops = _sort_hops_by_health(hop_pool, hop_offset)
        max_attempts = min(3, max(2, len(ordered_hops)))
        last_exc: Exception | None = None
        for attempt_idx in range(max_attempts):
            hop = ordered_hops[attempt_idx % len(ordered_hops)]
            cand_writer: asyncio.StreamWriter | None = None
            hop_connected = False
            hop_t0 = time.monotonic()
            try:
                if hop is not None:
                    cand_reader, cand_writer = await _open_through_hop(
                        hop, f"{upstream[0]}:{upstream[1]}"
                    )
                    hop_connected = True
                else:
                    cand_reader, cand_writer = await asyncio.wait_for(
                        asyncio.open_connection(upstream[0], upstream[1]),
                        timeout=15,
                    )

                if is_connect:
                    await _handshake_upstream(
                        cand_reader, cand_writer, connect_target, upstream[2]
                    )
                _mark_hop_ok(hop, latency_ms=(time.monotonic() - hop_t0) * 1000.0)
                up_reader, up_writer = cand_reader, cand_writer
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if hop is not None and (
                    not hop_connected
                    or isinstance(exc, (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionResetError))
                ):
                    _mark_hop_failed(hop, error=type(exc).__name__)
                if cand_writer is not None:
                    try:
                        cand_writer.close()
                    except Exception:
                        pass
                if attempt_idx + 1 < max_attempts:
                    await asyncio.sleep(0.3)

        if last_exc is not None or up_reader is None or up_writer is None:
            raise last_exc or ConnectionError("all proxy chain hops failed")

        if is_connect:
            client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await client_writer.drain()
        else:
            auth = upstream[2].encode()
            forwarded = (
                head.replace(b"\r\n\r\n", b"\r\n" + auth + b"\r\n", 1) if auth else head
            )
            up_writer.write(forwarded)
            await up_writer.drain()

        await asyncio.gather(
            _pipe(client_reader, up_writer),
            _pipe(up_reader, client_writer),
        )
    except Exception as exc:
        LOGGER.debug("chain forward error: %s", type(exc).__name__)
        try:
            client_writer.write(
                b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await client_writer.drain()
        except Exception:
            pass
    finally:
        for writer in (client_writer, up_writer):
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass


class ProxyChainManager:
    """Manage local two-hop proxy forwarders inside a background asyncio thread."""

    def __init__(self, config_path: Path):
        self.config_path = Path(config_path)
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._servers: list[asyncio.AbstractServer] = []
        self._active_proxies: list[str] = []
        self._active_hops: list[tuple[str, int, str]] = []
        self._probe_task: asyncio.Task[Any] | None = None
        self._last_error: str = ""
        atexit.register(self.stop)

    def _default_config(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "first_hop": "",
            "base_port": DEFAULT_BASE_PORT,
            "upstreams": [],
        }

    def load_config(self) -> dict[str, Any]:
        with self._lock:
            cfg = self._default_config()
            if self.config_path.is_file():
                try:
                    raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        cfg["enabled"] = bool(raw.get("enabled", False))
                        cfg["first_hop"] = str(raw.get("first_hop") or "").strip()
                        base_port = int(raw.get("base_port") or DEFAULT_BASE_PORT)
                        if 1024 <= base_port <= 65000:
                            cfg["base_port"] = base_port
                        upstreams = raw.get("upstreams")
                        if isinstance(upstreams, list):
                            cfg["upstreams"] = [str(u).strip() for u in upstreams if str(u).strip()]
                except Exception:
                    pass
            return cfg

    def _save_config(self, cfg: dict[str, Any]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def status(self) -> dict[str, Any]:
        with self._lock:
            cfg = self.load_config()
            hop_health: list[dict[str, Any]] = []
            for hop in self._active_hops:
                rec = _HOP_HEALTH.get(_hop_key(hop)) or {}
                hop_health.append(
                    {
                        "host": hop[0],
                        "port": hop[1],
                        "healthy": bool(rec.get("healthy", not _is_hop_in_cooldown(hop))),
                        "cooling": _is_hop_in_cooldown(hop),
                        "ewma_ms": rec.get("ewma_ms"),
                        "consecutive_failures": int(rec.get("consecutive_failures") or 0),
                        "last_error": str(rec.get("last_error") or ""),
                    }
                )
            return {
                "enabled": cfg["enabled"],
                "running": bool(self._servers),
                "first_hop": cfg["first_hop"],
                "first_hop_health": hop_health,
                "base_port": cfg["base_port"],
                "upstreams": list(cfg["upstreams"]),
                "masked_upstreams": [mask_proxy_url(u) for u in cfg["upstreams"]],
                "local_proxies": list(self._active_proxies),
                "active_count": len(self._active_proxies),
                "error": self._last_error,
            }

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is not None and self._thread is not None and self._thread.is_alive():
            return self._loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def runner() -> None:
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        thread = threading.Thread(target=runner, name="proxy-chain-loop", daemon=True)
        thread.start()
        ready.wait(timeout=5)
        self._loop = loop
        self._thread = thread
        return loop

    def stop(self) -> dict[str, Any]:
        with self._lock:
            loop = self._loop
            servers = list(self._servers)
            probe_task = self._probe_task
            self._servers = []
            self._active_proxies = []
            self._active_hops = []
            self._probe_task = None
            self._last_error = ""
            if loop is not None and (servers or probe_task is not None) and loop.is_running():
                async def _close_all() -> None:
                    if probe_task is not None and not probe_task.done():
                        probe_task.cancel()
                        try:
                            await probe_task
                        except (asyncio.CancelledError, Exception):
                            pass
                    for srv in servers:
                        srv.close()
                        try:
                            await srv.wait_closed()
                        except Exception:
                            pass

                try:
                    fut = asyncio.run_coroutine_threadsafe(_close_all(), loop)
                    fut.result(timeout=5)
                except Exception:
                    pass
            return self.status()

    def start_from_config(self) -> dict[str, Any]:
        cfg = self.load_config()
        if not cfg["enabled"] or not cfg["upstreams"]:
            return self.stop()
        return self._start(cfg)

    def _start(self, cfg: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.stop()
            upstreams = cfg["upstreams"]
            if not upstreams:
                return self.status()
            first_hops = parse_proxy_lines(cfg["first_hop"]) if cfg["first_hop"] else []
            hop_specs = [_split_hop(h) for h in first_hops] or [None]
            base_port = int(cfg["base_port"])
            loop = self._ensure_loop()

            async def _bind_all() -> tuple[list[asyncio.AbstractServer], list[str]]:
                bound_servers: list[asyncio.AbstractServer] = []
                bound_urls: list[str] = []
                try:
                    for idx, upstream_url in enumerate(upstreams):
                        port = base_port + idx
                        upstream = _split_upstream(upstream_url)

                        def make_handler(h_list=hop_specs, h_idx=idx, u=upstream):
                            return lambda r, w: _handle_client(r, w, h_list, h_idx, u)

                        srv = await asyncio.start_server(make_handler(), "127.0.0.1", port)
                        bound_servers.append(srv)
                        bound_urls.append(f"http://127.0.0.1:{port}")
                    return bound_servers, bound_urls
                except Exception:
                    for srv in bound_servers:
                        srv.close()
                    raise

            async def _probe_hops_loop(monitored_hops: list[tuple[str, int, str]]) -> None:
                all_down_rounds = 0
                project_root = self.config_path.parent.parent
                while True:
                    try:
                        results = await asyncio.gather(
                            *(_probe_single_hop(h, timeout=4.0) for h in monitored_hops),
                            return_exceptions=True,
                        )
                        healthy_cnt = sum(
                            1 for r in results if isinstance(r, tuple) and bool(r[0])
                        )
                        if healthy_cnt == 0:
                            all_down_rounds += 1
                            if all_down_rounds >= 2:
                                LOGGER.warning(
                                    "Proxy chain all %s first-hop(s) unreachable (round %s)",
                                    len(monitored_hops),
                                    all_down_rounds,
                                )
                                try:
                                    from .notifier import send_webhook_alert

                                    hops_desc = ", ".join(f"{h[0]}:{h[1]}" for h in monitored_hops[:5])
                                    send_webhook_alert(
                                        "链式代理第一跳全挂告警",
                                        f"所有 {len(monitored_hops)} 个第一跳节点连续探活失败：{hops_desc}",
                                        project_root=project_root,
                                        dedupe_key="proxy_chain:all_hops_down",
                                        min_interval_seconds=300.0,
                                    )
                                except Exception:
                                    pass
                        else:
                            all_down_rounds = 0
                    except asyncio.CancelledError:
                        return
                    except Exception:
                        pass
                    try:
                        await asyncio.sleep(_HOP_PROBE_INTERVAL_SECONDS)
                    except asyncio.CancelledError:
                        return

            try:
                fut = asyncio.run_coroutine_threadsafe(_bind_all(), loop)
                servers, local_urls = fut.result(timeout=10)
                self._servers = servers
                self._active_proxies = local_urls
                real_hops = [h for h in hop_specs if h is not None]
                self._active_hops = real_hops
                if real_hops:
                    async def _start_prober() -> asyncio.Task[Any]:
                        return asyncio.create_task(_probe_hops_loop(real_hops))

                    self._probe_task = asyncio.run_coroutine_threadsafe(_start_prober(), loop).result(timeout=5)
                self._last_error = ""
                LOGGER.info(
                    "Proxy chain started: %s ports (%s..%s), %s first-hop(s) monitored",
                    len(local_urls),
                    base_port,
                    base_port + len(local_urls) - 1,
                    len(real_hops),
                )
            except Exception as exc:
                self._last_error = f"启动链式代理失败: {exc}"
                LOGGER.warning(self._last_error)
                raise ValueError(self._last_error) from exc
            return self.status()

    def configure(
        self,
        *,
        enabled: bool,
        first_hop: str = "",
        base_port: int = DEFAULT_BASE_PORT,
        upstreams: Any = (),
    ) -> dict[str, Any]:
        try:
            port_num = int(base_port)
        except (TypeError, ValueError) as exc:
            raise ValueError("起始端口必须是整数") from exc
        if port_num < 1024 or port_num > 65000:
            raise ValueError("起始端口必须在 1024 - 65000 之间")

        parsed_hops = parse_proxy_lines(first_hop) if str(first_hop or "").strip() else []
        parsed_upstreams = parse_proxy_lines(upstreams)
        if enabled and not parsed_upstreams:
            raise ValueError("启用链式代理时至少需要填写 1 条第二跳上游代理")
        if port_num + max(1, len(parsed_upstreams)) - 1 > 65535:
            raise ValueError("起始端口加上代理数量超过了最大端口号 65535")

        cfg = {
            "enabled": bool(enabled),
            "first_hop": ",".join(parsed_hops),
            "base_port": port_num,
            "upstreams": parsed_upstreams,
        }
        with self._lock:
            self._save_config(cfg)
            if cfg["enabled"]:
                return self._start(cfg)
            return self.stop()
