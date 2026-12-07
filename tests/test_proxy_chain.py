from __future__ import annotations

import socket
from pathlib import Path

from src.proxy_chain import (
    ProxyChainManager,
    mask_proxy_url,
    normalize_proxy_entry,
    parse_proxy_lines,
)


def _free_base_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_normalize_and_parse_proxy_formats() -> None:
    assert normalize_proxy_entry("1.2.3.4:8080") == "http://1.2.3.4:8080"
    assert normalize_proxy_entry("1.2.3.4:8080:alice:secret") == "http://alice:secret@1.2.3.4:8080"
    assert normalize_proxy_entry("alice:secret@1.2.3.4:8080") == "http://alice:secret@1.2.3.4:8080"
    assert normalize_proxy_entry("http://alice:secret@1.2.3.4:8080") == "http://alice:secret@1.2.3.4:8080"

    parsed = parse_proxy_lines(
        """
        # comment line
        1.2.3.4:8080:alice:secret
        http://alice:secret@1.2.3.4:8080
        5.6.7.8:9090
        """
    )
    assert parsed == [
        "http://alice:secret@1.2.3.4:8080",
        "http://5.6.7.8:9090",
    ]
    assert "***" in mask_proxy_url("http://alice:secret@1.2.3.4:8080")
    assert "secret" not in mask_proxy_url("http://alice:secret@1.2.3.4:8080")


def test_proxy_chain_manager_start_and_stop(tmp_path: Path) -> None:
    base_port = _free_base_port()
    mgr = ProxyChainManager(tmp_path / "proxy-chain.json")
    try:
        state = mgr.configure(
            enabled=True,
            first_hop="http://127.0.0.1:7897",
            base_port=base_port,
            upstreams="1.2.3.4:1000:user1:pass1\n5.6.7.8:1000:user2:pass2",
        )
        assert state["enabled"] is True
        assert state["running"] is True
        assert state["active_count"] == 2
        assert state["local_proxies"] == [
            f"http://127.0.0.1:{base_port}",
            f"http://127.0.0.1:{base_port + 1}",
        ]
        # Verify port is actually listening
        with socket.create_connection(("127.0.0.1", base_port), timeout=2):
            pass

        stopped = mgr.configure(
            enabled=False,
            first_hop="http://127.0.0.1:7897",
            base_port=base_port,
            upstreams=state["upstreams"],
        )
        assert stopped["enabled"] is False
        assert stopped["running"] is False
        assert stopped["active_count"] == 0
    finally:
        mgr.stop()
