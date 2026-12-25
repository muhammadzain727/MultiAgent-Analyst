"""Create agent-memory tables.

Revision ID: 0001_agent_memory
Revises:
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine.reflection import Inspector

revision = "0001_agent_memory"
down_revision = None
branch_labels = None
depends_on = None


def _check_existing_schema(inspector: Inspector, dialect_name: str) -> None:
    expected_columns: dict[str, dict[str, tuple[type, int | None, bool]]] = {
        "agent_memory_users": {
            "user_id": (sa.String, 128, False),
            "created_at": (sa.DateTime, None, False),
            "updated_at": (sa.DateTime, None, False),
        },
        "agent_memories": {
            "id": (sa.Uuid, None, False),
            "user_id": (sa.String, 128, False),
            "memory_type": (sa.String, 20, False),
            "content": (sa.Text, None, False),
            "content_hash": (sa.String, 64, False),
            "importance": (sa.Integer, None, False),
            "source_conversation_id": (sa.String, 64, True),
            "details": (sa.JSON, None, False),
            "created_at": (sa.DateTime, None, False),
            "updated_at": (sa.DateTime, None, False),
        },
    }

    for table_name, expected in expected_columns.items():
        actual_columns = {
            column["name"]: column for column in inspector.get_columns(table_name)
        }
        if actual_columns.keys() != expected.keys():
            raise RuntimeError(
                f"Existing {table_name} columns do not match the agent-memory "
                "schema. Back up the database and resolve the schema difference "
                "before migrating."
            )
        for column_name, (expected_type, length, nullable) in expected.items():
            column = actual_columns[column_name]
            column_type = column["type"]
            type_matches = isinstance(column_type, expected_type)
            if expected_type is sa.Uuid and dialect_name == "sqlite":
                type_matches = isinstance(column_type, sa.CHAR) and (
                    column_type.length == 32
                )
            if expected_type is sa.DateTime and dialect_name == "postgresql":
                type_matches = type_matches and column_type.timezone
            if expected_type is sa.JSON and dialect_name == "postgresql":
                type_matches = isinstance(column_type, JSONB)
            if (
                not type_matches
                or (length is not None and getattr(column_type, "length", None) != length)
                or column["nullable"] != nullable
            ):
                raise RuntimeError(
                    f"Existing {table_name}.{column_name} does not match the "
                    "agent-memory schema. Back up the database and resolve the "
                    "schema difference before migrating."
                )
        primary_key = inspector.get_pk_constraint(table_name)
        expected_primary_key = (
            ["user_id"] if table_name == "agent_memory_users" else ["id"]
        )
        if primary_key.get("constrained_columns") != expected_primary_key:
            raise RuntimeError(
                f"Existing {table_name} primary key does not match the "
                "agent-memory schema."
            )

    foreign_keys = inspector.get_foreign_keys("agent_memories")
    if not any(
        foreign_key.get("constrained_columns") == ["user_id"]
        and foreign_key.get("referred_table") == "agent_memory_users"
        and foreign_key.get("referred_columns") == ["user_id"]
        and foreign_key.get("options", {}).get("ondelete", "").upper() == "CASCADE"
        for foreign_key in foreign_keys
    ):
        raise RuntimeError(
            "Existing agent_memories user foreign key does not match the "
            "agent-memory schema."
        )

    checks = {
        check.get("name"): check.get("sqltext", "").casefold()
        for check in inspector.get_check_constraints("agent_memories")
    }
    memory_type_check = checks.get("ck_agent_memories_type", "")
    importance_check = checks.get("ck_agent_memories_importance", "")
    if (
        not all(
            value in memory_type_check
            for value in (
                "memory_type",
                "preference",
                "fact",
                "experience",
            )
        )
        or not all(value in importance_check for value in ("importance", "1", "5"))
    ):
        raise RuntimeError(
            "Existing agent_memories check constraints do not match the "
            "agent-memory schema."
        )

    unique_constraints = {
        constraint.get("name"): constraint.get("column_names")
        for constraint in inspector.get_unique_constraints("agent_memories")
    }
    if unique_constraints.get("uq_agent_memories_user_type_hash") != [
        "user_id",
        "memory_type",
        "content_hash",
    ]:
        raise RuntimeError(
            "Existing agent_memories unique constraint does not match the "
            "agent-memory schema."
        )

    indexes = {
        index["name"]: index for index in inspector.get_indexes("agent_memories")
    }
    expected_indexes = {
        "ix_agent_memories_user_type_updated": [
            "user_id",
            "memory_type",
            "updated_at",
        ],
        "ix_agent_memories_user_importance": ["user_id", "importance"],
        "ix_agent_memories_details_gin": ["details"],
    }
    if any(
        name not in indexes
        or indexes[name].get("column_names") != columns
        for name, columns in expected_indexes.items()
    ) or (
        dialect_name == "postgresql"
        and indexes["ix_agent_memories_details_gin"]
        .get("dialect_options", {})
        .get("postgresql_using")
        != "gin"
    ):
        raise RuntimeError(
            "Existing agent-memory indexes do not match the expected schema."
        )


def upgrade() -> None:
    bind = op.get_bind()
    schema = "public" if bind.dialect.name == "postgresql" else None
    inspector = None
    if op.get_context().as_sql:
        existing_tables: set[str] = set()
    else:
        inspector = sa.inspect(bind)
        existing_tables = set(inspector.get_table_names(schema=schema))
    memory_tables = {"agent_memory_users", "agent_memories"}
    present_tables = memory_tables.intersection(existing_tables)

    if present_tables:
        if present_tables != memory_tables:
            raise RuntimeError(
                "Only part of the agent-memory schema exists. Back up the database "
                "and resolve the partial schema before migrating."
            )
        assert inspector is not None
        _check_existing_schema(inspector, bind.dialect.name)
        return

    users_name = (
        "public.agent_memory_users"
        if bind.dialect.name == "postgresql"
        else "agent_memory_users"
    )
    op.create_table(
        "agent_memory_users",
        sa.Column("user_id", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("user_id", name="agent_memory_users_pkey"),
        schema=schema,
    )
    op.create_table(
        "agent_memories",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.String(length=128), nullable=False),
        sa.Column("memory_type", sa.String(length=20), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "importance",
            sa.Integer(),
            server_default=sa.text("3"),
            nullable=False,
        ),
        sa.Column("source_conversation_id", sa.String(length=64), nullable=True),
        sa.Column(
            "details",
            sa.JSON().with_variant(JSONB(), "postgresql"),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "memory_type IN ('preference', 'fact', 'experience')",
            name="ck_agent_memories_type",
        ),
        sa.CheckConstraint(
            "importance BETWEEN 1 AND 5",
            name="ck_agent_memories_importance",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            [f"{users_name}.user_id"],
            name="agent_memories_user_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="agent_memories_pkey"),
        sa.UniqueConstraint(
            "user_id",
            "memory_type",
            "content_hash",
            name="uq_agent_memories_user_type_hash",
        ),
        schema=schema,
    )
    op.create_index(
        "ix_agent_memories_user_type_updated",
        "agent_memories",
        [
            "user_id",
            "memory_type",
            sa.text("updated_at DESC"),
        ],
        schema=schema,
    )
    op.create_index(
        "ix_agent_memories_user_importance",
        "agent_memories",
        ["user_id", sa.text("importance DESC")],
        schema=schema,
    )
    if bind.dialect.name == "postgresql":
        op.create_index(
            "ix_agent_memories_details_gin",
            "agent_memories",
            ["details"],
            schema=schema,
            postgresql_using="gin",
        )
    else:
        op.create_index(
            "ix_agent_memories_details_gin",
            "agent_memories",
            ["details"],
            schema=schema,
        )


def downgrade() -> None:
    schema = "public" if op.get_bind().dialect.name == "postgresql" else None
    op.drop_index(
        "ix_agent_memories_details_gin",
        table_name="agent_memories",
        schema=schema,
    )
    op.drop_index(
        "ix_agent_memories_user_importance",
        table_name="agent_memories",
        schema=schema,
    )
    op.drop_index(
        "ix_agent_memories_user_type_updated",
        table_name="agent_memories",
        schema=schema,
    )
    op.drop_table("agent_memories", schema=schema)
    op.drop_table("agent_memory_users", schema=schema)
