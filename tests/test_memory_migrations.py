import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select

from analytics_ai.memory.postgres_memory import (
    MemoryStoreError,
    PostgresMemory,
    memories,
    metadata,
    users,
)

ROOT = Path(__file__).resolve().parent.parent


class AgentMemoryMigrationTests(unittest.TestCase):
    def _upgrade(self, database_url: str) -> None:
        config = Config(str(ROOT / "alembic.ini"))
        with patch.dict(
            os.environ,
            {"AGENT_MEMORY_DATABASE_URL": database_url},
            clear=False,
        ):
            command.upgrade(config, "head")

    def test_upgrade_creates_fresh_schema(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_url = f"sqlite:///{Path(directory) / 'fresh.db'}"
            self._upgrade(database_url)
            with patch.dict(
                os.environ,
                {"AGENT_MEMORY_DATABASE_URL": database_url},
                clear=False,
            ):
                memory_store = PostgresMemory()
                memory_store.initialize()
                memory_store.close()

            engine = create_engine(database_url)
            try:
                inspector = inspect(engine)
                table_names = set(inspector.get_table_names())
                self.assertTrue(
                    {
                        "agent_memory_users",
                        "agent_memories",
                        "alembic_version",
                    }.issubset(table_names)
                )
                self.assertEqual(
                    {
                        constraint["name"]
                        for constraint in inspector.get_check_constraints(
                            "agent_memories"
                        )
                    },
                    {
                        "ck_agent_memories_type",
                        "ck_agent_memories_importance",
                    },
                )
                self.assertEqual(
                    {
                        constraint["name"]
                        for constraint in inspector.get_unique_constraints(
                            "agent_memories"
                        )
                    },
                    {"uq_agent_memories_user_type_hash"},
                )
                self.assertEqual(
                    [
                        (
                            foreign_key["constrained_columns"],
                            foreign_key["referred_table"],
                            foreign_key["referred_columns"],
                            foreign_key["options"].get("ondelete"),
                        )
                        for foreign_key in inspector.get_foreign_keys(
                            "agent_memories"
                        )
                    ],
                    [
                        (
                            ["user_id"],
                            "agent_memory_users",
                            ["user_id"],
                            "CASCADE",
                        )
                    ],
                )
                self.assertEqual(
                    {
                        index["name"]
                        for index in inspector.get_indexes("agent_memories")
                    },
                    {
                        "ix_agent_memories_user_type_updated",
                        "ix_agent_memories_user_importance",
                        "ix_agent_memories_details_gin",
                    },
                )
            finally:
                engine.dispose()

    def test_upgrade_adopts_existing_schema_and_preserves_memory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_url = f"sqlite:///{Path(directory) / 'existing.db'}"
            engine = create_engine(database_url)
            memory_id = uuid.uuid4()
            try:
                metadata.create_all(engine)
                with engine.begin() as connection:
                    connection.execute(users.insert().values(user_id="existing-user"))
                    connection.execute(
                        memories.insert().values(
                            id=memory_id,
                            user_id="existing-user",
                            memory_type="fact",
                            content="Existing memory",
                            content_hash="a" * 64,
                            importance=3,
                            details={},
                        )
                    )
            finally:
                engine.dispose()

            self._upgrade(database_url)

            engine = create_engine(database_url)
            try:
                with engine.connect() as connection:
                    saved_memory = connection.execute(
                        select(memories.c.content).where(
                            memories.c.id == memory_id
                        )
                    ).scalar_one()
                self.assertEqual(saved_memory, "Existing memory")
                self.assertIn("alembic_version", inspect(engine).get_table_names())
            finally:
                engine.dispose()

    def test_startup_rejects_unmigrated_database_without_creating_tables(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database_url = f"sqlite:///{Path(directory) / 'unmigrated.db'}"
            with patch.dict(
                os.environ,
                {"AGENT_MEMORY_DATABASE_URL": database_url},
                clear=False,
            ):
                memory_store = PostgresMemory()
                with self.assertRaisesRegex(
                    MemoryStoreError, "Run `alembic upgrade head`"
                ):
                    memory_store.initialize()

            engine = create_engine(database_url)
            try:
                self.assertEqual(inspect(engine).get_table_names(), [])
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
