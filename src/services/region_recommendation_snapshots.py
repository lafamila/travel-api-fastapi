from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import time
from typing import Callable
from uuid import uuid4

from ..connectors import get_db_connection
from ..schemas import PlaceDiscoveryResult, RegionRecommendationSnapshotResponse
from .place_discovery import (
    PlaceDiscoveryUnavailableError,
    PlaceDiscoveryUserRateLimitError,
    get_nol_place_discovery_service,
    normalize_region_anchors,
)


PROVIDER_VERSION = "nol-region-v1"
SNAPSHOT_TTL = timedelta(days=30)
FAILURE_RETRY_DELAY = timedelta(minutes=5)
REFRESH_LEASE_DURATION = timedelta(seconds=60)
REFRESH_WAIT_SECONDS = 30.0
REFRESH_POLL_SECONDS = 0.1
REFRESH_MAX_POLL_SECONDS = 1.0


@dataclass(frozen=True)
class RegionRecommendationQuery:
    cache_key: str
    query_json: str
    anchors: tuple[tuple[float, float], ...]
    radius_km: float
    area_name: str | None


@dataclass(frozen=True)
class SnapshotMetadata:
    fetched_at: datetime | None
    last_failure_at: datetime | None
    retry_after: datetime | None
    refresh_owner: str | None
    refresh_lease_until: datetime | None

    @property
    def has_snapshot(self) -> bool:
        return self.fetched_at is not None


@dataclass(frozen=True)
class StoredRegionRecommendationSnapshot(SnapshotMetadata):
    places: tuple[PlaceDiscoveryResult, ...]


@dataclass(frozen=True)
class RegionRecommendationSnapshot:
    places: tuple[PlaceDiscoveryResult, ...]
    fetched_at: datetime
    stale: bool

    def response(self) -> RegionRecommendationSnapshotResponse:
        return RegionRecommendationSnapshotResponse(
            places=[item.model_copy() for item in self.places],
            fetchedAt=_iso_utc(self.fetched_at),
            stale=self.stale,
        )


class RegionRecommendationSnapshotRepository:
    def get(
        self, query: RegionRecommendationQuery
    ) -> StoredRegionRecommendationSnapshot | None:
        row = self._select(query, include_places=True)
        return _stored_snapshot(row) if row is not None else None

    def get_metadata(self, query: RegionRecommendationQuery) -> SnapshotMetadata | None:
        row = self._select(query, include_places=False)
        return _snapshot_metadata(row) if row is not None else None

    def _select(self, query: RegionRecommendationQuery, *, include_places: bool):
        columns = "places_json, " if include_places else ""
        with get_db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT query_json, {columns}fetched_at_utc,
                           last_failure_at_utc, retry_after_utc,
                           refresh_owner, refresh_lease_until_utc
                    FROM travel_region_recommendation_snapshots
                    WHERE cache_key = %s
                    """,
                    (query.cache_key,),
                )
                row = cursor.fetchone()
        if row is not None and row["query_json"] != query.query_json:
            raise PlaceDiscoveryUnavailableError(
                "Region recommendation cache key collision"
            )
        return row

    def try_acquire_refresh(
        self,
        query: RegionRecommendationQuery,
        owner: str,
        now: datetime,
    ) -> bool:
        lease_until = now + REFRESH_LEASE_DURATION
        with get_db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO travel_region_recommendation_snapshots
                        (cache_key, provider_version, query_json)
                    VALUES (%s, %s, %s)
                    ON DUPLICATE KEY UPDATE cache_key = VALUES(cache_key)
                    """,
                    (query.cache_key, PROVIDER_VERSION, query.query_json),
                )
                cursor.execute(
                    """
                    SELECT query_json, refresh_owner, refresh_lease_until_utc
                    FROM travel_region_recommendation_snapshots
                    WHERE cache_key = %s
                    FOR UPDATE
                    """,
                    (query.cache_key,),
                )
                row = cursor.fetchone()
                if row is None or row["query_json"] != query.query_json:
                    raise PlaceDiscoveryUnavailableError(
                        "Region recommendation cache key collision"
                    )
                current_owner = row.get("refresh_owner")
                current_lease = _aware_utc(row.get("refresh_lease_until_utc"))
                if current_owner and current_lease and current_lease > now:
                    return current_owner == owner
                cursor.execute(
                    """
                    UPDATE travel_region_recommendation_snapshots
                    SET refresh_owner = %s, refresh_lease_until_utc = %s
                    WHERE cache_key = %s
                    """,
                    (owner, _naive_utc(lease_until), query.cache_key),
                )
        return True

    def store_success(
        self,
        query: RegionRecommendationQuery,
        owner: str,
        places: list[PlaceDiscoveryResult],
        fetched_at: datetime,
    ) -> bool:
        payload = json.dumps(
            [item.model_dump(mode="json", exclude_unset=True) for item in places],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        with get_db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE travel_region_recommendation_snapshots
                    SET places_json = %s, fetched_at_utc = %s,
                        last_failure_at_utc = NULL, retry_after_utc = NULL,
                        refresh_owner = NULL, refresh_lease_until_utc = NULL
                    WHERE cache_key = %s AND refresh_owner = %s
                    """,
                    (
                        payload,
                        _naive_utc(fetched_at),
                        query.cache_key,
                        owner,
                    ),
                )
                return cursor.rowcount == 1

    def record_failure(
        self,
        query: RegionRecommendationQuery,
        owner: str,
        failed_at: datetime,
    ) -> None:
        with get_db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE travel_region_recommendation_snapshots
                    SET last_failure_at_utc = %s, retry_after_utc = %s,
                        refresh_owner = NULL, refresh_lease_until_utc = NULL
                    WHERE cache_key = %s AND refresh_owner = %s
                    """,
                    (
                        _naive_utc(failed_at),
                        _naive_utc(failed_at + FAILURE_RETRY_DELAY),
                        query.cache_key,
                        owner,
                    ),
                )

    def release_refresh(
        self,
        query: RegionRecommendationQuery,
        owner: str,
        *,
        remove_unused: bool = False,
    ) -> None:
        with get_db_connection() as connection:
            with connection.cursor() as cursor:
                if remove_unused:
                    cursor.execute(
                        """
                        DELETE FROM travel_region_recommendation_snapshots
                        WHERE cache_key = %s AND refresh_owner = %s
                          AND fetched_at_utc IS NULL
                          AND last_failure_at_utc IS NULL
                        """,
                        (query.cache_key, owner),
                    )
                    if cursor.rowcount == 1:
                        return
                cursor.execute(
                    """
                    UPDATE travel_region_recommendation_snapshots
                    SET refresh_owner = NULL, refresh_lease_until_utc = NULL
                    WHERE cache_key = %s AND refresh_owner = %s
                    """,
                    (query.cache_key, owner),
                )


class DurableRegionRecommendationService:
    def __init__(
        self,
        *,
        repository: RegionRecommendationSnapshotRepository | None = None,
        provider=None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.repository = repository or RegionRecommendationSnapshotRepository()
        self.provider = provider
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def get_snapshot(
        self,
        *,
        requester_id: str,
        latitude: float,
        longitude: float,
        radius_km: float,
        area_name: str | None = None,
        points: tuple[tuple[float, float], ...] = (),
        force: bool = False,
    ) -> RegionRecommendationSnapshot:
        query = canonical_region_recommendation_query(
            latitude=latitude,
            longitude=longitude,
            radius_km=radius_km,
            area_name=area_name,
            points=points,
        )
        now = self.clock()
        stored = await asyncio.to_thread(self.repository.get, query)
        if stored is not None:
            if not force and not _snapshot_is_stale(stored, now):
                return _require_snapshot(stored, stale=False)
            if not force and _failure_cooldown_active(stored, now):
                return _require_snapshot(stored, stale=True)

        return await self._refresh(
            query=query,
            requester_id=requester_id,
            previous=stored,
            force=force,
        )

    async def _refresh(
        self,
        *,
        query: RegionRecommendationQuery,
        requester_id: str,
        previous: StoredRegionRecommendationSnapshot | None,
        force: bool,
    ) -> RegionRecommendationSnapshot:
        owner = str(uuid4())
        acquired = await asyncio.to_thread(
            self.repository.try_acquire_refresh,
            query,
            owner,
            self.clock(),
        )
        if not acquired:
            metadata = await self._wait_for_refresh(query)
            if metadata is not None:
                if not force and _failure_cooldown_active(metadata, self.clock()):
                    return await self._load_waiter_fallback(query)
                if not metadata.refresh_owner and metadata.has_snapshot:
                    return await self._load_completed_snapshot(query)
            acquired = await asyncio.to_thread(
                self.repository.try_acquire_refresh,
                query,
                owner,
                self.clock(),
            )
            if not acquired:
                if previous is not None and previous.has_snapshot:
                    return _require_snapshot(previous, stale=True)
                raise PlaceDiscoveryUnavailableError(
                    "Region recommendation refresh is already in progress"
                )

        claimed = await asyncio.to_thread(self.repository.get, query)
        if claimed is None:
            await asyncio.to_thread(self.repository.release_refresh, query, owner)
            raise PlaceDiscoveryUnavailableError(
                "Region recommendation refresh state was lost"
            )
        if _completed_since(previous, claimed) or (
            not force and not _snapshot_is_stale(claimed, self.clock())
        ):
            await asyncio.to_thread(self.repository.release_refresh, query, owner)
            return _require_snapshot(
                claimed,
                stale=_snapshot_is_stale(claimed, self.clock()),
            )
        if not force and _failure_cooldown_active(claimed, self.clock()):
            await asyncio.to_thread(self.repository.release_refresh, query, owner)
            return _require_snapshot(claimed, stale=True)

        provider = self.provider or get_nol_place_discovery_service()
        try:
            places = await provider.region_recommendations(
                requester_id=requester_id,
                latitude=query.anchors[0][0],
                longitude=query.anchors[0][1],
                radius_km=query.radius_km,
                area_name=query.area_name,
                points=query.anchors[1:],
                bypass_cache=True,
                require_complete=True,
            )
            fetched_at = self.clock()
            stored = await asyncio.to_thread(
                self.repository.store_success,
                query,
                owner,
                places,
                fetched_at,
            )
            if stored:
                return RegionRecommendationSnapshot(
                    places=tuple(item.model_copy() for item in places),
                    fetched_at=fetched_at,
                    stale=False,
                )
            return await self._load_completed_snapshot(query)
        except PlaceDiscoveryUserRateLimitError:
            await asyncio.to_thread(
                self.repository.release_refresh,
                query,
                owner,
                remove_unused=True,
            )
            raise
        except asyncio.CancelledError:
            await asyncio.shield(
                asyncio.to_thread(
                    self.repository.release_refresh,
                    query,
                    owner,
                    remove_unused=True,
                )
            )
            raise
        except Exception:
            await asyncio.to_thread(
                self.repository.record_failure,
                query,
                owner,
                self.clock(),
            )
            latest = await asyncio.to_thread(self.repository.get, query)
            fallback = latest if latest and latest.has_snapshot else previous
            if fallback is not None and fallback.has_snapshot:
                return _require_snapshot(fallback, stale=True)
            raise

    async def _wait_for_refresh(
        self, query: RegionRecommendationQuery
    ) -> SnapshotMetadata | None:
        deadline = time.monotonic() + REFRESH_WAIT_SECONDS
        delay = REFRESH_POLL_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(delay)
            metadata = await asyncio.to_thread(self.repository.get_metadata, query)
            if metadata is None:
                return None
            lease_until = metadata.refresh_lease_until
            if (
                not metadata.refresh_owner
                or not lease_until
                or lease_until <= self.clock()
            ):
                return metadata
            delay = min(delay * 2, REFRESH_MAX_POLL_SECONDS)
        return await asyncio.to_thread(self.repository.get_metadata, query)

    async def _load_waiter_fallback(
        self, query: RegionRecommendationQuery
    ) -> RegionRecommendationSnapshot:
        stored = await asyncio.to_thread(self.repository.get, query)
        return _require_snapshot(stored, stale=True)

    async def _load_completed_snapshot(
        self, query: RegionRecommendationQuery
    ) -> RegionRecommendationSnapshot:
        stored = await asyncio.to_thread(self.repository.get, query)
        if stored is None:
            raise PlaceDiscoveryUnavailableError(
                "Region recommendations have not been fetched successfully"
            )
        return _require_snapshot(
            stored,
            stale=_snapshot_is_stale(stored, self.clock()),
        )


def canonical_region_recommendation_query(
    *,
    latitude: float,
    longitude: float,
    radius_km: float,
    area_name: str | None,
    points: tuple[tuple[float, float], ...] = (),
) -> RegionRecommendationQuery:
    anchors = normalize_region_anchors(latitude, longitude, points)
    normalized_area = " ".join((area_name or "").split()) or None
    canonical = {
        "providerVersion": PROVIDER_VERSION,
        "anchors": [
            [f"{anchor[0]:.7f}", f"{anchor[1]:.7f}"] for anchor in anchors
        ],
        "radiusKm": _canonical_number(radius_km),
        "areaName": normalized_area.casefold() if normalized_area else None,
    }
    query_json = json.dumps(
        canonical,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return RegionRecommendationQuery(
        cache_key=hashlib.sha256(query_json.encode("utf-8")).hexdigest(),
        query_json=query_json,
        anchors=anchors,
        radius_km=radius_km,
        area_name=normalized_area,
    )


def _snapshot_metadata(row: dict) -> SnapshotMetadata:
    return SnapshotMetadata(
        fetched_at=_aware_utc(row.get("fetched_at_utc")),
        last_failure_at=_aware_utc(row.get("last_failure_at_utc")),
        retry_after=_aware_utc(row.get("retry_after_utc")),
        refresh_owner=row.get("refresh_owner"),
        refresh_lease_until=_aware_utc(row.get("refresh_lease_until_utc")),
    )


def _stored_snapshot(row: dict) -> StoredRegionRecommendationSnapshot:
    places: tuple[PlaceDiscoveryResult, ...] = ()
    raw_places = row.get("places_json")
    if raw_places is not None:
        try:
            decoded = json.loads(raw_places)
            if not isinstance(decoded, list):
                raise ValueError("snapshot places must be a list")
            places = tuple(PlaceDiscoveryResult.model_validate(item) for item in decoded)
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise PlaceDiscoveryUnavailableError(
                "Stored region recommendations are invalid"
            ) from error
    metadata = _snapshot_metadata(row)
    return StoredRegionRecommendationSnapshot(
        places=places,
        fetched_at=metadata.fetched_at,
        last_failure_at=metadata.last_failure_at,
        retry_after=metadata.retry_after,
        refresh_owner=metadata.refresh_owner,
        refresh_lease_until=metadata.refresh_lease_until,
    )


def _completed_since(
    previous: StoredRegionRecommendationSnapshot | None,
    current: StoredRegionRecommendationSnapshot,
) -> bool:
    if not current.has_snapshot:
        return False
    return previous is None or previous.fetched_at != current.fetched_at


def _snapshot_is_stale(stored: SnapshotMetadata, now: datetime) -> bool:
    if not stored.has_snapshot:
        return True
    return stored.fetched_at + SNAPSHOT_TTL <= now


def _failure_cooldown_active(stored: SnapshotMetadata, now: datetime) -> bool:
    return bool(stored.retry_after and stored.retry_after > now)


def _require_snapshot(
    stored: StoredRegionRecommendationSnapshot | None, *, stale: bool
) -> RegionRecommendationSnapshot:
    if stored is None or stored.fetched_at is None:
        raise PlaceDiscoveryUnavailableError(
            "Region recommendations have not been fetched successfully"
        )
    return RegionRecommendationSnapshot(
        places=tuple(item.model_copy() for item in stored.places),
        fetched_at=stored.fetched_at,
        stale=stale,
    )


def _canonical_number(value: float) -> str:
    normalized = 0.0 if value == 0 else value
    return format(normalized, ".12g")


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


_snapshot_service: DurableRegionRecommendationService | None = None


def get_region_recommendation_snapshot_service() -> DurableRegionRecommendationService:
    global _snapshot_service
    if _snapshot_service is None:
        _snapshot_service = DurableRegionRecommendationService()
    return _snapshot_service
