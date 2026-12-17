import os
from functools import lru_cache

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.exc import ArgumentError
from sqlalchemy.engine import Engine, URL

load_dotenv()


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    database_url = os.getenv("DATABASE_URL")
    if database_url:
        try:
            return create_engine(database_url, pool_pre_ping=True)
        except ArgumentError:
            raise RuntimeError("DATABASE_URL is invalid.") from None

    required_settings = ("DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD")
    missing_settings = [name for name in required_settings if not os.getenv(name)]
    if missing_settings:
        raise RuntimeError(
            "Configure DATABASE_URL or all required DB_* settings on the MCP server."
        )

    try:
        port = int(os.environ["DB_PORT"])
    except ValueError as error:
        raise RuntimeError("DB_PORT must be a valid integer.") from error

    database_url = URL.create(
        "postgresql+psycopg2",
        username=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        host=os.environ["DB_HOST"],
        port=port,
        database=os.environ["DB_NAME"],
    )
    return create_engine(database_url, pool_pre_ping=True)
