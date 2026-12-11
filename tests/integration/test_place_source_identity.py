"""Opt-in MariaDB integration tests for stored travel-place source identity.

Run from ``travel-api-fastapi`` with a disposable MariaDB available::

    RUN_PLACE_SOURCE_IDENTITY_INTEGRATION=1 \
    PLACE_IDENTITY_TEST_DB_HOST=127.0.0.1 \
    PLACE_IDENTITY_TEST_DB_PORT=33306 \
    .venv/bin/python -m unittest \
      tests.integration.test_place_source_identity -v

The suite creates and clears only the fixed ``*_test`` scratch database.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import unittest

from fastapi import HTTPException
from pymysql.err import IntegrityError


SCRATCH_DATABASE = "travel_place_source_identity_integration_test"
FORBIDDEN_DATABASES = {"travelnote", "travel", "mysql", "information_schema"}
OWNER = {
    "account_id": "source-owner-1",
    "login_id": "source-owner",
    "name": "Source Owner",
    "email": "source-owner@example.test",
    "permission": "user",
}
OTHER_OWNER = {
    "account_id": "source-owner-2",
    "login_id": "other-source-owner",
    "name": "Other Source Owner",
    "email": "other-source-owner@example.test",
    "permission": "user",
}


@unittest.skipUnless(
    os.environ.get("RUN_PLACE_SOURCE_IDENTITY_INTEGRATION") == "1",
    "set RUN_PLACE_SOURCE_IDENTITY_INTEGRATION=1 to use scratch MariaDB",
)
class PlaceSourceIdentityIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._original_environment = {
            name: os.environ.get(name) for name in ("DB_HOST", "DB_PORT", "DB_NAME")
        }
        cls.addClassCleanup(cls._restore_environment)
        os.environ["DB_HOST"] = os.environ.get(
            "PLACE_IDENTITY_TEST_DB_HOST", "127.0.0.1"
        )
        os.environ["DB_PORT"] = os.environ.get(
            "PLACE_IDENTITY_TEST_DB_PORT", "33306"
        )
        os.environ["DB_NAME"] = SCRATCH_DATABASE

        from src.connectors import DB_CONFIG, get_db_connection, init_db
        from src.routers import places
        from src.schemas import TravelPlaceCreateRequest

        cls.db_config = DB_CONFIG
        cls._original_db_config = DB_CONFIG.copy()
        cls.addClassCleanup(cls._restore_db_config)
        DB_CONFIG.update(
            host=os.environ["DB_HOST"],
            port=int(os.environ["DB_PORT"]),
            database=SCRATCH_DATABASE,
        )
        cls._assert_scratch_database(DB_CONFIG["database"])
        init_db()
        init_db()

        cls.get_db_connection = staticmethod(get_db_connection)
        cls.places = places
        cls.TravelPlaceCreateRequest = TravelPlaceCreateRequest

    @classmethod
    def _assert_scratch_database(cls, database: str) -> None:
        if not database.endswith("_test") or database in FORBIDDEN_DATABASES:
            raise RuntimeError(f"refusing non-scratch database: {database!r}")
        env_file = Path(__file__).resolve().parents[2] / ".env"
        if not env_file.exists():
            return
        for line in env_file.read_text().splitlines():
            if line.strip().startswith("DB_NAME="):
                configured = line.split("=", 1)[1].strip()
                if configured == database:
                    raise RuntimeError(
                        "scratch database matches the configured user database"
                    )

    @classmethod
    def _restore_db_config(cls) -> None:
        cls.db_config.clear()
        cls.db_config.update(cls._original_db_config)

    @classmethod
    def _restore_environment(cls) -> None:
        for name, value in cls._original_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def setUp(self) -> None:
        with self.get_db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute("DELETE FROM travel_places")

    def tearDown(self) -> None:
        self.setUp()

    def test_init_is_idempotent_and_installs_active_owner_unique_key(self) -> None:
        with self.get_db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT COLUMN_NAME
                    FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = %s AND TABLE_NAME = 'travel_places'
                      AND COLUMN_NAME IN (
                          'source_provider', 'source_place_id',
                          'source_identity_active'
                      )
                    """,
                    (SCRATCH_DATABASE,),
                )
                columns = {row["COLUMN_NAME"] for row in cursor.fetchall()}
                cursor.execute(
                    """
                    SELECT NON_UNIQUE
                    FROM information_schema.STATISTICS
                    WHERE TABLE_SCHEMA = %s AND TABLE_NAME = 'travel_places'
                      AND INDEX_NAME = 'uq_place_owner_active_source'
                    LIMIT 1
                    """,
                    (SCRATCH_DATABASE,),
                )
                index = cursor.fetchone()

        self.assertEqual(
            columns,
            {"source_provider", "source_place_id", "source_identity_active"},
        )
        self.assertEqual(index["NON_UNIQUE"], 0)

    def test_repeated_create_returns_owner_canonical_row(self) -> None:
        first = asyncio.run(
            self.places.create_place(
                self._request("Canonical", "naver", "2061355349"), OWNER
            )
        )
        repeated = asyncio.run(
            self.places.create_place(
                self._request("Changed retry payload", "naver", "2061355349"),
                OWNER,
            )
        )
        other_owner = asyncio.run(
            self.places.create_place(
                self._request("Other owner's place", "naver", "2061355349"),
                OTHER_OWNER,
            )
        )

        self.assertEqual(repeated.id, first.id)
        self.assertEqual(repeated.name, "Canonical")
        self.assertNotEqual(other_owner.id, first.id)
        with self.get_db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) AS count FROM travel_places "
                    "WHERE source_provider = 'naver' "
                    "AND source_place_id = '2061355349'"
                )
                self.assertEqual(cursor.fetchone()["count"], 2)

    def test_deleted_identity_can_be_resaved_but_old_row_cannot_be_restored(self) -> None:
        deleted = asyncio.run(
            self.places.create_place(
                self._request("Deleted", "google", "ChIJ-source"), OWNER
            )
        )
        asyncio.run(self.places.delete_place(deleted.id, OWNER))
        active = asyncio.run(
            self.places.create_place(
                self._request("Replacement", "google", "ChIJ-source"), OWNER
            )
        )

        self.assertNotEqual(active.id, deleted.id)
        with self.assertRaises(HTTPException) as raised:
            asyncio.run(self.places.restore_place(deleted.id, OWNER))
        self.assertEqual(raised.exception.status_code, 409)

    def test_null_identity_keeps_same_location_businesses_distinct(self) -> None:
        first = asyncio.run(
            self.places.create_place(self._request("Suite 101"), OWNER)
        )
        second = asyncio.run(
            self.places.create_place(self._request("Suite 102"), OWNER)
        )

        self.assertNotEqual(first.id, second.id)
        self.assertIsNone(first.sourceProvider)
        self.assertIsNone(second.sourcePlaceId)

    def test_database_rejects_concurrent_active_duplicate(self) -> None:
        self._insert_raw("raw-1", deleted=False)
        with self.assertRaises(IntegrityError):
            self._insert_raw("raw-2", deleted=False)
        self._insert_raw("raw-deleted", deleted=True)

    def _request(
        self,
        name: str,
        source_provider: str | None = None,
        source_place_id: str | None = None,
    ):
        return self.TravelPlaceCreateRequest(
            name=name,
            latitude=37.5,
            longitude=127.0,
            sourceProvider=source_provider,
            sourcePlaceId=source_place_id,
        )

    def _insert_raw(self, place_id: str, *, deleted: bool) -> None:
        with self.get_db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO travel_places (
                        id, name, latitude, longitude,
                        owner_account_id, owner_login_id, owner_name,
                        source_provider, source_place_id, deleted_at
                    ) VALUES (%s, %s, 37.5, 127.0, %s, %s, %s,
                              'photon', 'photon:node:1',
                              IF(%s, CURRENT_TIMESTAMP, NULL))
                    """,
                    (
                        place_id,
                        place_id,
                        OWNER["account_id"],
                        OWNER["login_id"],
                        OWNER["name"],
                        deleted,
                    ),
                )


if __name__ == "__main__":
    unittest.main()
