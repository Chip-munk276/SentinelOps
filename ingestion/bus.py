"""Event bus: pushes dashboard events (CONTRACTS.md section 6) to every WebSocket client.

It also keeps the most recent events so a dashboard that reconnects can catch up.
"""
import asyncio
import json
from collections import deque
from datetime import datetime, timezone

from fastapi import WebSocket


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class EventBus:
    def __init__(self, history: int = 300):
        self.clients: set[WebSocket] = set()
        self.recent: deque[dict] = deque(maxlen=history)

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self.clients.discard(ws)

    async def publish(self, event: dict) -> None:
        event.setdefault("time", now_iso())
        if event["type"] != "metric":  # metrics are high-volume; don't keep them in history
            self.recent.append(event)
        message = json.dumps(event)
        dead = []
        for ws in list(self.clients):
            try:
                await asyncio.wait_for(ws.send_text(message), timeout=2)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)
