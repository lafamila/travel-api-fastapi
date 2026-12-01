from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
import hashlib
from http.client import HTTPException as HttpClientError
import json
import math
import socket
import time
from typing import Awaitable, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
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
    TRAVEL_PLACE_REVERSE_TIMEOUT_SECONDS,
)
from ..schemas import PlaceDiscoveryResult

MAX_RESPONSE_BYTES = 1024 * 1024
RATE_WINDOW_SECONDS = 60.0
NOL_GRAPHQL_URL = "https://tour.yanolja.com/nol-api/graphql"
NOL_KEYWORD_PAGE_SIZE = 20
NOL_REGION_POOL_SIZE = 20
NOL_REVIEW_BATCH_SIZE = 30
NOL_REGION_MAX_ADDITIONAL_POINTS = 4
NOL_REGION_MAX_CONCURRENCY = 3
NOL_POI_TYPES = ["attraction", "hotel", "restaurant"]
NOL_SEARCH_QUERY = """\
query SearchPois(
  $keyword: String!,
  $types: [String!]!,
  $sortBy: String,
  $from: Int!,
  $size: Int!,
  $lat: String,
  $lon: String,
  $distance: String
) {
  pois: getPois(
    keyword: $keyword
    types: $types
    sortBy: $sortBy
    from: $from
    size: $size
    lat: $lat
    lon: $lon
    distance: $distance
  ) {
    id
    type
    categories
    source { names geolocation image }
    geoMetadata { areas }
  }
}
"""
NOL_REVIEWS_QUERY = """\
query GetNolReviewResourceBoards($resources: [NolReviewResourceInput!]!) {
  mgetNolReviewResourceBoards(resources: $resources) {
    resourceId
    resourceType
    reviewsCount
    averageRating
  }
}
"""


class PlaceDiscoveryError(Exception):
    pass


class PlaceDiscoveryTimeoutError(PlaceDiscoveryError):
    pass


class PlaceDiscoveryUnavailableError(PlaceDiscoveryError):
    pass


class PlaceDiscoveryRateLimitError(PlaceDiscoveryError):
    pass


class PlaceDiscoveryUserRateLimitError(PlaceDiscoveryRateLimitError):
    pass


class PlaceDiscoveryService:
    def __init__(
        self,
        *,
        endpoint_url: str = TRAVEL_PLACE_DISCOVERY_URL,
        user_agent: str = TRAVEL_PLACE_DISCOVERY_USER_AGENT,
        timeout_seconds: float = TRAVEL_PLACE_DISCOVERY_TIMEOUT_SECONDS,
        reverse_timeout_seconds: float = TRAVEL_PLACE_REVERSE_TIMEOUT_SECONDS,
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
        self.reverse_timeout_seconds = reverse_timeout_seconds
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
        self._reverse_cache: OrderedDict[
            tuple[float, float],
            tuple[float, str | None],
        ] = OrderedDict()
        self._reverse_inflight: dict[
            tuple[float, float],
            asyncio.Task[str | None],
        ] = {}
        self._region_request_semaphore = asyncio.Semaphore(
            NOL_REGION_MAX_CONCURRENCY
        )

    async def discover(
        self,
        *,
        query: str,
        requester_id: str,
        latitude: float | None = None,
        longitude: float | None = None,
    ) -> list[PlaceDiscoveryResult]:
        cache_key = (
            query.casefold(),
            round(latitude, 4) if latitude is not None else None,
            round(longitude, 4) if longitude is not None else None,
        )
        return await self._discover_cached(
            cache_key=cache_key,
            requester_id=requester_id,
            fetcher=self._fetch,
            fetch_args=(query, latitude, longitude),
        )

    async def reverse_address(
        self,
        *,
        requester_id: str,
        latitude: float,
        longitude: float,
    ) -> str | None:
        now = self._clock()
        self._enforce_user_rate_limit(requester_id, now)
        cache_key = (round(latitude, 5), round(longitude, 5))
        cache_hit, cached = self._get_cached_reverse(cache_key, now)
        if cache_hit:
            return cached

        task = self._reverse_inflight.get(cache_key)
        if task is None:
            self._enforce_upstream_rate_limit(now)
            task = asyncio.create_task(
                asyncio.to_thread(self._fetch_reverse_address, latitude, longitude)
            )
            self._reverse_inflight[cache_key] = task
            task.add_done_callback(
                lambda completed, key=cache_key: self._finish_reverse_inflight(
                    key, completed
                )
            )
        return await asyncio.shield(task)

    async def _discover_cached(
        self,
        *,
        cache_key: tuple[str, float | None, float | None],
        requester_id: str,
        fetcher: Callable[..., list[PlaceDiscoveryResult]],
        fetch_args: tuple,
    ) -> list[PlaceDiscoveryResult]:
        now = self._clock()
        self._enforce_user_rate_limit(requester_id, now)
        cached = self._get_cached(cache_key, now)
        if cached is not None:
            return [item.model_copy() for item in cached]

        task = self._inflight.get(cache_key)
        if task is None:
            self._enforce_upstream_rate_limit(now)
            task = asyncio.create_task(
                asyncio.to_thread(
                    fetcher,
                    *fetch_args,
                )
            )
            self._inflight[cache_key] = task
            task.add_done_callback(
                lambda completed, key=cache_key: self._finish_inflight(key, completed)
            )
        results = await asyncio.shield(task)
        return [item.model_copy() for item in results]

    async def _discover_async_cached(
        self,
        *,
        cache_key: tuple[str, float | None, float | None],
        requester_id: str,
        fetcher: Callable[[], Awaitable[list[PlaceDiscoveryResult]]],
        bypass_cache: bool = False,
    ) -> list[PlaceDiscoveryResult]:
        now = self._clock()
        self._enforce_user_rate_limit(requester_id, now)
        if not bypass_cache:
            cached = self._get_cached(cache_key, now)
            if cached is not None:
                return [item.model_copy() for item in cached]

        task = self._inflight.get(cache_key)
        if task is None:
            task = asyncio.create_task(fetcher())
            self._inflight[cache_key] = task
            task.add_done_callback(
                lambda completed, key=cache_key: self._finish_inflight(
                    key, completed
                )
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
        return _parse_feature_collection(self._read_payload(request), self.result_limit)

    def _fetch_reverse_address(
        self,
        latitude: float,
        longitude: float,
    ) -> str | None:
        params = {
            "lat": f"{latitude:.7f}",
            "lon": f"{longitude:.7f}",
        }
        request = Request(
            f"{_reverse_endpoint_url(self.endpoint_url)}?{urlencode(params)}",
            headers={
                "Accept": "application/geo+json, application/json",
                "User-Agent": self.user_agent,
            },
        )
        return _parse_reverse_address(
            self._read_payload(
                request,
                timeout_seconds=self.reverse_timeout_seconds,
            )
        )

    def _read_payload(
        self,
        request: Request,
        *,
        timeout_seconds: float | None = None,
    ) -> object:
        try:
            with self._opener(
                request,
                timeout=(
                    self.timeout_seconds
                    if timeout_seconds is None
                    else timeout_seconds
                ),
            ) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
        except (TimeoutError, socket.timeout) as error:
            raise PlaceDiscoveryTimeoutError("Place discovery timed out") from error
        except HTTPError as error:
            if error.code == 429:
                raise PlaceDiscoveryRateLimitError("Place discovery upstream rate limit exceeded") from error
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
        return payload

    def _enforce_user_rate_limit(self, requester_id: str, now: float) -> None:
        self._prune_user_requests(now)
        timestamps = self._user_requests.pop(requester_id, deque())
        _prune_timestamps(timestamps, now)
        self._user_requests[requester_id] = timestamps
        if len(timestamps) >= self.user_rate_limit_per_minute:
            raise PlaceDiscoveryUserRateLimitError(
                "Place discovery rate limit exceeded"
            )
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

    def _get_cached_reverse(
        self,
        key: tuple[float, float],
        now: float,
    ) -> tuple[bool, str | None]:
        cached = self._reverse_cache.get(key)
        if cached is None:
            return False, None
        expires_at, address = cached
        if expires_at <= now:
            del self._reverse_cache[key]
            return False, None
        self._reverse_cache.move_to_end(key)
        return True, address

    def _finish_reverse_inflight(
        self,
        key: tuple[float, float],
        task: asyncio.Task[str | None],
    ) -> None:
        if self._reverse_inflight.get(key) is not task:
            return
        del self._reverse_inflight[key]
        if task.cancelled():
            return
        try:
            address = task.result()
        except Exception:
            return
        if self.cache_ttl_seconds <= 0:
            return
        self._reverse_cache[key] = (
            self._clock() + self.cache_ttl_seconds,
            address,
        )
        self._reverse_cache.move_to_end(key)
        while len(self._reverse_cache) > self.cache_max_entries:
            self._reverse_cache.popitem(last=False)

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


def _reverse_endpoint_url(endpoint_url: str) -> str:
    parsed = urlsplit(endpoint_url)
    path = parsed.path.rstrip("/")
    if path.rsplit("/", 1)[-1] == "api":
        path = f"{path.rsplit('/', 1)[0]}/reverse"
    else:
        path = f"{path}/reverse"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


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


def _parse_reverse_address(payload: object) -> str | None:
    if not isinstance(payload, dict) or not isinstance(payload.get("features"), list):
        raise PlaceDiscoveryUnavailableError(
            "Reverse geocoding upstream returned an invalid feature collection"
        )
    for feature in payload["features"]:
        if not isinstance(feature, dict) or not isinstance(
            feature.get("properties"), dict
        ):
            continue
        properties = feature["properties"]
        name = _clean_text(properties.get("name"), 200) or ""
        address = _build_address(properties, name)
        if address is not None:
            return address
    return None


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


class NolPlaceDiscoveryService(PlaceDiscoveryService):
    def __init__(self, *, endpoint_url: str = NOL_GRAPHQL_URL, **kwargs) -> None:
        super().__init__(endpoint_url=endpoint_url, **kwargs)

    async def discover(
        self,
        *,
        query: str,
        requester_id: str,
        latitude: float | None = None,
        longitude: float | None = None,
        offset: int = 0,
    ) -> list[PlaceDiscoveryResult]:
        _ = (latitude, longitude)
        return await self._discover_cached(
            cache_key=(
                json.dumps(
                    ["keyword", query.casefold(), offset],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                None,
                None,
            ),
            requester_id=requester_id,
            fetcher=self._fetch_keyword,
            fetch_args=(query, offset),
        )

    async def region_recommendations(
        self,
        *,
        requester_id: str,
        latitude: float,
        longitude: float,
        radius_km: float,
        area_name: str | None = None,
        points: tuple[tuple[float, float], ...] = (),
        bypass_cache: bool = False,
        require_complete: bool = False,
    ) -> list[PlaceDiscoveryResult]:
        anchors = normalize_region_anchors(latitude, longitude, points)
        if len(anchors) == 1:
            cache_key = (
                json.dumps(
                    ["region", radius_km, (area_name or "").casefold()],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                round(anchors[0][0], 4),
                round(anchors[0][1], 4),
            )
        else:
            cache_key = (
                json.dumps(
                    [
                        "region-points",
                        radius_km,
                        (area_name or "").casefold(),
                        [list(anchor) for anchor in anchors],
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                None,
                None,
            )
        if require_complete:
            cache_key = (f"{cache_key[0]}|complete", cache_key[1], cache_key[2])
        return await self._discover_async_cached(
            cache_key=cache_key,
            requester_id=requester_id,
            fetcher=lambda: self._fetch_region(
                anchors,
                radius_km,
                area_name,
                require_complete=require_complete,
            ),
            bypass_cache=bypass_cache,
        )

    def _fetch_keyword(
        self,
        query: str,
        offset: int,
    ) -> list[PlaceDiscoveryResult]:
        payload = self._post_graphql(
            operation_name="SearchPois",
            variables={
                "keyword": query,
                "types": NOL_POI_TYPES,
                "from": offset,
                "size": NOL_KEYWORD_PAGE_SIZE,
                "sortBy": "score",
            },
            query=NOL_SEARCH_QUERY,
        )
        return _parse_nol_pois(payload, NOL_KEYWORD_PAGE_SIZE)

    async def _fetch_region(
        self,
        anchors: tuple[tuple[float, float], ...],
        radius_km: float,
        area_name: str | None,
        *,
        require_complete: bool = False,
    ) -> list[PlaceDiscoveryResult]:
        nearby_outcomes = await asyncio.gather(
            *(
                self._fetch_nearby_region(anchor, radius_km)
                for anchor in anchors
            ),
            return_exceptions=True,
        )
        payloads = []
        combined: dict[str, PlaceDiscoveryResult] = {}
        failures: list[PlaceDiscoveryError] = []
        for outcome in nearby_outcomes:
            if isinstance(outcome, PlaceDiscoveryRateLimitError):
                raise outcome
            if isinstance(outcome, PlaceDiscoveryError):
                failures.append(outcome)
                continue
            if isinstance(outcome, BaseException):
                raise outcome
            payload, nearby_results = outcome
            payloads.append(payload)
            for result in nearby_results:
                combined.setdefault(result.id, result)
        if not payloads:
            raise failures[0]
        if failures and require_complete:
            raise failures[0]

        if area_name:
            try:
                area_payload = await self._post_graphql_bounded(
                    operation_name="SearchPois",
                    variables={
                        "keyword": area_name,
                        "types": NOL_POI_TYPES,
                        "from": 0,
                        "size": NOL_REGION_POOL_SIZE,
                        "sortBy": "score",
                    },
                    query=NOL_SEARCH_QUERY,
                )
                area_results = _parse_nol_pois(
                    area_payload,
                    NOL_REGION_POOL_SIZE,
                )
            except PlaceDiscoveryRateLimitError:
                raise
            except PlaceDiscoveryError as error:
                if require_complete:
                    raise error
            else:
                payloads.append(area_payload)
                for result in area_results:
                    combined.setdefault(result.id, result)

        results = list(combined.values())
        resource_types = {}
        for payload in payloads:
            resource_types.update(_nol_resource_types(payload))
        review_summaries = await self._fetch_review_summaries(
            results,
            resource_types,
            require_complete=require_complete,
        )
        for result in results:
            summary = review_summaries.get(result.id.removeprefix("nol:"))
            if summary is None:
                continue
            result.reviewCount, result.rating = summary
        return _sort_region_results(results, anchors)

    async def _fetch_nearby_region(
        self,
        anchor: tuple[float, float],
        radius_km: float,
    ) -> tuple[object, list[PlaceDiscoveryResult]]:
        latitude, longitude = anchor
        payload = await self._post_graphql_bounded(
            operation_name="SearchPois",
            variables={
                "keyword": "",
                "types": NOL_POI_TYPES,
                "from": 0,
                "size": NOL_REGION_POOL_SIZE,
                "sortBy": "distance",
                "lat": f"{latitude:.7f}",
                "lon": f"{longitude:.7f}",
                "distance": f"{radius_km:g}km",
            },
            query=NOL_SEARCH_QUERY,
        )
        results = [
            result
            for result in _parse_nol_pois(payload, NOL_REGION_POOL_SIZE)
            if _distance_km(
                latitude,
                longitude,
                result.latitude,
                result.longitude,
            )
            <= radius_km
        ]
        return payload, results

    async def _fetch_review_summaries(
        self,
        results: list[PlaceDiscoveryResult],
        resource_types: dict[str, str],
        *,
        require_complete: bool = False,
    ) -> dict[str, tuple[int, float | None]]:
        resources = []
        for result in results:
            resource_id = result.id.removeprefix("nol:")
            resource_type = resource_types.get(resource_id)
            if isinstance(resource_type, str):
                resources.append(
                    {"resourceType": resource_type, "resourceId": resource_id}
                )
        if not resources:
            return {}
        batches = [
            resources[index : index + NOL_REVIEW_BATCH_SIZE]
            for index in range(0, len(resources), NOL_REVIEW_BATCH_SIZE)
        ]
        outcomes = await asyncio.gather(
            *(
                self._post_graphql_bounded(
                    operation_name="GetNolReviewResourceBoards",
                    variables={"resources": batch},
                    query=NOL_REVIEWS_QUERY,
                )
                for batch in batches
            ),
            return_exceptions=True,
        )
        summaries = {}
        for outcome in outcomes:
            if isinstance(outcome, PlaceDiscoveryRateLimitError):
                raise outcome
            if isinstance(outcome, PlaceDiscoveryError):
                if require_complete:
                    raise outcome
                continue
            if isinstance(outcome, BaseException):
                raise outcome
            summaries.update(_parse_nol_reviews(outcome))
        return summaries

    async def _post_graphql_bounded(
        self,
        *,
        operation_name: str,
        variables: dict,
        query: str,
    ) -> object:
        async with self._region_request_semaphore:
            self._enforce_upstream_rate_limit(self._clock())
            return await asyncio.to_thread(
                self._post_graphql,
                operation_name=operation_name,
                variables=variables,
                query=query,
            )

    def _post_graphql(
        self,
        *,
        operation_name: str,
        variables: dict,
        query: str,
    ) -> object:
        body = json.dumps(
            {
                "operationName": operation_name,
                "variables": variables,
                "query": query,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        request = Request(
            self.endpoint_url,
            data=body,
            headers={
                "Accept": "application/graphql-response+json, application/json",
                "Content-Type": "application/json",
                "User-Agent": self.user_agent,
            },
            method="POST",
        )
        payload = self._read_payload(request)
        if not isinstance(payload, dict) or payload.get("errors"):
            raise PlaceDiscoveryUnavailableError(
                "NOL place discovery returned a GraphQL error"
            )
        return payload


def _parse_nol_pois(payload: object, result_limit: int) -> list[PlaceDiscoveryResult]:
    if not isinstance(payload, dict):
        raise PlaceDiscoveryUnavailableError("NOL returned an invalid response")
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("pois"), list):
        raise PlaceDiscoveryUnavailableError("NOL returned an invalid POI list")

    results: list[PlaceDiscoveryResult] = []
    seen_ids: set[str] = set()
    for poi in data["pois"]:
        parsed = _parse_nol_poi(poi)
        if parsed is None or parsed.id in seen_ids:
            continue
        seen_ids.add(parsed.id)
        results.append(parsed)
        if len(results) >= result_limit:
            break
    return results


def _parse_nol_poi(poi: object) -> PlaceDiscoveryResult | None:
    if not isinstance(poi, dict):
        return None
    poi_id = _clean_text(poi.get("id"), 100)
    resource_type = _clean_text(poi.get("type"), 50)
    source = poi.get("source")
    geo_metadata = poi.get("geoMetadata")
    if not poi_id or not resource_type or not isinstance(source, dict):
        return None

    names = source.get("names")
    geolocation = source.get("geolocation")
    if not isinstance(names, dict) or not isinstance(geolocation, dict):
        return None
    coordinates = geolocation.get("coordinates")
    if geolocation.get("type") != "Point" or not isinstance(coordinates, list):
        return None
    if len(coordinates) < 2:
        return None
    longitude = _coordinate(coordinates[0], -180, 180)
    latitude = _coordinate(coordinates[1], -90, 90)
    name = next(
        (
            cleaned
            for key in ("primary", "ko", "local", "en")
            if (cleaned := _clean_text(names.get(key), 200))
        ),
        None,
    )
    if longitude is None or latitude is None or name is None:
        return None

    category_names = _nol_category_names(poi.get("categories"))
    thumbnail, cover = _nol_image_urls(source.get("image"))
    result = PlaceDiscoveryResult(
        id=f"nol:{poi_id}",
        name=name,
        address=None,
        areaName=_nol_area_name(geo_metadata),
        latitude=latitude,
        longitude=longitude,
        primaryType=_map_nol_category(resource_type, category_names),
        thumbnailUrl=thumbnail,
        coverImageUrl=cover,
    )
    return result


def _nol_image_urls(image: object) -> tuple[str | None, str | None]:
    sizes = image.get("sizes") if isinstance(image, dict) else None
    if not isinstance(sizes, dict):
        return None, None

    def rendition(size: str) -> str | None:
        entry = sizes.get(size)
        url = entry.get("url") if isinstance(entry, dict) else None
        if not isinstance(url, str) or len(url) > 1000 or any(c.isspace() or ord(c) < 32 for c in url):
            return None
        try:
            parsed = urlsplit(url)
        except ValueError:
            return None
        if parsed.scheme == "https" and parsed.netloc.lower() == "multimedia.yanolja.com" and parsed.path:
            return url
        return None

    square, large, full = (rendition(size) for size in ("small_square", "large", "full"))
    return square or large or full, full or large or square


def _nol_resource_types(payload: object) -> dict[str, str]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        return {}
    pois = payload["data"].get("pois")
    if not isinstance(pois, list):
        return {}
    results = {}
    for poi in pois:
        if not isinstance(poi, dict):
            continue
        poi_id = _clean_text(poi.get("id"), 100)
        resource_type = _clean_text(poi.get("type"), 50)
        if poi_id and resource_type:
            results[poi_id] = resource_type
    return results


def _nol_category_names(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    names = []
    for category in value:
        if isinstance(category, dict):
            name = _clean_text(category.get("name"), 100)
            if name:
                names.append(name.casefold())
    return names


def _nol_area_name(value: object) -> str | None:
    if not isinstance(value, dict) or not isinstance(value.get("areas"), list):
        return None
    for area in value["areas"]:
        if isinstance(area, dict):
            name = _clean_text(area.get("name"), 120)
            if name:
                return name
    return None


def _map_nol_category(resource_type: str, category_names: list[str]) -> str:
    if resource_type == "hotel":
        return "stay"
    categories = " ".join(category_names)
    if any(token in categories for token in ("카페", "디저트", "coffee", "cafe")):
        return "coffee"
    words = {word for category in category_names for word in category.replace("/", " ").split()}
    if words.intersection({"바", "술집", "펍", "bar", "pub", "주점", "이자카야"}):
        return "bar"
    if any(token in categories for token in ("쇼핑", "시장", "shopping", "market")):
        return "shopping"
    if any(
        token in categories
        for token in ("자연", "공원", "해변", "산", "nature", "park", "beach")
    ):
        return "nature"
    if resource_type == "restaurant":
        return "food"
    if resource_type == "attraction":
        return "culture"
    return "other"


def _parse_nol_reviews(payload: object) -> dict[str, tuple[int, float | None]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        return {}
    boards = payload["data"].get("mgetNolReviewResourceBoards")
    if not isinstance(boards, list):
        return {}
    results = {}
    for board in boards:
        if not isinstance(board, dict):
            continue
        resource_id = _clean_text(board.get("resourceId"), 100)
        count = board.get("reviewsCount")
        rating = board.get("averageRating")
        if not resource_id or isinstance(count, bool) or not isinstance(count, int):
            continue
        if count < 0:
            continue
        parsed_rating = _coordinate(rating, 0, 5)
        results[resource_id] = (count, parsed_rating if count > 0 else None)
    return results


def _distance_km(
    latitude_a: float,
    longitude_a: float,
    latitude_b: float,
    longitude_b: float,
) -> float:
    latitude_delta = math.radians(latitude_b - latitude_a)
    longitude_delta = math.radians(longitude_b - longitude_a)
    latitude_a_radians = math.radians(latitude_a)
    latitude_b_radians = math.radians(latitude_b)
    haversine = (
        math.sin(latitude_delta / 2) ** 2
        + math.cos(latitude_a_radians)
        * math.cos(latitude_b_radians)
        * math.sin(longitude_delta / 2) ** 2
    )
    return 6371.0088 * 2 * math.asin(math.sqrt(min(1.0, haversine)))


def normalize_region_anchors(
    latitude: float,
    longitude: float,
    points: tuple[tuple[float, float], ...] = (),
) -> tuple[tuple[float, float], ...]:
    if len(points) > NOL_REGION_MAX_ADDITIONAL_POINTS:
        raise ValueError("at most 4 additional points are allowed")
    anchors = []
    for raw_latitude, raw_longitude in ((latitude, longitude), *points):
        parsed_latitude = _coordinate(raw_latitude, -90, 90)
        parsed_longitude = _coordinate(raw_longitude, -180, 180)
        if parsed_latitude is None or parsed_longitude is None:
            raise ValueError("point coordinates must be finite and within bounds")
        anchor = (
            round(parsed_latitude, 7) or 0.0,
            round(parsed_longitude, 7) or 0.0,
        )
        anchors.append(anchor)
    primary = anchors[0]
    additional = sorted(set(anchors[1:]) - {primary})
    return (primary, *additional)


def _sort_region_results(
    results: list[PlaceDiscoveryResult],
    anchors: tuple[tuple[float, float], ...],
) -> list[PlaceDiscoveryResult]:
    if len(anchors) == 1:
        latitude, longitude = anchors[0]
        return sorted(
            results,
            key=lambda result: (
                -_review_rank(result),
                _distance_km(
                    latitude,
                    longitude,
                    result.latitude,
                    result.longitude,
                ),
                result.id,
            ),
        )

    buckets: list[list[tuple[PlaceDiscoveryResult, float]]] = [
        [] for _ in anchors
    ]
    for result in results:
        distances = [
            _distance_km(
                latitude,
                longitude,
                result.latitude,
                result.longitude,
            )
            for latitude, longitude in anchors
        ]
        bucket_index = min(range(len(anchors)), key=lambda index: distances[index])
        buckets[bucket_index].append((result, distances[bucket_index]))
    for bucket in buckets:
        bucket.sort(
            key=lambda item: (-_review_rank(item[0]), item[1], item[0].id)
        )

    ordered = []
    for index in range(max((len(bucket) for bucket in buckets), default=0)):
        for bucket in buckets:
            if index < len(bucket):
                ordered.append(bucket[index][0])
    return ordered


def _review_rank(result: PlaceDiscoveryResult) -> float:
    if result.rating is None or not result.reviewCount:
        return 0.0
    confidence = result.reviewCount / (result.reviewCount + 5)
    return result.rating * confidence


_service: PlaceDiscoveryService | None = None
_nol_service: NolPlaceDiscoveryService | None = None


def get_place_discovery_service() -> PlaceDiscoveryService:
    global _service
    if _service is None:
        _service = PlaceDiscoveryService()
    return _service


def get_nol_place_discovery_service() -> NolPlaceDiscoveryService:
    global _nol_service
    if _nol_service is None:
        _nol_service = NolPlaceDiscoveryService()
    return _nol_service
