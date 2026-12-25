from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool

from analytics_ai.memory.postgres_memory import MemoryStoreError, PostgresMemory
from analytics_ai.memory.redis_memory import RedisMemory


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
    short_term_memory: RedisMemory | None = None
    long_term_memory: PostgresMemory | None = None
    try:
        short_term_memory = RedisMemory()
        await short_term_memory.ping()
    except (OSError, RedisError, ValueError):
        if short_term_memory is not None:
            await short_term_memory.close()
        raise RuntimeError(
            "Could not connect to Redis short-term memory. Check REDIS_URL and "
            "the Redis service."
        ) from None

    try:
        long_term_memory = PostgresMemory()
        await run_in_threadpool(long_term_memory.initialize)
    except MemoryStoreError as error:
        await short_term_memory.close()
        if long_term_memory is not None:
            long_term_memory.close()
        raise RuntimeError(str(error)) from None

    assert short_term_memory is not None
    assert long_term_memory is not None
    application.state.short_term_memory = short_term_memory
    application.state.long_term_memory = long_term_memory
    try:
        yield
    finally:
        await short_term_memory.close()
        long_term_memory.close()
