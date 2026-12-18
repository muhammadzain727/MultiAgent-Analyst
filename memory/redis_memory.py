import hashlib
import json
import os
import time
from typing import Any

from dotenv import load_dotenv
from redis.asyncio import Redis

load_dotenv()


class RedisMemory:
    def __init__(self) -> None:
        self.ttl = int(os.getenv("REDIS_TTL", "86400"))
        self.max_messages = int(os.getenv("REDIS_MAX_MESSAGES", "20"))
        if self.ttl <= 0 or self.max_messages <= 0:
            raise ValueError("REDIS_TTL and REDIS_MAX_MESSAGES must be positive.")
        self.client: Redis = Redis.from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379/0"),
            decode_responses=True,
            socket_connect_timeout=3,
            health_check_interval=30,
        )

    @staticmethod
    def _session_key(session_id: str, suffix: str) -> str:
        return f"agent-memory:v2:session:{session_id}:{suffix}"

    @staticmethod
    def _active_sessions_key(user_id: str) -> str:
        user_hash = hashlib.sha256(user_id.encode("utf-8")).hexdigest()
        return f"agent-memory:v2:user:{user_hash}:active-sessions"

    async def ping(self) -> bool:
        return bool(await self.client.ping())

    async def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        user_id: str | None = None,
    ) -> None:
        message = json.dumps(
            {"role": role, "content": content, "timestamp": time.time()},
            ensure_ascii=False,
        )
        key = self._session_key(session_id, "messages")
        pipeline = self.client.pipeline(transaction=True)
        pipeline.rpush(key, message)
        pipeline.ltrim(key, -self.max_messages, -1)
        pipeline.expire(key, self.ttl)
        if user_id:
            active_key = self._active_sessions_key(user_id)
            pipeline.zadd(active_key, {session_id: time.time()})
            pipeline.zremrangebyscore(active_key, "-inf", time.time() - self.ttl)
            pipeline.expire(active_key, self.ttl)
        await pipeline.execute()

    async def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        messages = await self.client.lrange(
            self._session_key(session_id, "messages"), 0, -1
        )
        return [json.loads(message) for message in messages]

    async def save_session_context(
        self,
        session_id: str,
        context: dict[str, Any],
        user_id: str | None = None,
    ) -> None:
        await self.client.set(
            self._session_key(session_id, "context"),
            json.dumps(context, ensure_ascii=False),
            ex=self.ttl,
        )
        if user_id:
            active_key = self._active_sessions_key(user_id)
            await self.client.zadd(active_key, {session_id: time.time()})
            await self.client.zremrangebyscore(
                active_key, "-inf", time.time() - self.ttl
            )
            await self.client.expire(active_key, self.ttl)

    async def get_session_context(self, session_id: str) -> dict[str, Any] | None:
        context = await self.client.get(self._session_key(session_id, "context"))
        if context is None:
            return None
        value = json.loads(context)
        return value if isinstance(value, dict) else None

    async def get_active_sessions(self, user_id: str) -> list[str]:
        active_key = self._active_sessions_key(user_id)
        cutoff = time.time() - self.ttl
        await self.client.zremrangebyscore(active_key, "-inf", cutoff)
        return await self.client.zrange(active_key, 0, -1)

    async def clear_session(self, session_id: str) -> None:
        await self.client.delete(
            self._session_key(session_id, "messages"),
            self._session_key(session_id, "context"),
        )

    async def close(self) -> None:
        await self.client.aclose()
