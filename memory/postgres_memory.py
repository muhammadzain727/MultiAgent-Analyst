import hashlib
import os
import re
import uuid
from pathlib import Path
from typing import Any

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from dotenv import load_dotenv
from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    Uuid,
    UniqueConstraint,
    create_engine,
    delete,
    func,
    make_url,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import Engine, URL
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

load_dotenv()

metadata = MetaData()

users = Table(
    "agent_memory_users",
    metadata,
    Column("user_id", String(128), primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

memories = Table(
    "agent_memories",
    metadata,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column(
        "user_id",
        String(128),
        ForeignKey("agent_memory_users.user_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("memory_type", String(20), nullable=False),
    Column("content", Text, nullable=False),
    Column("content_hash", String(64), nullable=False),
    Column("importance", Integer, nullable=False, server_default="3"),
    Column("source_conversation_id", String(64)),
    Column("details", JSON().with_variant(JSONB, "postgresql"), nullable=False, server_default="{}"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "memory_type IN ('preference', 'fact', 'experience')",
        name="ck_agent_memories_type",
    ),
    CheckConstraint(
        "importance BETWEEN 1 AND 5",
        name="ck_agent_memories_importance",
    ),
    UniqueConstraint(
        "user_id",
        "memory_type",
        "content_hash",
        name="uq_agent_memories_user_type_hash",
    ),
)

Index(
    "ix_agent_memories_user_type_updated",
    memories.c.user_id,
    memories.c.memory_type,
    memories.c.updated_at.desc(),
)
Index(
    "ix_agent_memories_user_importance",
    memories.c.user_id,
    memories.c.importance.desc(),
)
Index(
    "ix_agent_memories_details_gin",
    memories.c.details,
    postgresql_using="gin",
)


class MemoryStoreError(RuntimeError):
    pass


def _normalize_content(content: str) -> str:
    return re.sub(r"\s+", " ", content).strip().casefold()


def _content_hash(content: str) -> str:
    return hashlib.sha256(_normalize_content(content).encode("utf-8")).hexdigest()


class PostgresMemory:
    def __init__(self) -> None:
        self.engine: Engine | None = None
        self.max_memories_per_user = int(
            os.getenv("AGENT_MEMORY_MAX_PER_USER", "500")
        )
        if self.max_memories_per_user <= 0:
            raise MemoryStoreError("AGENT_MEMORY_MAX_PER_USER must be positive.")

    def _create_engine(self) -> Engine:
        database_url = os.getenv("AGENT_MEMORY_DATABASE_URL")
        try:
            if database_url:
                url = make_url(database_url)
            else:
                required = (
                    "AGENT_MEMORY_DB_HOST",
                    "AGENT_MEMORY_DB_PORT",
                    "AGENT_MEMORY_DB_NAME",
                    "AGENT_MEMORY_DB_USER",
                    "AGENT_MEMORY_DB_PASSWORD",
                )
                if any(not os.getenv(key) for key in required):
                    raise MemoryStoreError(
                        "Set AGENT_MEMORY_DATABASE_URL or all AGENT_MEMORY_DB_* settings."
                    )
                url = URL.create(
                    "postgresql+psycopg2",
                    username=os.environ["AGENT_MEMORY_DB_USER"],
                    password=os.environ["AGENT_MEMORY_DB_PASSWORD"],
                    host=os.environ["AGENT_MEMORY_DB_HOST"],
                    port=int(os.environ["AGENT_MEMORY_DB_PORT"]),
                    database=os.environ["AGENT_MEMORY_DB_NAME"],
                )
        except (ArgumentError, TypeError, ValueError):
            raise MemoryStoreError("Agent-memory PostgreSQL settings are invalid.") from None

        try:
            return create_engine(
                url,
                pool_pre_ping=True,
                pool_size=int(os.getenv("AGENT_MEMORY_DB_POOL_SIZE", "5")),
                max_overflow=int(os.getenv("AGENT_MEMORY_DB_MAX_OVERFLOW", "10")),
                pool_timeout=int(os.getenv("AGENT_MEMORY_DB_POOL_TIMEOUT", "30")),
                pool_recycle=int(os.getenv("AGENT_MEMORY_DB_POOL_RECYCLE", "1800")),
                pool_use_lifo=True,
            )
        except (ArgumentError, TypeError, ValueError):
            raise MemoryStoreError("Agent-memory PostgreSQL settings are invalid.") from None

    def initialize(self) -> None:
        if self.engine is not None:
            return
        alembic_config = Config(
            str(Path(__file__).resolve().parent.parent / "alembic.ini")
        )
        head_revision = ScriptDirectory.from_config(alembic_config).get_current_head()
        engine = self._create_engine()
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
                current_revision = MigrationContext.configure(
                    connection
                ).get_current_revision()
        except SQLAlchemyError as error:
            engine.dispose()
            original_error = getattr(error, "orig", error)
            sqlstate = getattr(original_error, "pgcode", None) or getattr(
                original_error, "sqlstate", None
            )
            detail = str(original_error).casefold()
            if sqlstate == "3D000" or (
                "does not exist" in detail and "database" in detail
            ):
                message = (
                    "The configured agent-memory database was not found on the "
                    "selected PostgreSQL server. Check AGENT_MEMORY_DB_NAME and port."
                )
            elif sqlstate == "28P01" or "password authentication failed" in detail:
                message = (
                    "PostgreSQL rejected the agent-memory credentials. Check "
                    "AGENT_MEMORY_DB_USER and AGENT_MEMORY_DB_PASSWORD."
                )
            elif "no pg_hba.conf entry" in detail:
                message = (
                    "PostgreSQL access policy rejected the agent-memory connection."
                )
            elif "connection refused" in detail or (
                isinstance(sqlstate, str) and sqlstate.startswith("08")
            ):
                message = (
                    "Could not connect to the agent-memory PostgreSQL server. "
                    "Check AGENT_MEMORY_DB_HOST and AGENT_MEMORY_DB_PORT."
                )
            else:
                message = (
                    "Could not connect to or verify the agent-memory database. "
                    "Check its settings, permissions, and migration status."
                )
            raise MemoryStoreError(message) from None
        if current_revision != head_revision:
            engine.dispose()
            raise MemoryStoreError(
                "Agent-memory database migrations are missing or outdated. "
                "Run `alembic upgrade head` before starting FastAPI."
            )
        self.engine = engine

    def get_memories(self, user_id: str, limit: int = 20) -> list[dict[str, Any]]:
        self.initialize()
        if not 1 <= limit <= 100:
            raise ValueError("Memory retrieval limit must be between 1 and 100.")
        assert self.engine is not None
        statement = (
            select(
                memories.c.memory_type,
                memories.c.content,
                memories.c.importance,
                memories.c.details,
            )
            .where(memories.c.user_id == user_id)
            .order_by(memories.c.importance.desc(), memories.c.updated_at.desc())
            .limit(limit)
        )
        try:
            with self.engine.connect() as connection:
                return [dict(row) for row in connection.execute(statement).mappings()]
        except SQLAlchemyError:
            raise MemoryStoreError("Could not retrieve long-term agent memory.") from None

    def save_memories(
        self,
        user_id: str,
        conversation_id: str,
        candidates: list[dict[str, Any]],
    ) -> int:
        self.initialize()
        assert self.engine is not None
        valid_types = {"preference", "fact", "experience"}
        prepared: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for candidate in candidates[:20]:
            memory_type = candidate.get("memory_type")
            content = candidate.get("content")
            importance = candidate.get("importance")
            if (
                memory_type not in valid_types
                or not isinstance(content, str)
                or not content.strip()
                or len(content) > 1000
                or not isinstance(importance, int)
                or not 1 <= importance <= 5
            ):
                continue
            content = re.sub(r"\s+", " ", content).strip()
            content_key = (memory_type, _content_hash(content))
            if content_key in seen:
                continue
            seen.add(content_key)
            prepared.append(
                {
                    "id": uuid.uuid4(),
                    "user_id": user_id,
                    "memory_type": memory_type,
                    "content": content,
                    "content_hash": content_key[1],
                    "importance": importance,
                    "source_conversation_id": conversation_id,
                    "details": (
                        candidate.get("details")
                        if isinstance(candidate.get("details"), dict)
                        else {}
                    ),
                }
            )

        if not prepared:
            return 0

        try:
            with self.engine.begin() as connection:
                user_insert = insert(users).values(
                    user_id=user_id,
                    updated_at=func.now(),
                )
                connection.execute(
                    user_insert.on_conflict_do_update(
                        index_elements=[users.c.user_id],
                        set_={"updated_at": func.now()},
                    )
                )
                connection.execute(
                    select(users.c.user_id)
                    .where(users.c.user_id == user_id)
                    .with_for_update()
                )
                memory_insert = insert(memories).values(prepared)
                connection.execute(
                    memory_insert.on_conflict_do_update(
                        constraint="uq_agent_memories_user_type_hash",
                        set_={
                            "importance": func.greatest(
                                memories.c.importance,
                                memory_insert.excluded.importance,
                            ),
                            "source_conversation_id": (
                                memory_insert.excluded.source_conversation_id
                            ),
                            "updated_at": func.now(),
                        },
                    )
                )
                least_important_memories = (
                    select(memories.c.id)
                    .where(memories.c.user_id == user_id)
                    .order_by(
                        memories.c.importance.desc(),
                        memories.c.updated_at.desc(),
                    )
                    .offset(self.max_memories_per_user)
                )
                connection.execute(
                    delete(memories).where(
                        memories.c.id.in_(least_important_memories)
                    )
                )
        except SQLAlchemyError:
            raise MemoryStoreError("Could not save long-term agent memory.") from None
        return len(prepared)

    def close(self) -> None:
        if self.engine is not None:
            self.engine.dispose()
            self.engine = None
