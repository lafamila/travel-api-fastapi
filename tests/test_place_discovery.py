from __future__ import annotations

import asyncio
from http.client import IncompleteRead
import socket
import time
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException

from src.auth_utils import get_current_user
from src.routers.places import discover_places, router
from src.schemas import PlaceDiscoveryResult
from src.services.place_discovery import (
    PlaceDiscoveryRateLimitError,
    PlaceDiscoveryService,
    PlaceDiscoveryTimeoutError,
    PlaceDiscoveryUnavailableError,
)


class _Response:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self, _size: int) -> bytes:
        return self.body


PHOTON_RESPONSE = b"""
{
  "type": "FeatureCollection",
  "features": [
    {
      "type": "Feature",
      "geometry": {"type": "Point", "coordinates": [13.2395146, 52.5146794]},
      "properties": {
        "osm_type": "W",
        "osm_id": 38862723,
        "osm_key": "leisure",
        "osm_value": "sports_centre",
        "name": "Berlin Olympic Stadium",
        "street": "Olympischer Platz",
        "housenumber": "3",
        "postcode": "14053",
        "city": "Berlin",
        "state": "Berlin",
        "country": "Germany",
        "countrycode": "de"
      }
    }
  ]
}
"""


class PlaceDiscoveryServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_maps_photon_geojson_and_caches_location_biased_search(self) -> None:
        requests = []

        def opener(request, *, timeout):
            requests.append((request, timeout))
            return _Response(PHOTON_RESPONSE)

        service = _service(opener=opener)
        first = await service.discover(
            query="Olympic Stadium",
            requester_id="account-1",
            latitude=52.52,
            longitude=13.4,
        )
        second = await service.discover(
            query="Olympic Stadium",
            requester_id="account-1",
            latitude=52.52,
            longitude=13.4,
        )

        self.assertEqual(len(requests), 1)
        params = parse_qs(urlsplit(requests[0][0].full_url).query)
        self.assertEqual(params["q"], ["Olympic Stadium"])
        self.assertEqual(params["lat"], ["52.520000"])
        self.assertEqual(params["lon"], ["13.400000"])
        self.assertEqual(params["limit"], ["6"])
        self.assertEqual(requests[0][1], 2.5)
        self.assertEqual(requests[0][0].get_header("User-agent"), "test-agent")
        self.assertEqual(first, second)
        self.assertEqual(first[0].id, "photon:w:38862723")
        self.assertEqual(first[0].primaryType, "sports centre")
        self.assertEqual(
            first[0].address,
            "Olympischer Platz 3, Berlin, 14053, Germany (DE)",
        )

    async def test_user_limit_applies_even_when_result_is_cached(self) -> None:
        service = _service(
            opener=lambda *_args, **_kwargs: _Response(PHOTON_RESPONSE),
            user_rate_limit_per_minute=1,
        )
        await service.discover(query="Berlin", requester_id="account-1")

        with self.assertRaises(PlaceDiscoveryRateLimitError):
            await service.discover(query="Berlin", requester_id="account-1")

    async def test_upstream_limit_applies_only_to_cache_misses(self) -> None:
        calls = []

        def opener(*_args, **_kwargs):
            calls.append(True)
            return _Response(PHOTON_RESPONSE)

        service = _service(opener=opener, upstream_rate_limit_per_minute=1)
        await service.discover(query="Berlin", requester_id="account-1")
        await service.discover(query="Berlin", requester_id="account-2")

        with self.assertRaises(PlaceDiscoveryRateLimitError):
            await service.discover(query="Paris", requester_id="account-2")
        self.assertEqual(len(calls), 1)

    async def test_concurrent_cache_misses_share_one_upstream_request(self) -> None:
        calls = []

        def opener(*_args, **_kwargs):
            calls.append(True)
            time.sleep(0.05)
            return _Response(PHOTON_RESPONSE)

        service = _service(opener=opener)
        results = await asyncio.gather(
            *(
                service.discover(query="Berlin", requester_id=f"account-{index}")
                for index in range(10)
            )
        )

        self.assertEqual(len(calls), 1)
        self.assertTrue(all(result == results[0] for result in results))

    async def test_timeout_is_exposed_as_typed_service_error(self) -> None:
        def opener(*_args, **_kwargs):
            raise socket.timeout()

        service = _service(opener=opener)

        with self.assertRaises(PlaceDiscoveryTimeoutError):
            await service.discover(query="Tokyo", requester_id="account-1")

    async def test_truncated_response_is_exposed_as_unavailable(self) -> None:
        def opener(*_args, **_kwargs):
            raise IncompleteRead(b'{"features":')

        service = _service(opener=opener)

        with self.assertRaises(PlaceDiscoveryUnavailableError):
            await service.discover(query="Tokyo", requester_id="account-1")

    async def test_expired_user_rate_limit_state_is_removed(self) -> None:
        now = [0.0]
        service = _service(
            opener=lambda *_args, **_kwargs: _Response(PHOTON_RESPONSE),
            clock=lambda: now[0],
        )
        await service.discover(query="Berlin", requester_id="expired-account")
        now[0] = 61.0
        await service.discover(query="Paris", requester_id="active-account")

        self.assertNotIn("expired-account", service._user_requests)

    async def test_invalid_features_are_ignored_and_text_is_sanitized(self) -> None:
        body = b"""
        {"features": [
          {"geometry": {"type": "LineString", "coordinates": [1, 2]},
           "properties": {"name": "Not a point"}},
          {"geometry": {"type": "Point", "coordinates": [181, 91]},
           "properties": {"name": "Invalid coordinates"}},
          {"geometry": {"type": "Point", "coordinates": [139.6917, 35.6895]},
           "properties": {"name": "Tokyo\\u0000 City", "countrycode": "JP"}}
        ]}
        """
        service = _service(opener=lambda *_args, **_kwargs: _Response(body))

        results = await service.discover(query="Tokyo", requester_id="account-1")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].name, "Tokyo City")
        self.assertEqual(results[0].address, "JP")
        self.assertTrue(results[0].id.startswith("photon:result:"))

    def test_rejects_unsafe_configurable_endpoint(self) -> None:
        with self.assertRaises(ValueError):
            _service(endpoint_url="https://user:secret@example.test/api")


class PlaceDiscoveryRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_route_passes_authenticated_account_and_normalized_query(
        self,
    ) -> None:
        expected = [
            PlaceDiscoveryResult(
                id="photon:n:1",
                name="Tokyo",
                address="Japan (JP)",
                latitude=35.6762,
                longitude=139.6503,
            )
        ]
        service = AsyncMock()
        service.discover.return_value = expected

        with patch(
            "src.routers.places.get_place_discovery_service",
            return_value=service,
        ):
            result = await discover_places(
                q="  Tokyo Station  ",
                lat=35.6812,
                lng=139.7671,
                user={"account_id": "account-7"},
            )

        self.assertEqual(result, expected)
        service.discover.assert_awaited_once_with(
            query="Tokyo Station",
            requester_id="account-7",
            latitude=35.6812,
            longitude=139.7671,
        )

    async def test_route_requires_coordinate_pair(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            await discover_places(
                q="Tokyo",
                lat=35.6812,
                lng=None,
                user={"account_id": "account-7"},
            )
        self.assertEqual(raised.exception.status_code, 422)

    async def test_route_rejects_control_characters(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            await discover_places(
                q="Tokyo\nStation",
                lat=None,
                lng=None,
                user={"account_id": "account-7"},
            )
        self.assertEqual(raised.exception.status_code, 422)

    async def test_route_maps_rate_limit_with_retry_after(self) -> None:
        service = AsyncMock()
        service.discover.side_effect = PlaceDiscoveryRateLimitError("limited")
        with (
            patch(
                "src.routers.places.get_place_discovery_service",
                return_value=service,
            ),
            self.assertRaises(HTTPException) as raised,
        ):
            await discover_places(
                q="Tokyo",
                lat=None,
                lng=None,
                user={"account_id": "account-7"},
            )
        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.headers, {"Retry-After": "60"})

    def test_route_is_static_and_uses_current_user_dependency(self) -> None:
        discover_route = next(
            route for route in router.routes if route.path == "/api/places/discover"
        )
        dynamic_route = next(
            route for route in router.routes if route.path == "/api/places/{place_id}"
        )
        self.assertLess(
            router.routes.index(discover_route), router.routes.index(dynamic_route)
        )
        self.assertIn(
            get_current_user,
            [dependency.call for dependency in discover_route.dependant.dependencies],
        )


def _service(**overrides) -> PlaceDiscoveryService:
    options = {
        "endpoint_url": "https://photon.example.test/api",
        "user_agent": "test-agent",
        "timeout_seconds": 2.5,
        "result_limit": 6,
        "cache_ttl_seconds": 900,
        "cache_max_entries": 16,
        "user_rate_limit_per_minute": 20,
        "upstream_rate_limit_per_minute": 20,
    }
    options.update(overrides)
    return PlaceDiscoveryService(**options)


if __name__ == "__main__":
    unittest.main()
