import hashlib
import json
import logging
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import sqlglot
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlglot import exp

from domain.business_catalog import BUSINESS_CATALOG
from database.connection import get_engine

logger = logging.getLogger(__name__)
mcp = FastMCP("MyFashionHub")
PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_CACHE_VERSION = 1
SCHEMA_CACHE_TTL = timedelta(hours=24)
MAX_RESULT_ROWS = 500


def _source_fingerprint(url: URL) -> str:
    identity = {
        "driver": url.drivername,
        "host": url.host,
        "port": url.port,
        "database": url.database,
        "username": url.username,
    }
    encoded_identity = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded_identity.encode("utf-8")).hexdigest()


def _schema_cache_path(fingerprint: str) -> Path:
    return PROJECT_ROOT / f"database_schema_{fingerprint}.json"


def _is_schema_valid(schema: Any, fingerprint: str) -> bool:
    if (
        not isinstance(schema, dict)
        or schema.get("cache_version") != SCHEMA_CACHE_VERSION
        or schema.get("source_fingerprint") != fingerprint
        or schema.get("dialect") != "postgresql"
    ):
        return False

    generated_at = schema.get("generated_at")
    if not isinstance(generated_at, str):
        return False
    try:
        cache_time = datetime.fromisoformat(generated_at)
    except ValueError:
        return False
    if cache_time.tzinfo is None:
        return False
    cache_age = datetime.now(timezone.utc) - cache_time.astimezone(timezone.utc)
    if cache_age < timedelta(0) or cache_age > SCHEMA_CACHE_TTL:
        return False

    return _is_schema_payload_valid(schema)


def _is_schema_payload_valid(schema: Any) -> bool:
    if not isinstance(schema, dict) or schema.get("dialect") != "postgresql":
        return False
    tables = schema.get("tables")
    return isinstance(tables, list) and all(
        isinstance(table, dict)
        and isinstance(table.get("schema"), str)
        and isinstance(table.get("name"), str)
        and isinstance(table.get("columns"), list)
        and bool(table["columns"])
        and all(
            isinstance(column, dict)
            and isinstance(column.get("name"), str)
            and isinstance(column.get("type"), str)
            for column in table["columns"]
        )
        and isinstance(table.get("foreign_keys"), list)
        for table in tables
    ) and bool(tables)


def _load_schema_cache(
    cache_path: Path, fingerprint: str
) -> dict[str, Any] | None:
    if not cache_path.is_file():
        return None

    try:
        schema = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        logger.warning("Ignoring unreadable schema cache (%s).", type(error).__name__)
        return None

    if not _is_schema_valid(schema, fingerprint):
        logger.warning("Ignoring schema cache with an invalid or expired structure.")
        return None
    return schema


def _write_schema_cache(
    cache_path: Path, fingerprint: str, schema: dict[str, Any]
) -> None:
    cache = {
        "cache_version": SCHEMA_CACHE_VERSION,
        "source_fingerprint": fingerprint,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        **schema,
    }
    temporary_path = cache_path.with_name(
        f"{cache_path.stem}.{uuid4().hex}.tmp"
    )
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path.write_text(json.dumps(cache, indent=2), encoding="utf-8")
    temporary_path.replace(cache_path)


def _read_schema_from_database(
    cache_path: Path, fingerprint: str
) -> dict[str, Any]:
    engine = get_engine()
    column_query = text(
        """
        SELECT table_schema, table_name, column_name, data_type, is_nullable
        FROM information_schema.columns
        WHERE table_schema NOT IN ('information_schema', 'pg_catalog')
        ORDER BY table_schema, table_name, ordinal_position
        """
    )
    primary_key_query = text(
        """
        SELECT tc.table_schema, tc.table_name, kcu.column_name
        FROM information_schema.table_constraints AS tc
        JOIN information_schema.key_column_usage AS kcu
          ON tc.constraint_catalog = kcu.constraint_catalog
         AND tc.constraint_schema = kcu.constraint_schema
         AND tc.constraint_name = kcu.constraint_name
         AND tc.table_schema = kcu.table_schema
         AND tc.table_name = kcu.table_name
        WHERE tc.constraint_type = 'PRIMARY KEY'
          AND tc.table_schema NOT IN ('information_schema', 'pg_catalog')
        """
    )
    foreign_key_query = text(
        """
        SELECT tc.table_schema, tc.table_name, kcu.column_name,
               ccu.table_schema AS referenced_schema,
               ccu.table_name AS referenced_table,
               ccu.column_name AS referenced_column
        FROM information_schema.table_constraints AS tc
        JOIN information_schema.key_column_usage AS kcu
          ON tc.constraint_catalog = kcu.constraint_catalog
         AND tc.constraint_schema = kcu.constraint_schema
         AND tc.constraint_name = kcu.constraint_name
         AND tc.table_schema = kcu.table_schema
         AND tc.table_name = kcu.table_name
        JOIN information_schema.constraint_column_usage AS ccu
          ON tc.constraint_catalog = ccu.constraint_catalog
         AND tc.constraint_schema = ccu.constraint_schema
         AND tc.constraint_name = ccu.constraint_name
        WHERE tc.constraint_type = 'FOREIGN KEY'
          AND tc.table_schema NOT IN ('information_schema', 'pg_catalog')
        ORDER BY tc.table_schema, tc.table_name, tc.constraint_name
        """
    )

    try:
        with engine.connect() as connection:
            column_rows = connection.execute(column_query).mappings().all()
            primary_key_rows = connection.execute(primary_key_query).mappings().all()
            foreign_key_rows = connection.execute(foreign_key_query).mappings().all()
    except SQLAlchemyError:
        raise ToolError(
            "Could not read PostgreSQL schema metadata. Check database connectivity and permissions."
        ) from None

    primary_keys = {
        (row["table_schema"], row["table_name"], row["column_name"])
        for row in primary_key_rows
    }
    tables_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for row in column_rows:
        table_key = (row["table_schema"], row["table_name"])
        table = tables_by_key.setdefault(
            table_key,
            {
                "schema": row["table_schema"],
                "name": row["table_name"],
                "columns": [],
                "foreign_keys": [],
            },
        )
        table["columns"].append(
            {
                "name": row["column_name"],
                "type": row["data_type"],
                "nullable": row["is_nullable"] == "YES",
                "primary_key": (
                    row["table_schema"],
                    row["table_name"],
                    row["column_name"],
                )
                in primary_keys,
            }
        )

    for row in foreign_key_rows:
        table = tables_by_key.get((row["table_schema"], row["table_name"]))
        if table is not None:
            table["foreign_keys"].append(
                {
                    "column": row["column_name"],
                    "referenced_schema": row["referenced_schema"],
                    "referenced_table": row["referenced_table"],
                    "referenced_column": row["referenced_column"],
                }
            )

    schema = {"dialect": "postgresql", "tables": list(tables_by_key.values())}
    if not _is_schema_payload_valid(schema):
        raise ToolError("PostgreSQL returned no usable table and column metadata.")

    try:
        _write_schema_cache(cache_path, fingerprint, schema)
    except OSError:
        raise ToolError("Could not save the database schema cache locally.") from None

    return schema


def _get_database_schema(refresh: bool = False) -> dict[str, Any]:
    engine = get_engine()
    fingerprint = _source_fingerprint(engine.url)
    cache_path = _schema_cache_path(fingerprint)
    cache = None if refresh else _load_schema_cache(cache_path, fingerprint)
    if cache is not None:
        return {"dialect": cache["dialect"], "tables": cache["tables"]}
    return _read_schema_from_database(cache_path, fingerprint)


@mcp.tool()
def get_database_schema(refresh: bool = False) -> dict[str, Any]:
    """Return schema metadata and approved business definitions."""
    return {
        **_get_database_schema(refresh),
        "business_catalog": BUSINESS_CATALOG,
    }


@mcp.tool()
def get_products() -> list[dict[str, Any]]:
    """Return a small read-only sample of product names and categories."""
    try:
        with get_engine().connect() as connection:
            with connection.begin():
                connection.execute(text("SET TRANSACTION READ ONLY"))
                result = connection.execute(
                    text(
                        "SELECT product_id, product_name, category "
                        "FROM products LIMIT 10"
                    )
                )
                return [
                    {key: _json_value(value) for key, value in row.items()}
                    for row in result.mappings()
                ]
    except SQLAlchemyError:
        raise ToolError("Could not read the products table.") from None


def _validate_query(query: str, schema: dict[str, Any]) -> str:
    try:
        statements = sqlglot.parse(query, read="postgres")
    except sqlglot.errors.ParseError:
        raise ToolError("Generated SQL is not valid PostgreSQL.") from None

    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ToolError("Only one read-only SELECT statement is allowed.")

    allowed_tables = {
        (table["schema"].casefold(), table["name"].casefold())
        for table in schema["tables"]
    }
    cte_names = {cte.alias_or_name.casefold() for cte in statements[0].find_all(exp.CTE)}
    for table in statements[0].find_all(exp.Table):
        if not table.db and table.name.casefold() in cte_names:
            continue
        if table.db:
            is_known = (table.db.casefold(), table.name.casefold()) in allowed_tables
        else:
            is_known = any(name == table.name.casefold() for _, name in allowed_tables)
        if not is_known:
            raise ToolError(f"Query references unknown table '{table.name}'.")

    return statements[0].sql(dialect="postgres")


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    return value


@mcp.tool()
def run_sql(query: str) -> dict[str, Any]:
    """Execute one schema-checked SELECT in a read-only PostgreSQL transaction."""
    schema = _get_database_schema()
    validated_query = _validate_query(query, schema)
    limited_query = (
        f"SELECT * FROM ({validated_query}) AS _mcp_result LIMIT {MAX_RESULT_ROWS}"
    )

    try:
        with get_engine().connect() as connection:
            with connection.begin():
                connection.execute(text("SET TRANSACTION READ ONLY"))
                result = connection.exec_driver_sql(limited_query)
                columns = list(result.keys())
                rows = [
                    {key: _json_value(value) for key, value in row.items()}
                    for row in result.mappings()
                ]
    except SQLAlchemyError as error:
        original_error = getattr(error, "orig", None)
        sqlstate = getattr(original_error, "pgcode", None) or getattr(
            original_error, "sqlstate", None
        )
        safe_codes = {
            "42601": "syntax_error",
            "42703": "undefined_column",
            "42P01": "undefined_table",
            "42883": "undefined_function",
            "22P02": "invalid_text_representation",
        }
        error_code = safe_codes.get(sqlstate, "query_error")
        raise ToolError(
            f"PostgreSQL rejected the query ({error_code}). "
            "Check the SQL against the provided schema."
        ) from None

    return {"columns": columns, "rows": rows}


if __name__ == "__main__":
    mcp.run()
# ....