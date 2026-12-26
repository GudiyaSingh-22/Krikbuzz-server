import asyncio
from collections import deque
from fastapi import WebSocket


class MatchConnection:
    def __init__(self, websocket: WebSocket, match_id: str, since: int):
        self.websocket = websocket
        self.match_id = match_id
        self.queue: deque[dict] = deque(maxlen=100)


class WebSocketManager:
    def __init__(self):
        self.connections: dict[str, set[MatchConnection]] = {}
        self._lock = asyncio.Lock()
        self.connection_count = 0
        self.last_publication_time: str | None = None

    async def connect(self, websocket: WebSocket, match_id: str, replay: list[dict]) -> MatchConnection:
        connection = MatchConnection(websocket, match_id, 0)
        async with self._lock:
            self.connections.setdefault(match_id, set()).add(connection)
            self.connection_count += 1
            for event in replay:
                connection.queue.append(event)
        asyncio.create_task(self._drain(connection))
        return connection

    async def disconnect(self, match_id: str, connection: MatchConnection) -> None:
        async with self._lock:
            connections = self.connections.setdefault(match_id, set())
            connections.discard(connection)
            self.connection_count = max(0, self.connection_count - 1)

    async def publish(self, match_id: str, event: dict) -> None:
        async with self._lock:
            for connection in self.connections.get(match_id, set()):
                connection.queue.append(event)
            self.last_publication_time = event.get("created_at")

    async def _drain(self, connection: MatchConnection) -> None:
        while True:
            await asyncio.sleep(0.02)
            while connection.queue:
                event = connection.queue.popleft()
                try:
                    await connection.websocket.send_json(event)
                except Exception:
                    await self.disconnect(connection.match_id, connection)
                    return


manager = WebSocketManager()
