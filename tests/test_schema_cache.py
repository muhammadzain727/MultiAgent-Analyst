import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy.engine import URL

from integrations.mcp import ecommerce_server


class SchemaCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.schema = {
            "dialect": "postgresql",
            "tables": [
                {
                    "schema": "public",
                    "name": "orders",
                    "columns": [{"name": "order_id", "type": "integer"}],
                    "foreign_keys": [],
                }
            ],
        }

    def _url(self, database: str, password: str = "secret") -> URL:
        return URL.create(
            "postgresql+psycopg2",
            username="analytics",
            password=password,
            host="localhost",
            port=5432,
            database=database,
        )

    def test_fingerprint_ignores_password_but_changes_per_database(self) -> None:
        original = ecommerce_server._source_fingerprint(self._url("sales"))
        changed_password = ecommerce_server._source_fingerprint(
            self._url("sales", "rotated-secret")
        )
        other_database = ecommerce_server._source_fingerprint(
            self._url("inventory")
        )

        self.assertEqual(original, changed_password)
        self.assertNotEqual(original, other_database)

    def test_cache_is_reused_only_for_its_source_fingerprint(self) -> None:
        first_fingerprint = ecommerce_server._source_fingerprint(
            self._url("sales")
        )
        second_fingerprint = ecommerce_server._source_fingerprint(
            self._url("inventory")
        )

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(
                ecommerce_server, "PROJECT_ROOT", Path(directory)
            ):
                first_path = ecommerce_server._schema_cache_path(first_fingerprint)
                second_path = ecommerce_server._schema_cache_path(second_fingerprint)
                ecommerce_server._write_schema_cache(
                    first_path, first_fingerprint, self.schema
                )

                cached_schema = ecommerce_server._load_schema_cache(
                    first_path, first_fingerprint
                )
                other_database_cache = ecommerce_server._load_schema_cache(
                    second_path, second_fingerprint
                )
                cache_contents = first_path.read_text(encoding="utf-8")

            self.assertEqual(cached_schema["tables"], self.schema["tables"])
            self.assertIsNone(other_database_cache)
            self.assertNotEqual(first_path, second_path)
            self.assertNotIn("secret", cache_contents)
            self.assertNotIn("password", cache_contents.casefold())

    def test_expired_cache_is_ignored(self) -> None:
        fingerprint = ecommerce_server._source_fingerprint(self._url("sales"))
        expired_cache = {
            "cache_version": ecommerce_server.SCHEMA_CACHE_VERSION,
            "source_fingerprint": fingerprint,
            "generated_at": (
                datetime.now(timezone.utc) - timedelta(days=2)
            ).isoformat(),
            **self.schema,
        }

        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "schema.json"
            cache_path.write_text(json.dumps(expired_cache), encoding="utf-8")

            self.assertIsNone(
                ecommerce_server._load_schema_cache(cache_path, fingerprint)
            )

    def test_schema_lookup_reuses_cache_and_supports_forced_refresh(self) -> None:
        url = self._url("sales")
        fingerprint = ecommerce_server._source_fingerprint(url)
        fresh_schema = {"dialect": "postgresql", "tables": []}

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(ecommerce_server, "PROJECT_ROOT", Path(directory)),
                patch.object(
                    ecommerce_server,
                    "get_engine",
                    return_value=SimpleNamespace(url=url),
                ),
            ):
                cache_path = ecommerce_server._schema_cache_path(fingerprint)
                ecommerce_server._write_schema_cache(
                    cache_path, fingerprint, self.schema
                )
                with patch.object(
                    ecommerce_server,
                    "_read_schema_from_database",
                    return_value=fresh_schema,
                ) as read_schema:
                    cached = ecommerce_server._get_database_schema()
                    read_schema.assert_not_called()

                    refreshed = ecommerce_server._get_database_schema(
                        refresh=True
                    )

        self.assertEqual(cached, self.schema)
        self.assertEqual(refreshed, fresh_schema)
        read_schema.assert_called_once_with(cache_path, fingerprint)


if __name__ == "__main__":
    unittest.main()
