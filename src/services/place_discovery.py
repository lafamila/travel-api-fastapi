from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
import hashlib
from http.client import HTTPException as HttpClientError
import json
import math
import socket
import time
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from ..config import (
    TRAVEL_PLACE_DISCOVERY_CACHE_MAX_ENTRIES,
    TRAVEL_PLACE_DISCOVERY_CACHE_TTL_SECONDS,
    TRAVEL_PLACE_DISCOVERY_RESULT_LIMIT,
    TRAVEL_PLACE_DISCOVERY_TIMEOUT_SECONDS,
    TRAVEL_PLACE_DISCOVERY_UPSTREAM_RATE_LIMIT_PER_MINUTE,
    TRAVEL_PLACE_DISCOVERY_URL,
    TRAVEL_PLACE_DISCOVERY_USER_AGENT,
    TRAVEL_PLACE_DISCOVERY_USER_RATE_LIMIT_PER_MINUTE,
)
from ..schemas import PlaceDiscoveryResult

MAX_RESPONSE_BYTES = 1024 * 1024
RATE_WINDOW_SECONDS = 60.0


class PlaceDiscoveryError(Exception):
    pass


class PlaceDiscoveryTimeoutError(PlaceDiscoveryError):
    pass


class PlaceDiscoveryUnavailableError(PlaceDiscoveryError):
    pass


class PlaceDiscoveryRateLimitError(PlaceDiscoveryError):
    pass


class PlaceDiscoveryService:
    def __init__(
        self,
        *,
        endpoint_url: str = TRAVEL_PLACE_DISCOVERY_URL,
        user_agent: str = TRAVEL_PLACE_DISCOVERY_USER_AGENT,
        timeout_seconds: float = TRAVEL_PLACE_DISCOVERY_TIMEOUT_SECONDS,
        result_limit: int = TRAVEL_PLACE_DISCOVERY_RESULT_LIMIT,
        cache_ttl_seconds: int = TRAVEL_PLACE_DISCOVERY_CACHE_TTL_SECONDS,
        cache_max_entries: int = TRAVEL_PLACE_DISCOVERY_CACHE_MAX_ENTRIES,
        user_rate_limit_per_minute: int = (
            TRAVEL_PLACE_DISCOVERY_USER_RATE_LIMIT_PER_MINUTE
        ),
        upstream_rate_limit_per_minute: int = (
            TRAVEL_PLACE_DISCOVERY_UPSTREAM_RATE_LIMIT_PER_MINUTE
        ),
        opener: Callable = urlopen,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.endpoint_url = _validate_endpoint_url(endpoint_url)
        self.user_agent = user_agent or "teddy-travel/1.0"
        self.timeout_seconds = timeout_seconds
        self.result_limit = result_limit
        self.cache_ttl_seconds = cache_ttl_seconds
        self.cache_max_entries = cache_max_entries
        self.user_rate_limit_per_minute = user_rate_limit_per_minute
        self.upstream_rate_limit_per_minute = upstream_rate_limit_per_minute
        self._opener = opener
        self._clock = clock
        self._cache: OrderedDict[
            tuple[str, float | None, float | None],
            tuple[float, tuple[PlaceDiscoveryResult, ...]],
        ] = OrderedDict()
        self._user_requests: OrderedDict[str, deque[float]] = OrderedDict()
        self._upstream_requests: deque[float] = deque()
        self._inflight: dict[
            tuple[str, float | None, float | None],
            asyncio.Task[list[PlaceDiscoveryResult]],
        ] = {}

    async def discover(
        self,
        *,
        query: str,
        requester_id: str,
        latitude: float | None = None,
        longitude: float | None = None,
    ) -> list[PlaceDiscoveryResult]:
        now = self._clock()
        self._enforce_user_rate_limit(requester_id, now)
        cache_key = (
            query.casefold(),
            round(latitude, 4) if latitude is not None else None,
            round(longitude, 4) if longitude is not None else None,
        )
        cached = self._get_cached(cache_key, now)
        if cached is not None:
            return [item.model_copy() for item in cached]

        task = self._inflight.get(cache_key)
        if task is None:
            self._enforce_upstream_rate_limit(now)
            task = asyncio.create_task(
                asyncio.to_thread(
                    self._fetch,
                    query,
                    latitude,
                    longitude,
                )
            )
            self._inflight[cache_key] = task
            task.add_done_callback(
                lambda completed, key=cache_key: self._finish_inflight(key, completed)
            )
        results = await asyncio.shield(task)
        return [item.model_copy() for item in results]

    def _fetch(
        self,
        query: str,
        latitude: float | None,
        longitude: float | None,
    ) -> list[PlaceDiscoveryResult]:
        params: dict[str, str | int] = {
            "q": query,
            "limit": self.result_limit,
        }
        if latitude is not None and longitude is not None:
            params["lat"] = f"{latitude:.6f}"
            params["lon"] = f"{longitude:.6f}"
        request = Request(
            f"{self.endpoint_url}?{urlencode(params)}",
            headers={
                "Accept": "application/geo+json, application/json",
                "User-Agent": self.user_agent,
            },
        )
        try:
            with self._opener(request, timeout=self.timeout_seconds) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
        except (TimeoutError, socket.timeout) as error:
            raise PlaceDiscoveryTimeoutError("Place discovery timed out") from error
        except HTTPError as error:
            raise PlaceDiscoveryUnavailableError(
                f"Place discovery upstream returned HTTP {error.code}"
            ) from error
        except HttpClientError as error:
            raise PlaceDiscoveryUnavailableError(
                "Place discovery upstream returned an incomplete response"
            ) from error
        except (URLError, OSError) as error:
            reason = getattr(error, "reason", None)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                raise PlaceDiscoveryTimeoutError("Place discovery timed out") from error
            raise PlaceDiscoveryUnavailableError(
                "Place discovery upstream is unavailable"
            ) from error

        if len(body) > MAX_RESPONSE_BYTES:
            raise PlaceDiscoveryUnavailableError(
                "Place discovery upstream response is too large"
            )
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise PlaceDiscoveryUnavailableError(
                "Place discovery upstream returned invalid JSON"
            ) from error
        return _parse_feature_collection(payload, self.result_limit)

    def _enforce_user_rate_limit(self, requester_id: str, now: float) -> None:
        self._prune_user_requests(now)
        timestamps = self._user_requests.pop(requester_id, deque())
        _prune_timestamps(timestamps, now)
        self._user_requests[requester_id] = timestamps
        if len(timestamps) >= self.user_rate_limit_per_minute:
            raise PlaceDiscoveryRateLimitError("Place discovery rate limit exceeded")
        timestamps.append(now)

    def _enforce_upstream_rate_limit(self, now: float) -> None:
        _prune_timestamps(self._upstream_requests, now)
        if len(self._upstream_requests) >= self.upstream_rate_limit_per_minute:
            raise PlaceDiscoveryRateLimitError(
                "Place discovery upstream rate limit exceeded"
            )
        self._upstream_requests.append(now)

    def _get_cached(
        self,
        key: tuple[str, float | None, float | None],
        now: float,
    ) -> tuple[PlaceDiscoveryResult, ...] | None:
        cached = self._cache.get(key)
        if cached is None:
            return None
        expires_at, results = cached
        if expires_at <= now:
            del self._cache[key]
            return None
        self._cache.move_to_end(key)
        return results

    def _store_cached(
        self,
        key: tuple[str, float | None, float | None],
        results: list[PlaceDiscoveryResult],
        now: float,
    ) -> None:
        if self.cache_ttl_seconds <= 0:
            return
        self._cache[key] = (
            now + self.cache_ttl_seconds,
            tuple(item.model_copy() for item in results),
        )
        self._cache.move_to_end(key)
        while len(self._cache) > self.cache_max_entries:
            self._cache.popitem(last=False)

    def _finish_inflight(
        self,
        key: tuple[str, float | None, float | None],
        task: asyncio.Task[list[PlaceDiscoveryResult]],
    ) -> None:
        if self._inflight.get(key) is not task:
            return
        del self._inflight[key]
        if task.cancelled():
            return
        try:
            results = task.result()
        except Exception:
            return
        self._store_cached(key, results, self._clock())

    def _prune_user_requests(self, now: float) -> None:
        while self._user_requests:
            requester_id = next(iter(self._user_requests))
            timestamps = self._user_requests[requester_id]
            _prune_timestamps(timestamps, now)
            if timestamps:
                break
            del self._user_requests[requester_id]


def _validate_endpoint_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "TRAVEL_PLACE_DISCOVERY_URL must be an HTTP(S) URL without "
            "credentials, query, or fragment"
        )
    return value.rstrip("/")


def _prune_timestamps(timestamps: deque[float], now: float) -> None:
    cutoff = now - RATE_WINDOW_SECONDS
    while timestamps and timestamps[0] <= cutoff:
        timestamps.popleft()


def _parse_feature_collection(
    payload: object,
    result_limit: int,
) -> list[PlaceDiscoveryResult]:
    if not isinstance(payload, dict) or not isinstance(payload.get("features"), list):
        raise PlaceDiscoveryUnavailableError(
            "Place discovery upstream returned an invalid feature collection"
        )
    results: list[PlaceDiscoveryResult] = []
    seen_ids: set[str] = set()
    for feature in payload["features"]:
        result = _parse_feature(feature)
        if result is None or result.id in seen_ids:
            continue
        seen_ids.add(result.id)
        results.append(result)
        if len(results) >= result_limit:
            break
    return results


def _parse_feature(feature: object) -> PlaceDiscoveryResult | None:
    if not isinstance(feature, dict):
        return None
    geometry = feature.get("geometry")
    properties = feature.get("properties")
    if not isinstance(geometry, dict) or not isinstance(properties, dict):
        return None
    coordinates = geometry.get("coordinates")
    if geometry.get("type") != "Point" or not isinstance(coordinates, list):
        return None
    if len(coordinates) < 2:
        return None
    longitude = _coordinate(coordinates[0], -180, 180)
    latitude = _coordinate(coordinates[1], -90, 90)
    name = _clean_text(properties.get("name"), 200)
    if longitude is None or latitude is None or name is None:
        return None
    address = _build_address(properties, name)
    primary_type = _clean_text(properties.get("osm_value"), 100)
    if primary_type:
        primary_type = primary_type.replace("_", " ")
    return PlaceDiscoveryResult(
        id=_result_id(properties, name, address, latitude, longitude),
        name=name,
        address=address,
        latitude=latitude,
        longitude=longitude,
        primaryType=primary_type,
    )


def _coordinate(value: object, minimum: float, maximum: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    if not math.isfinite(result) or not minimum <= result <= maximum:
        return None
    return result


def _clean_text(value: object, max_length: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(
        "".join(
            character for character in value if _is_safe_character(character)
        ).split()
    )
    return cleaned[:max_length] or None


def _is_safe_character(character: str) -> bool:
    codepoint = ord(character)
    return codepoint >= 32 and codepoint != 127


def _build_address(properties: dict, name: str) -> str | None:
    street = _clean_text(properties.get("street"), 160)
    house_number = _clean_text(properties.get("housenumber"), 40)
    street_line = " ".join(part for part in (street, house_number) if part) or None
    country = _clean_text(properties.get("country"), 100)
    country_code = _clean_text(properties.get("countrycode"), 3)
    country_code = country_code.upper() if country_code else None
    if country and country_code and country.casefold() != country_code.casefold():
        country_label = f"{country} ({country_code})"
    else:
        country_label = country or country_code

    parts = [
        street_line,
        _clean_text(properties.get("district"), 120),
        _clean_text(properties.get("city"), 120),
        _clean_text(properties.get("county"), 120),
        _clean_text(properties.get("state"), 120),
        _clean_text(properties.get("postcode"), 32),
        country_label,
    ]
    unique_parts: list[str] = []
    seen = {name.casefold()}
    for part in parts:
        if part is None or part.casefold() in seen:
            continue
        seen.add(part.casefold())
        unique_parts.append(part)
    return _clean_text(", ".join(unique_parts), 500)


def _result_id(
    properties: dict,
    name: str,
    address: str | None,
    latitude: float,
    longitude: float,
) -> str:
    osm_type = _clean_text(properties.get("osm_type"), 8)
    osm_id = properties.get("osm_id")
    if osm_type and isinstance(osm_id, (int, str)) and not isinstance(osm_id, bool):
        osm_id_text = str(osm_id).strip()
        if osm_id_text.isdigit():
            return f"photon:{osm_type.lower()}:{osm_id_text}"
    identity = json.dumps(
        [name, address, round(latitude, 7), round(longitude, 7)],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return f"photon:result:{hashlib.sha256(identity).hexdigest()[:20]}"


_service: PlaceDiscoveryService | None = None


def get_place_discovery_service() -> PlaceDiscoveryService:
    global _service
    if _service is None:
        _service = PlaceDiscoveryService()
    return _service
