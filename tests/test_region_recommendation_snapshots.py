from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from fastapi import FastAPI, HTTPException, Request

from src.connectors import _create_region_recommendation_snapshots_table
from src.routers import places as places_router
from src.schemas import PlaceDiscoveryResult
from src.services.place_discovery import (
    PlaceDiscoveryUnavailableError,
    PlaceDiscoveryUserRateLimitError,
)
from src.services.region_recommendation_snapshots import (
    FAILURE_RETRY_DELAY,
    PROVIDER_VERSION,
    DurableRegionRecommendationService,
    RegionRecommendationSnapshot,
    RegionRecommendationSnapshotRepository,
    SnapshotMetadata,
    StoredRegionRecommendationSnapshot,
    canonical_region_recommendation_query,
)
from src.services import region_recommendation_snapshots as snapshot_module


NOW = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)


def _place(identifier: str = "nol:one") -> PlaceDiscoveryResult:
    return PlaceDiscoveryResult(
        id=identifier,
        name="Place",
        address=None,
        latitude=31.59,
        longitude=130.55,
    )


def _stored(
    *,
    places=(_place(),),
    fetched_at=NOW,
    last_failure_at=None,
    retry_after=None,
    refresh_owner=None,
    refresh_lease_until=None,
):
    return StoredRegionRecommendationSnapshot(
        places=tuple(places),
        fetched_at=fetched_at,
        last_failure_at=last_failure_at,
        retry_after=retry_after,
        refresh_owner=refresh_owner,
        refresh_lease_until=refresh_lease_until,
    )


class _MemoryRepository:
    def __init__(self, state=None) -> None:
        self.state = state
        self.lock = threading.Lock()
        self.get_calls = 0
        self.metadata_calls = 0
        self.failure_calls = 0
        self.release_calls = 0

    def get(self, _query):
        with self.lock:
            self.get_calls += 1
            return self.state

    def get_metadata(self, _query):
        with self.lock:
            self.metadata_calls += 1
            if self.state is None:
                return None
            return SnapshotMetadata(
                fetched_at=self.state.fetched_at,
                last_failure_at=self.state.last_failure_at,
                retry_after=self.state.retry_after,
                refresh_owner=self.state.refresh_owner,
                refresh_lease_until=self.state.refresh_lease_until,
            )

    def try_acquire_refresh(self, _query, owner, now):
        with self.lock:
            if self.state is None:
                self.state = _stored(
                    places=(),
                    fetched_at=None,
                    refresh_owner=owner,
                    refresh_lease_until=now + timedelta(seconds=60),
                )
                return True
            if (
                self.state.refresh_owner
                and self.state.refresh_lease_until
                and self.state.refresh_lease_until > now
            ):
                return self.state.refresh_owner == owner
            self.state = replace(
                self.state,
                refresh_owner=owner,
                refresh_lease_until=now + timedelta(seconds=60),
            )
            return True

    def store_success(self, _query, owner, places, fetched_at):
        with self.lock:
            if self.state is None or self.state.refresh_owner != owner:
                return False
            self.state = _stored(places=places, fetched_at=fetched_at)
            return True

    def record_failure(self, _query, owner, failed_at):
        with self.lock:
            if self.state is None or self.state.refresh_owner != owner:
                return
            self.failure_calls += 1
            self.state = replace(
                self.state,
                last_failure_at=failed_at,
                retry_after=failed_at + FAILURE_RETRY_DELAY,
                refresh_owner=None,
                refresh_lease_until=None,
            )

    def release_refresh(self, _query, owner, *, remove_unused=False):
        with self.lock:
            if self.state is None or self.state.refresh_owner != owner:
                return
            self.release_calls += 1
            if (
                remove_unused
                and self.state.fetched_at is None
                and self.state.last_failure_at is None
            ):
                self.state = None
                return
            self.state = replace(
                self.state,
                refresh_owner=None,
                refresh_lease_until=None,
            )


class _BlockingProvider:
    def __init__(self) -> None:
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def region_recommendations(self, **_kwargs):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return [_place()]


class CanonicalQueryTests(unittest.TestCase):
    def test_key_uses_normalized_query_and_server_provider_version(self):
        first = canonical_region_recommendation_query(
            latitude=31.59,
            longitude=130.55,
            radius_km=5.0,
            area_name="  Kagoshima  City ",
            points=((31.2, 130.2), (31.1, 130.1), (31.2, 130.2)),
        )
        second = canonical_region_recommendation_query(
            latitude=31.59000001,
            longitude=130.55000001,
            radius_km=5,
            area_name="kagoshima city",
            points=((31.1, 130.1), (31.2, 130.2)),
        )

        self.assertEqual(first.cache_key, second.cache_key)
        self.assertEqual(first.query_json, second.query_json)
        self.assertIn(f'"providerVersion":"{PROVIDER_VERSION}"', first.query_json)
        self.assertNotIn("account", first.query_json)

    def test_actual_query_changes_key(self):
        common = dict(
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
            area_name=None,
        )
        first = canonical_region_recommendation_query(**common)
        second = canonical_region_recommendation_query(**{**common, "radius_km": 6})
        self.assertNotEqual(first.cache_key, second.cache_key)


class DurableSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_fresh_snapshot_spends_no_provider_budget(self):
        repository = _MemoryRepository(_stored())
        provider = AsyncMock()
        service = DurableRegionRecommendationService(
            repository=repository, provider=provider, clock=lambda: NOW
        )

        result = await service.get_snapshot(
            requester_id="account-1",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
        )

        self.assertFalse(result.stale)
        self.assertEqual([item.id for item in result.places], ["nol:one"])
        provider.region_recommendations.assert_not_awaited()

    async def test_expired_refresh_bypasses_memory_cache_and_persists_empty(self):
        repository = _MemoryRepository(
            _stored(fetched_at=NOW - timedelta(days=31))
        )
        provider = AsyncMock()
        provider.region_recommendations.return_value = []
        service = DurableRegionRecommendationService(
            repository=repository, provider=provider, clock=lambda: NOW
        )

        result = await service.get_snapshot(
            requester_id="account-1",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
        )

        self.assertFalse(result.stale)
        self.assertEqual(result.places, ())
        self.assertEqual(repository.state.fetched_at, NOW)
        provider.region_recommendations.assert_awaited_once_with(
            requester_id="account-1",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
            area_name=None,
            points=(),
            bypass_cache=True,
            require_complete=True,
        )

    async def test_failed_force_is_stale_but_normal_get_reuses_recent_snapshot(self):
        recent = _stored(fetched_at=NOW - timedelta(days=1))
        repository = _MemoryRepository(recent)
        provider = AsyncMock()
        provider.region_recommendations.side_effect = PlaceDiscoveryUnavailableError(
            "failed"
        )
        service = DurableRegionRecommendationService(
            repository=repository, provider=provider, clock=lambda: NOW
        )

        forced = await service.get_snapshot(
            requester_id="account-1",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
            force=True,
        )
        normal = await service.get_snapshot(
            requester_id="account-2",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
        )

        self.assertTrue(forced.stale)
        self.assertFalse(normal.stale)
        self.assertEqual(normal.fetched_at, recent.fetched_at)
        self.assertEqual(provider.region_recommendations.await_count, 1)

    async def test_expired_failure_cools_down_but_explicit_refresh_retries(self):
        old = _stored(fetched_at=NOW - timedelta(days=31))
        repository = _MemoryRepository(old)
        provider = AsyncMock()
        provider.region_recommendations.side_effect = [
            PlaceDiscoveryUnavailableError("failed"),
            [_place("nol:replacement")],
        ]
        service = DurableRegionRecommendationService(
            repository=repository, provider=provider, clock=lambda: NOW
        )

        failed = await service.get_snapshot(
            requester_id="account-1",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
        )
        cooled = await service.get_snapshot(
            requester_id="account-2",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
        )
        retried = await service.get_snapshot(
            requester_id="account-2",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
            force=True,
        )

        self.assertTrue(failed.stale)
        self.assertTrue(cooled.stale)
        self.assertFalse(retried.stale)
        self.assertEqual(retried.places[0].id, "nol:replacement")
        self.assertEqual(provider.region_recommendations.await_count, 2)

    async def test_cold_failure_cooldown_blocks_get_but_force_retries(self):
        repository = _MemoryRepository()
        provider = AsyncMock()
        provider.region_recommendations.side_effect = [
            PlaceDiscoveryUnavailableError("failed"),
            [],
        ]
        service = DurableRegionRecommendationService(
            repository=repository, provider=provider, clock=lambda: NOW
        )
        arguments = dict(
            requester_id="account-1",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
        )

        with self.assertRaises(PlaceDiscoveryUnavailableError):
            await service.get_snapshot(**arguments)
        with self.assertRaises(PlaceDiscoveryUnavailableError):
            await service.get_snapshot(**arguments)
        refreshed = await service.get_snapshot(**arguments, force=True)

        self.assertFalse(refreshed.stale)
        self.assertEqual(provider.region_recommendations.await_count, 2)

    async def test_user_rate_limit_releases_without_poisoning_shared_snapshot(self):
        repository = _MemoryRepository(
            _stored(fetched_at=NOW - timedelta(days=31))
        )
        provider = AsyncMock()
        provider.region_recommendations.side_effect = PlaceDiscoveryUserRateLimitError(
            "limited"
        )
        service = DurableRegionRecommendationService(
            repository=repository, provider=provider, clock=lambda: NOW
        )

        with self.assertRaises(PlaceDiscoveryUserRateLimitError):
            await service.get_snapshot(
                requester_id="limited-account",
                latitude=31.59,
                longitude=130.55,
                radius_km=5,
            )

        self.assertEqual(repository.failure_calls, 0)
        self.assertEqual(repository.release_calls, 1)
        self.assertIsNone(repository.state.retry_after)

    async def test_cold_user_rate_limit_removes_only_unused_stub(self):
        repository = _MemoryRepository()
        provider = AsyncMock()
        provider.region_recommendations.side_effect = PlaceDiscoveryUserRateLimitError(
            "limited"
        )
        service = DurableRegionRecommendationService(
            repository=repository, provider=provider, clock=lambda: NOW
        )

        with self.assertRaises(PlaceDiscoveryUserRateLimitError):
            await service.get_snapshot(
                requester_id="limited-account",
                latitude=31.59,
                longitude=130.55,
                radius_km=5,
            )

        self.assertIsNone(repository.state)
        self.assertEqual(repository.failure_calls, 0)

    async def test_cancellation_removes_cold_unused_stub(self):
        repository = _MemoryRepository()
        provider = _BlockingProvider()
        service = DurableRegionRecommendationService(
            repository=repository, provider=provider, clock=lambda: NOW
        )
        task = asyncio.create_task(
            service.get_snapshot(
                requester_id="account-1",
                latitude=31.59,
                longitude=130.55,
                radius_km=5,
            )
        )
        await provider.started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertIsNone(repository.state)

    async def test_lease_winner_rechecks_snapshot_before_fetching(self):
        previous = _stored(fetched_at=NOW - timedelta(days=31))

        class RaceRepository(_MemoryRepository):
            def try_acquire_refresh(self, query, owner, now):
                self.state = _stored(
                    places=(_place("nol:winner"),),
                    fetched_at=NOW,
                    refresh_owner=owner,
                    refresh_lease_until=now + timedelta(seconds=60),
                )
                return True

        repository = RaceRepository(previous)
        provider = AsyncMock()
        service = DurableRegionRecommendationService(
            repository=repository, provider=provider, clock=lambda: NOW
        )

        result = await service.get_snapshot(
            requester_id="account-1",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
        )

        self.assertEqual(result.places[0].id, "nol:winner")
        provider.region_recommendations.assert_not_awaited()
        self.assertEqual(repository.release_calls, 1)

    async def test_two_workers_coalesce_one_cold_fetch(self):
        repository = _MemoryRepository()
        provider = _BlockingProvider()
        first_service = DurableRegionRecommendationService(
            repository=repository, provider=provider, clock=lambda: NOW
        )
        second_service = DurableRegionRecommendationService(
            repository=repository, provider=provider, clock=lambda: NOW
        )
        arguments = dict(
            requester_id="account-1",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
        )

        first = asyncio.create_task(first_service.get_snapshot(**arguments))
        await provider.started.wait()
        second = asyncio.create_task(
            second_service.get_snapshot(**{**arguments, "requester_id": "account-2"})
        )
        await asyncio.sleep(0.15)
        provider.release.set()
        first_result, second_result = await asyncio.gather(first, second)

        self.assertEqual(provider.calls, 1)
        self.assertEqual(first_result.places[0].id, "nol:one")
        self.assertEqual(second_result.places[0].id, "nol:one")
        self.assertGreater(repository.metadata_calls, 0)

    async def test_waiter_reacquires_immediately_when_unused_stub_disappears(self):
        active = _stored(
            places=(),
            fetched_at=None,
            refresh_owner="abandoned-owner",
            refresh_lease_until=NOW + timedelta(seconds=60),
        )

        class DisappearingRepository(_MemoryRepository):
            def get_metadata(self, query):
                with self.lock:
                    self.metadata_calls += 1
                    self.state = None
                    return None

        repository = DisappearingRepository(active)
        provider = AsyncMock()
        provider.region_recommendations.return_value = [_place("nol:recovered")]
        service = DurableRegionRecommendationService(
            repository=repository, provider=provider, clock=lambda: NOW
        )

        result = await service.get_snapshot(
            requester_id="account-2",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
        )

        self.assertEqual(result.places[0].id, "nol:recovered")
        self.assertEqual(repository.metadata_calls, 1)
        provider.region_recommendations.assert_awaited_once()


class RouteAndSchemaTests(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_and_refresh_contracts(self):
        snapshot = RegionRecommendationSnapshot(
            places=(_place(),), fetched_at=NOW, stale=False
        )
        service = AsyncMock()
        service.get_snapshot.return_value = snapshot
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/places/region-recommendations/refresh",
                "headers": [(b"x-travel-recommendations", b"1")],
                "query_string": b"",
            }
        )
        with patch.object(
            places_router,
            "get_region_recommendation_snapshot_service",
            return_value=service,
        ):
            read = await places_router.get_region_recommendation_snapshot(
                lat=31.59,
                lng=130.55,
                radiusKm=5,
                user={"account_id": "account-1"},
            )
            refreshed = await places_router.refresh_region_recommendations(
                request=request,
                lat=31.59,
                lng=130.55,
                radiusKm=5,
                user={"account_id": "account-1"},
            )

        self.assertEqual(
            read.model_dump(),
            {
                "places": [read.places[0].model_dump()],
                "fetchedAt": "2026-12-02T03:00:00Z",
                "stale": False,
            },
        )
        self.assertEqual(refreshed.fetchedAt, "2026-12-02T03:00:00Z")
        self.assertEqual(service.get_snapshot.await_args_list[0].kwargs["force"], False)
        self.assertEqual(service.get_snapshot.await_args_list[1].kwargs["force"], True)

    async def test_refresh_requires_custom_header(self):
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/places/region-recommendations/refresh",
                "headers": [],
                "query_string": b"",
            }
        )
        with self.assertRaises(HTTPException) as raised:
            await places_router.refresh_region_recommendations(
                request=request,
                lat=31.59,
                lng=130.55,
                radiusKm=5,
                user={"account_id": "account-1"},
            )
        self.assertEqual(raised.exception.status_code, 403)

    def test_table_is_idempotent_and_has_only_operational_timestamps(self):
        cursor = Mock()
        _create_region_recommendation_snapshots_table(cursor)
        sql = " ".join(cursor.execute.call_args.args[0].split())
        self.assertIn("CREATE TABLE IF NOT EXISTS", sql)
        self.assertIn("places_json LONGTEXT NULL", sql)
        self.assertIn("fetched_at_utc DATETIME(6) NULL", sql)
        self.assertNotIn("created_at_utc", sql)
        self.assertNotIn("updated_at_utc", sql)
        self.assertNotIn("INDEX ", sql)

    def test_repository_uses_noop_upsert_and_safe_unused_stub_delete(self):
        query = canonical_region_recommendation_query(
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
            area_name=None,
        )
        repository = RegionRecommendationSnapshotRepository()

        def database(cursor):
            connection = MagicMock()
            cursor_context = MagicMock()
            cursor_context.__enter__.return_value = cursor
            connection.cursor.return_value = cursor_context

            @contextmanager
            def context():
                yield connection

            return context

        acquire_cursor = MagicMock()
        acquire_cursor.fetchone.return_value = {
            "query_json": query.query_json,
            "refresh_owner": None,
            "refresh_lease_until_utc": None,
        }
        with patch.object(
            snapshot_module,
            "get_db_connection",
            side_effect=database(acquire_cursor),
        ):
            self.assertTrue(
                repository.try_acquire_refresh(query, "owner-1", NOW)
            )
        upsert_sql = " ".join(
            acquire_cursor.execute.call_args_list[0].args[0].split()
        )
        self.assertIn("ON DUPLICATE KEY UPDATE cache_key = VALUES(cache_key)", upsert_sql)
        self.assertNotIn("INSERT IGNORE", upsert_sql)

        release_cursor = MagicMock()
        release_cursor.rowcount = 1
        with patch.object(
            snapshot_module,
            "get_db_connection",
            side_effect=database(release_cursor),
        ):
            repository.release_refresh(
                query, "owner-1", remove_unused=True
            )
        delete_sql = " ".join(
            release_cursor.execute.call_args_list[0].args[0].split()
        )
        self.assertIn("fetched_at_utc IS NULL", delete_sql)
        self.assertIn("last_failure_at_utc IS NULL", delete_sql)
        self.assertEqual(release_cursor.execute.call_count, 1)

    def test_all_three_routes_share_query_and_auth_contract(self):
        app = FastAPI()
        app.include_router(places_router.router)
        paths = app.openapi()["paths"]
        operations = (
            paths["/api/places/region-recommendations"]["get"],
            paths["/api/places/region-recommendations/snapshot"]["get"],
            paths["/api/places/region-recommendations/refresh"]["post"],
        )
        parameters = [
            {
                parameter["name"]: parameter["schema"]
                for parameter in operation["parameters"]
            }
            for operation in operations
        ]
        self.assertEqual(parameters[0], parameters[1])
        self.assertEqual(parameters[1], parameters[2])
        self.assertEqual(
            set(parameters[0]), {"lat", "lng", "radiusKm", "areaName", "point"}
        )

        for path, method in (
            ("/api/places/region-recommendations", "GET"),
            ("/api/places/region-recommendations/snapshot", "GET"),
            ("/api/places/region-recommendations/refresh", "POST"),
        ):
            route = next(
                route
                for route in places_router.router.routes
                if route.path == path and method in route.methods
            )
            self.assertIn(
                places_router.get_current_user,
                [dependency.call for dependency in route.dependant.dependencies],
            )


if __name__ == "__main__":
    unittest.main()
