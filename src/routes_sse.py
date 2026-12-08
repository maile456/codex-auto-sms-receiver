"""Server-Sent Events (SSE) blueprint for real-time pipeline & account status push."""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

from flask import Blueprint, Response, request, stream_with_context


_MAX_SSE_CLIENTS = 6
_STREAM_MAX_SECONDS = 45.0
_POLL_INTERVAL = 0.8
_KEEPALIVE_INTERVAL = 15.0


def create_sse_blueprint(
    *,
    get_overview_snapshot: Callable[[], tuple[dict[str, Any], str, str, dict[str, int]]],
    pipeline_overview: Callable[[], dict[str, Any]],
    cooldown_snapshot: Callable[[], dict[str, int]],
) -> Blueprint:
    bp = Blueprint("sse_events", __name__)
    active_lock = threading.Lock()
    active_clients = {"count": 0}

    @bp.get("/api/events")
    def sse_events():
        once = str(request.args.get("once") or "").strip().lower() in {"1", "true", "yes"}
        with active_lock:
            if not once and active_clients["count"] >= _MAX_SSE_CLIENTS:
                return Response(
                    "retry: 5000\nevent: busy\ndata: {\"ok\":false,\"reason\":\"too_many_streams\"}\n\n",
                    status=200,
                    mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
            if not once:
                active_clients["count"] += 1

        def _build_event_payload(etag: str, counts: dict[str, int]) -> str:
            pipe = pipeline_overview()
            payload = {
                "ok": True,
                "etag": etag,
                "counts": counts,
                "pipeline": pipe,
                "cooldowns": cooldown_snapshot(),
            }
            return f"event: status\ndata: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"

        def _generate():
            try:
                yield "retry: 3000\n\n"
                _, _, last_etag, last_counts = get_overview_snapshot()
                yield _build_event_payload(last_etag, last_counts)
                if once:
                    return
                started = time.monotonic()
                last_ping = started
                while (time.monotonic() - started) < _STREAM_MAX_SECONDS:
                    time.sleep(_POLL_INTERVAL)
                    now = time.monotonic()
                    _, _, etag, counts = get_overview_snapshot()
                    if etag != last_etag:
                        last_etag = etag
                        last_counts = counts
                        last_ping = now
                        yield _build_event_payload(etag, counts)
                    elif (now - last_ping) >= _KEEPALIVE_INTERVAL:
                        last_ping = now
                        yield ": ping\n\n"
            finally:
                if not once:
                    with active_lock:
                        active_clients["count"] = max(0, active_clients["count"] - 1)

        return Response(
            stream_with_context(_generate()),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    return bp
