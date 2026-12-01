"""Opt-in MariaDB integration tests for durable region recommendations.

Prerequisites: MariaDB must listen on ``127.0.0.1:33306`` (or the host/port
selected by ``REGION_SNAPSHOT_TEST_DB_HOST`` / ``REGION_SNAPSHOT_TEST_DB_PORT``),
and the current environment or Travel ``.env`` must provide credentials allowed
to create and use the fixed scratch database below.

Run from ``travel-api-fastapi``::

    RUN_REGION_SNAPSHOT_INTEGRATION=1 \
    REGION_SNAPSHOT_TEST_DB_HOST=127.0.0.1 \
    REGION_SNAPSHOT_TEST_DB_PORT=33306 \
    ../todo-api-fastapi/venv/bin/python -m unittest \
      tests.integration.test_region_recommendation_snapshot -v

Every provider is an in-process test double. No NOL or other external provider
request is made, and cleanup is table-scoped inside the ``*_test`` database.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import multiprocessing
import os
from pathlib import Path
import time
import unittest


SCRATCH_DATABASE = "travel_region_recommendation_snapshot_integration_test"
SNAPSHOT_TABLE = "travel_region_recommendation_snapshots"
QUERY_ARGUMENTS = {
    "requester_id": "snapshot-integration-account",
    "latitude": 31.5914152,
    "longitude": 130.5555641,
    "radius_km": 2.0,
    "area_name": "Kagoshima",
    "points": ((31.601, 130.565),),
}
FORBIDDEN_DATABASES = {"travelnote", "travel", "mysql", "information_schema"}


class _Provider:
    def __init__(self, places=None, error: BaseException | None = None) -> None:
        self.places = list(places or [])
        self.error = error
        self.calls: list[dict] = []

    async def region_recommendations(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return [place.model_copy() for place in self.places]


def _cross_worker(
    database: str,
    host: str,
    port: int,
    start,
    provider_entered,
    provider_release,
    provider_calls,
    ready_results,
    results,
) -> None:
    os.environ["DB_HOST"] = host
    os.environ["DB_PORT"] = str(port)
    os.environ["DB_NAME"] = database

    from src.connectors import DB_CONFIG
    from src.schemas import PlaceDiscoveryResult
    from src.services.region_recommendation_snapshots import (
        DurableRegionRecommendationService,
        RegionRecommendationSnapshotRepository,
    )

    DB_CONFIG.update(host=host, port=port, database=database)

    class BlockingProvider:
        async def region_recommendations(self, **_kwargs):
            with provider_calls.get_lock():
                provider_calls.value += 1
            provider_entered.set()
            if not provider_release.wait(10):
                raise TimeoutError("cross-worker provider release timed out")
            return [
                PlaceDiscoveryResult(
                    id="snapshot:cross-worker",
                    name="Cross-worker result",
                    address="Scratch fixture",
                    latitude=31.5914152,
                    longitude=130.5555641,
                )
            ]

    ready_results.put("ready")
    if not start.wait(10):
        results.put(("error", "cross-worker start timed out"))
        return
    try:
        service = DurableRegionRecommendationService(
            repository=RegionRecommendationSnapshotRepository(),
            provider=BlockingProvider(),
        )
        snapshot = asyncio.run(service.get_snapshot(**QUERY_ARGUMENTS))
        results.put(("ok", [place.id for place in snapshot.places]))
    except BaseException as error:  # pragma: no cover - reported to the parent
        results.put(("error", f"{type(error).__name__}: {error}"))


@unittest.skipUnless(
    os.environ.get("RUN_REGION_SNAPSHOT_INTEGRATION") == "1",
    "set RUN_REGION_SNAPSHOT_INTEGRATION=1 to use scratch MariaDB",
)
class RegionRecommendationSnapshotIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._original_environment = {
            name: os.environ.get(name) for name in ("DB_HOST", "DB_PORT", "DB_NAME")
        }
        cls.addClassCleanup(cls._restore_environment)
        os.environ["DB_HOST"] = os.environ.get(
            "REGION_SNAPSHOT_TEST_DB_HOST", "127.0.0.1"
        )
        os.environ["DB_PORT"] = os.environ.get(
            "REGION_SNAPSHOT_TEST_DB_PORT", "33306"
        )
        os.environ["DB_NAME"] = SCRATCH_DATABASE

        from src.connectors import DB_CONFIG, get_db_connection, init_db
        from src.schemas import PlaceDiscoveryResult
        from src.services import region_recommendation_snapshots as snapshots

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

        cls.get_db_connection = staticmethod(get_db_connection)
        cls.PlaceDiscoveryResult = PlaceDiscoveryResult
        cls.snapshots = snapshots

    @classmethod
    def _assert_scratch_database(cls, database: str) -> None:
        if not database.endswith("_test") or database in FORBIDDEN_DATABASES:
            raise RuntimeError(f"refusing non-scratch database: {database!r}")
        configured = cls._dotenv_database()
        if configured and configured == database:
            raise RuntimeError("scratch database matches the configured user database")

    @staticmethod
    def _dotenv_database() -> str | None:
        env_file = Path(__file__).resolve().parents[2] / ".env"
        if not env_file.exists():
            return None
        for line in env_file.read_text().splitlines():
            if line.strip().startswith("DB_NAME="):
                return line.split("=", 1)[1].strip() or None
        return None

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
        self._clear_snapshots()
        self.started_at = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self._clear_snapshots()

    def test_cold_miss_persists_snapshot_row_in_mariadb(self) -> None:
        provider = _Provider([self._place("cold")])

        snapshot = self._run(self._service(provider, self.started_at))
        row = self._row()

        self.assertEqual([place.id for place in snapshot.places], ["snapshot:cold"])
        self.assertEqual(provider.calls[0]["bypass_cache"], True)
        self.assertEqual(provider.calls[0]["require_complete"], True)
        self.assertEqual(row["provider_version"], "nol-region-v1")
        self.assertEqual(json.loads(row["places_json"])[0]["id"], "snapshot:cold")
        self.assertEqual(row["fetched_at_utc"], self.started_at.replace(tzinfo=None))

    def test_fresh_repository_instance_reads_cache_without_provider_call(self) -> None:
        self._run(self._service(_Provider([self._place("cached")]), self.started_at))
        provider = _Provider(error=AssertionError("provider must not be called"))

        snapshot = self._run(
            self._service(provider, self.started_at + timedelta(days=1))
        )

        self.assertEqual([place.id for place in snapshot.places], ["snapshot:cached"])
        self.assertEqual(provider.calls, [])
        self.assertFalse(snapshot.stale)

    def test_snapshot_refreshes_at_exactly_thirty_days(self) -> None:
        self._run(self._service(_Provider([self._place("old")]), self.started_at))
        provider = _Provider([self._place("thirty-days")])
        transition = self.started_at + timedelta(days=30)

        snapshot = self._run(self._service(provider, transition))

        self.assertEqual(len(provider.calls), 1)
        self.assertEqual([place.id for place in snapshot.places], ["snapshot:thirty-days"])
        self.assertEqual(self._row()["fetched_at_utc"], transition.replace(tzinfo=None))

    def test_force_refresh_replaces_fresh_snapshot(self) -> None:
        self._run(self._service(_Provider([self._place("old")]), self.started_at))
        provider = _Provider([self._place("forced")])
        refreshed_at = self.started_at + timedelta(hours=1)

        snapshot = self._run(
            self._service(provider, refreshed_at), force=True
        )

        self.assertEqual(len(provider.calls), 1)
        self.assertEqual([place.id for place in snapshot.places], ["snapshot:forced"])
        self.assertEqual(self._row()["fetched_at_utc"], refreshed_at.replace(tzinfo=None))

    def test_failed_refresh_preserves_snapshot_payload_and_timestamp(self) -> None:
        self._run(self._service(_Provider([self._place("survives")]), self.started_at))
        before = self._row()
        provider = _Provider(
            error=self.snapshots.PlaceDiscoveryUnavailableError("mock failure")
        )

        snapshot = self._run(
            self._service(provider, self.started_at + timedelta(days=31))
        )
        after = self._row()

        self.assertTrue(snapshot.stale)
        self.assertEqual([place.id for place in snapshot.places], ["snapshot:survives"])
        self.assertEqual(after["places_json"], before["places_json"])
        self.assertEqual(after["fetched_at_utc"], before["fetched_at_utc"])
        self.assertIsNotNone(after["last_failure_at_utc"])

    def test_separate_processes_collapse_same_query_refresh(self) -> None:
        context = multiprocessing.get_context("spawn")
        start = context.Event()
        provider_entered = context.Event()
        provider_release = context.Event()
        provider_calls = context.Value("i", 0)
        ready_results = context.Queue()
        results = context.Queue()
        workers = [
            context.Process(
                target=_cross_worker,
                args=(
                    SCRATCH_DATABASE,
                    self.db_config["host"],
                    self.db_config["port"],
                    start,
                    provider_entered,
                    provider_release,
                    provider_calls,
                    ready_results,
                    results,
                ),
            )
            for _ in range(2)
        ]
        try:
            for worker in workers:
                worker.start()
            self.assertEqual([ready_results.get(timeout=10) for _ in workers], ["ready"] * 2)
            start.set()
            self.assertTrue(provider_entered.wait(10), "provider was never entered")
            time.sleep(0.4)
            provider_release.set()
            outcomes = [results.get(timeout=15) for _ in workers]
            for worker in workers:
                worker.join(timeout=15)

            self.assertEqual(outcomes, [
                ("ok", ["snapshot:cross-worker"]),
                ("ok", ["snapshot:cross-worker"]),
            ])
            self.assertEqual(provider_calls.value, 1)
        finally:
            start.set()
            provider_release.set()
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                worker.join(timeout=5)
            for channel in (ready_results, results):
                channel.close()
                channel.join_thread()

    def _service(self, provider: _Provider, now: datetime):
        return self.snapshots.DurableRegionRecommendationService(
            repository=self.snapshots.RegionRecommendationSnapshotRepository(),
            provider=provider,
            clock=lambda: now,
        )

    def _run(self, service, **overrides):
        return asyncio.run(service.get_snapshot(**QUERY_ARGUMENTS, **overrides))

    def _place(self, suffix: str):
        return self.PlaceDiscoveryResult(
            id=f"snapshot:{suffix}",
            name=f"Snapshot {suffix}",
            address="Scratch fixture",
            latitude=31.5914152,
            longitude=130.5555641,
            rating=4.5,
            reviewCount=3,
        )

    def _row(self) -> dict:
        with self.get_db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(f"SELECT * FROM `{SNAPSHOT_TABLE}`")
                rows = cursor.fetchall()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def _clear_snapshots(self) -> None:
        self._assert_scratch_database(self.db_config["database"])
        with self.get_db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(f"DELETE FROM `{SNAPSHOT_TABLE}`")


if __name__ == "__main__":
    unittest.main()
