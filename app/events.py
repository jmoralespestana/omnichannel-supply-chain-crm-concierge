from __future__ import annotations

import asyncio
import json
from typing import Any


class EventBroadcaster:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[str]] = set()

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=128)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subscribers.discard(q)

    def emit(self, event_name: str, payload: dict[str, Any]) -> None:
        raw = json.dumps({"event": event_name, "data": payload}, ensure_ascii=False)
        stale: list[asyncio.Queue[str]] = []
        for q in self._subscribers:
            try:
                q.put_nowait(raw)
            except asyncio.QueueFull:
                stale.append(q)
        for q in stale:
            self._subscribers.discard(q)


broadcaster = EventBroadcaster()
