"""In-memory proxy pool health router with automatic cooldown and score-based selection."""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass
from typing import Iterable


def parse_proxy_pool(raw: str) -> list[str]:
    text = str(raw or "").strip()
    if not text:
        return []
    items: list[str] = []
    if text.startswith("["):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list):
                items = [str(v).strip() for v in loaded if str(v).strip()]
        except Exception:
            items = []
    if not items:
        items = [seg.strip() for seg in re.split(r"[\r\n,;]+", text) if seg.strip()]
    deduped: list[str] = []
    for item in items:
        if "://" in item and item not in deduped:
            deduped.append(item)
    return deduped


@dataclass
class _ProxyStats:
    successes: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    last_used_at: float = 0.0
    last_error: str = ""


class ProxyHealthRouter:
    """Select healthy proxies from PROXY_POOL and cool down proxies that hit 403/timeout/errors."""

    def __init__(self, *, clock=time.monotonic) -> None:
        self._lock = threading.RLock()
        self._stats: dict[str, _ProxyStats] = {}
        self._clock = clock

    def _entry(self, proxy: str) -> _ProxyStats:
        entry = self._stats.get(proxy)
        if entry is None:
            entry = _ProxyStats()
            self._stats[proxy] = entry
        return entry

    @staticmethod
    def _cooldown_seconds(reason: str, consecutive_failures: int) -> float:
        lowered = str(reason or "").casefold()
        if any(k in lowered for k in ("403", "cf_403", "just a moment", "forbidden", "cloudflare")):
            base = 300.0
        elif any(k in lowered for k in ("rate_limit", "send_limited", "fraud_guard")):
            base = 180.0
        else:
            base = 120.0
        multiplier = min(2.0, 1.0 + 0.5 * max(0, consecutive_failures - 1))
        return min(600.0, base * multiplier)

    def pick(
        self,
        proxies: Iterable[str],
        *,
        exclude: Iterable[str] = (),
    ) -> str:
        pool = [p for p in proxies if p]
        if not pool:
            return ""
        if len(pool) == 1:
            with self._lock:
                self._entry(pool[0]).last_used_at = self._clock()
            return pool[0]

        excluded = {str(p) for p in exclude if p}
        now = self._clock()
        with self._lock:
            def _rank(proxy: str) -> tuple[float, int, float, float]:
                st = self._entry(proxy)
                in_cooldown = max(0.0, st.cooldown_until - now)
                total = st.successes + st.failures
                fail_rate = (st.failures / total) if total > 0 else 0.0
                # Prefer: not in cooldown -> lower consecutive failures -> lower fail rate -> least recently used
                return (in_cooldown, st.consecutive_failures, fail_rate, st.last_used_at)

            candidates = [p for p in pool if p not in excluded]
            if not candidates:
                candidates = pool

            healthy = [p for p in candidates if self._entry(p).cooldown_until <= now]
            chosen_pool = healthy if healthy else candidates
            chosen = min(chosen_pool, key=_rank)
            self._entry(chosen).last_used_at = now
            return chosen

    def record_success(self, proxy: str) -> None:
        if not proxy:
            return
        with self._lock:
            st = self._entry(proxy)
            st.successes += 1
            st.consecutive_failures = 0
            st.cooldown_until = 0.0
            st.last_error = ""

    def record_failure(self, proxy: str, reason: str = "") -> float:
        if not proxy:
            return 0.0
        now = self._clock()
        with self._lock:
            st = self._entry(proxy)
            st.failures += 1
            st.consecutive_failures += 1
            st.last_error = str(reason or "")[:120]
            cooldown = self._cooldown_seconds(reason, st.consecutive_failures)
            st.cooldown_until = now + cooldown
            return cooldown

    def snapshot(self, proxies: Iterable[str] | None = None) -> list[dict]:
        now = self._clock()
        with self._lock:
            keys = list(proxies) if proxies is not None else list(self._stats.keys())
            rows = []
            for p in keys:
                st = self._stats.get(p) or _ProxyStats()
                rem = max(0, int(round(st.cooldown_until - now)))
                rows.append(
                    {
                        "proxy": p,
                        "successes": st.successes,
                        "failures": st.failures,
                        "consecutive_failures": st.consecutive_failures,
                        "cooldown_remaining": rem,
                        "healthy": rem == 0,
                        "last_error": st.last_error,
                    }
                )
            return rows
