from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from http.client import IncompleteRead
import json
import math
import socket
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, HTTPException

from src.auth_utils import get_current_user
from src.routers.places import (
    discover_places,
    get_region_recommendations,
    reverse_address,
    router,
)
from src.schemas import PlaceDiscoveryResult
from src.services.place_discovery import (
    PlaceDiscoveryRateLimitError,
    PlaceDiscoveryService,
    PlaceDiscoveryTimeoutError,
    PlaceDiscoveryUnavailableError,
    NolPlaceDiscoveryService,
)
from src.services.region_recommendation_snapshots import (
    RegionRecommendationSnapshot,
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

PHOTON_REVERSE_KOREA = b"""
{
  "type": "FeatureCollection",
  "features": [
    {
      "type": "Feature",
      "properties": {
        "name": "Gangnyeongjeon Hall",
        "street": "Samcheong-ro",
        "district": "Cheongunhyoja-dong",
        "city": "Seoul",
        "postcode": "03062",
        "country": "South Korea",
        "countrycode": "KR"
      },
      "geometry": {"type": "Point", "coordinates": [126.9770238, 37.5795301]}
    }
  ]
}
"""

PHOTON_REVERSE_INTERNATIONAL = b"""
{
  "type": "FeatureCollection",
  "features": [
    {
      "type": "Feature",
      "properties": {
        "name": "Tour Eiffel 3e etage",
        "street": "Avenue Gustave Eiffel",
        "district": "Paris",
        "city": "Paris",
        "state": "Ile-de-France",
        "postcode": "75007",
        "country": "France",
        "countrycode": "FR"
      },
      "geometry": {"type": "Point", "coordinates": [2.2944963, 48.8582914]}
    }
  ]
}
"""

NOL_POIS = {
    "data": {
        "pois": [
            {
                "id": "poi-near",
                "type": "restaurant",
                "categories": [{"name": "카페/디저트"}],
                "source": {
                    "names": {
                        "primary": "카페숍",
                        "ko": "다른 이름",
                    },
                    "geolocation": {
                        "type": "Point",
                        "coordinates": [130.5555641, 31.5914152],
                    },
                },
                "geoMetadata": {"areas": [{"name": "가고시마"}]},
            },
            {
                "id": "poi-reviewed",
                "type": "attraction",
                "categories": [{"name": "쇼핑"}],
                "source": {
                    "names": {"ko": "특산품 마켓"},
                    "geolocation": {
                        "type": "Point",
                        "coordinates": [130.556, 31.592],
                    },
                },
                "geoMetadata": {"areas": [{"name": "가고시마"}]},
            },
            {
                "id": "poi-outside",
                "type": "hotel",
                "categories": [],
                "source": {
                    "names": {"en": "Far Hotel"},
                    "geolocation": {
                        "type": "Point",
                        "coordinates": [139.7671, 35.6812],
                    },
                },
                "geoMetadata": {"areas": [{"name": "도쿄"}]},
            },
        ]
    }
}
NOL_REVIEWS = {
    "data": {
        "mgetNolReviewResourceBoards": [
            {
                "resourceId": "poi-near",
                "resourceType": "restaurant",
                "reviewsCount": 0,
                "averageRating": 0,
            },
            {
                "resourceId": "poi-reviewed",
                "resourceType": "attraction",
                "reviewsCount": 8,
                "averageRating": 4.6,
            },
        ]
    }
}
NOL_AREA_POIS = {
    "data": {
        "pois": [
            NOL_POIS["data"]["pois"][1],
            NOL_POIS["data"]["pois"][2],
        ]
    }
}


def _nol_poi(
    poi_id: str,
    latitude: float,
    longitude: float,
    *,
    resource_type: str = "attraction",
) -> dict:
    return {
        "id": poi_id,
        "type": resource_type,
        "categories": [],
        "source": {
            "names": {"primary": poi_id},
            "geolocation": {
                "type": "Point",
                "coordinates": [longitude, latitude],
            },
        },
        "geoMetadata": {"areas": [{"name": "test-area"}]},
    }


def _nol_payload(*pois: dict) -> dict:
    return {"data": {"pois": list(pois)}}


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

    async def test_reverse_address_maps_korean_result_and_caches_coordinate(
        self,
    ) -> None:
        requests = []

        def opener(request, *, timeout):
            requests.append((request, timeout))
            return _Response(PHOTON_REVERSE_KOREA)

        service = _service(opener=opener)
        first = await service.reverse_address(
            requester_id="account-1",
            latitude=37.579617,
            longitude=126.977041,
        )
        second = await service.reverse_address(
            requester_id="account-2",
            latitude=37.5796171,
            longitude=126.9770411,
        )

        self.assertEqual(
            first,
            "Samcheong-ro, Cheongunhyoja-dong, Seoul, 03062, South Korea (KR)",
        )
        self.assertEqual(second, first)
        self.assertEqual(len(requests), 1)
        request, timeout = requests[0]
        parsed = urlsplit(request.full_url)
        self.assertEqual(parsed.path, "/reverse")
        self.assertEqual(
            parse_qs(parsed.query),
            {"lat": ["37.5796170"], "lon": ["126.9770410"]},
        )
        self.assertEqual(request.get_header("User-agent"), "test-agent")
        self.assertEqual(timeout, 2.5)

    async def test_reverse_address_maps_international_result(self) -> None:
        service = _service(
            opener=lambda *_args, **_kwargs: _Response(
                PHOTON_REVERSE_INTERNATIONAL
            )
        )

        address = await service.reverse_address(
            requester_id="account-1",
            latitude=48.85837,
            longitude=2.294481,
        )

        self.assertEqual(
            address,
            "Avenue Gustave Eiffel, Paris, Ile-de-France, 75007, France (FR)",
        )

    async def test_reverse_address_caches_missing_result(self) -> None:
        calls = []

        def opener(*_args, **_kwargs):
            calls.append(True)
            return _Response(b'{"type":"FeatureCollection","features":[]}')

        service = _service(opener=opener)
        first = await service.reverse_address(
            requester_id="account-1",
            latitude=0,
            longitude=0,
        )
        second = await service.reverse_address(
            requester_id="account-2",
            latitude=0,
            longitude=0,
        )

        self.assertIsNone(first)
        self.assertIsNone(second)
        self.assertEqual(len(calls), 1)

    async def test_reverse_address_cache_does_not_bypass_user_rate_limit(
        self,
    ) -> None:
        service = _service(
            opener=lambda *_args, **_kwargs: _Response(PHOTON_REVERSE_KOREA),
            user_rate_limit_per_minute=1,
        )
        await service.reverse_address(
            requester_id="account-1",
            latitude=37.579617,
            longitude=126.977041,
        )

        with self.assertRaises(PlaceDiscoveryRateLimitError):
            await service.reverse_address(
                requester_id="account-1",
                latitude=37.579617,
                longitude=126.977041,
            )

    async def test_reverse_address_rejects_invalid_upstream_shape(self) -> None:
        service = _service(
            opener=lambda *_args, **_kwargs: _Response(b'{"features":null}')
        )

        with self.assertRaises(PlaceDiscoveryUnavailableError):
            await service.reverse_address(
                requester_id="account-1",
                latitude=37.5,
                longitude=127,
            )


class NolPlaceDiscoveryServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_nol_image_renditions_and_fallbacks(self) -> None:
        base = "https://multimedia.yanolja.com/images/nol-pois/example"
        square = base + "?type=cover&width=256"
        full = base + "?type=resize&width=1000"
        cases = (
            ({"sizes": {"small_square": {"url": square}, "full": {"url": full}}}, square, full),
            ({"sizes": {"large": {"url": full}}}, full, full),
            ({"sizes": {"full": {"url": "https://unrelated.example/photo"}}}, None, None),
            ({"sourceUrl": "example.com", "sizes": None}, None, None),
            (None, None, None),
        )
        for image, expected_thumb, expected_cover in cases:
            with self.subTest(image=image):
                poi = NOL_POIS["data"]["pois"][0]
                response = {"data": {"pois": [{**poi, "source": {**poi["source"], "image": image}}]}}

                def opener(request, *, timeout):
                    self.assertIn("names geolocation image", json.loads(request.data)["query"])
                    return _Response(json.dumps(response).encode())

                places = await _nol_service(opener=opener).discover(query="카페", requester_id="tester")
                self.assertEqual((places[0].thumbnailUrl, places[0].coverImageUrl), (expected_thumb, expected_cover))

    async def test_maps_keyword_search_without_fabricating_an_address(self) -> None:
        requests = []

        def opener(request, *, timeout):
            requests.append((request, timeout))
            return _Response(json.dumps(NOL_POIS).encode())

        service = _nol_service(opener=opener)
        results = await service.discover(
            query="카페",
            requester_id="account-1",
            offset=20,
        )

        self.assertEqual(len(requests), 1)
        request, timeout = requests[0]
        body = json.loads(request.data)
        self.assertEqual(request.full_url, "https://nol.example.test/graphql")
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.get_header("User-agent"), "test-agent")
        self.assertEqual(timeout, 2.5)
        self.assertEqual(body["operationName"], "SearchPois")
        self.assertEqual(body["variables"]["keyword"], "카페")
        self.assertEqual(body["variables"]["from"], 20)
        self.assertEqual(body["variables"]["size"], 20)
        self.assertEqual(body["variables"]["sortBy"], "score")
        self.assertNotIn("lat", body["variables"])
        self.assertEqual(results[0].id, "nol:poi-near")
        self.assertEqual(results[0].name, "카페숍")
        self.assertIsNone(results[0].address)
        self.assertEqual(results[0].areaName, "가고시마")
        self.assertEqual(results[0].primaryType, "coffee")
        self.assertEqual(results[1].primaryType, "shopping")
        self.assertEqual(results[2].primaryType, "stay")

    async def test_keyword_search_is_cached_across_location_hints(self) -> None:
        calls = []

        def opener(*_args, **_kwargs):
            calls.append(True)
            return _Response(json.dumps(NOL_POIS).encode())

        service = _nol_service(opener=opener)
        await service.discover(
            query="카페",
            requester_id="account-1",
            latitude=31.5,
            longitude=130.5,
            offset=0,
        )
        await service.discover(
            query="카페",
            requester_id="account-2",
            latitude=37.5,
            longitude=127.0,
            offset=0,
        )

        self.assertEqual(len(calls), 1)

    async def test_keyword_offsets_use_separate_cache_entries(self) -> None:
        calls = []

        def opener(*_args, **_kwargs):
            calls.append(True)
            return _Response(json.dumps(NOL_POIS).encode())

        service = _nol_service(opener=opener)
        await service.discover(query="카페", requester_id="account-1", offset=0)
        await service.discover(query="카페", requester_id="account-1", offset=20)

        self.assertEqual(len(calls), 2)

    async def test_region_search_enforces_radius_and_enriches_ranking(self) -> None:
        requests = []
        responses = [NOL_POIS, NOL_REVIEWS]

        def opener(request, *, timeout):
            requests.append(json.loads(request.data))
            return _Response(json.dumps(responses.pop(0)).encode())

        service = _nol_service(opener=opener)
        results = await service.region_recommendations(
            requester_id="account-1",
            latitude=31.5914152,
            longitude=130.5555641,
            radius_km=2,
            area_name=None,
        )

        self.assertEqual(len(requests), 2)
        search_variables = requests[0]["variables"]
        self.assertEqual(search_variables["keyword"], "")
        self.assertEqual(search_variables["sortBy"], "distance")
        self.assertEqual(search_variables["distance"], "2km")
        self.assertEqual(requests[1]["operationName"], "GetNolReviewResourceBoards")
        self.assertEqual([result.id for result in results], [
            "nol:poi-reviewed",
            "nol:poi-near",
        ])
        self.assertEqual(results[0].rating, 4.6)
        self.assertEqual(results[0].reviewCount, 8)
        self.assertIsNone(results[1].rating)
        self.assertEqual(results[1].reviewCount, 0)
        self.assertNotIn("nol:poi-outside", [result.id for result in results])

    async def test_region_search_keeps_candidates_when_review_lookup_fails(
        self,
    ) -> None:
        calls = 0

        def opener(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return _Response(json.dumps(NOL_POIS).encode())
            raise socket.timeout()

        service = _nol_service(opener=opener)
        results = await service.region_recommendations(
            requester_id="account-1",
            latitude=31.5914152,
            longitude=130.5555641,
            radius_km=2,
            area_name=None,
        )

        self.assertEqual(len(results), 2)
        self.assertTrue(all(result.rating is None for result in results))
        self.assertTrue(all(result.reviewCount is None for result in results))

    async def test_area_search_is_merged_without_radius_pruning(self) -> None:
        requests = []
        responses = [NOL_POIS, NOL_AREA_POIS, NOL_REVIEWS]

        def opener(request, *, timeout):
            requests.append(json.loads(request.data))
            return _Response(json.dumps(responses.pop(0)).encode())

        service = _nol_service(opener=opener)
        results = await service.region_recommendations(
            requester_id="account-1",
            latitude=31.5914152,
            longitude=130.5555641,
            radius_km=2,
            area_name="가고시마",
        )

        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[0]["variables"]["size"], 20)
        self.assertEqual(requests[1]["variables"]["keyword"], "가고시마")
        self.assertEqual(requests[1]["variables"]["size"], 20)
        self.assertEqual(requests[1]["variables"]["sortBy"], "score")
        self.assertEqual(
            len(requests[2]["variables"]["resources"]),
            3,
        )
        self.assertIn("nol:poi-outside", [result.id for result in results])

    async def test_area_search_failure_falls_back_to_nearby_results(self) -> None:
        calls = 0

        def opener(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return _Response(json.dumps(NOL_POIS).encode())
            if calls == 2:
                return _Response(b'{"errors":[{"message":"temporary"}]}')
            return _Response(json.dumps(NOL_REVIEWS).encode())

        service = _nol_service(opener=opener)
        results = await service.region_recommendations(
            requester_id="account-1",
            latitude=31.5914152,
            longitude=130.5555641,
            radius_km=2,
            area_name="가고시마",
        )

        self.assertEqual(calls, 3)
        self.assertEqual(
            {result.id for result in results},
            {"nol:poi-near", "nol:poi-reviewed"},
        )

    async def test_multi_anchor_search_deduplicates_and_round_robins_buckets(
        self,
    ) -> None:
        requests = []
        primary_payload = _nol_payload(
            _nol_poi("station", 31.0, 130.01),
            _nol_poi("primary-second", 31.0, 130.02),
            _nol_poi("shared", 31.0, 130.03),
        )
        secondary_payload = _nol_payload(
            _nol_poi("secondary", 31.0, 130.19),
            _nol_poi("shared", 31.0, 130.03),
        )
        reviews = {
            "station": (100, 4.9),
            "primary-second": (20, 4.8),
            "shared": (2, 3.0),
            "secondary": (1, 4.0),
        }

        def opener(request, *, timeout):
            body = json.loads(request.data)
            requests.append(body)
            if body["operationName"] == "GetNolReviewResourceBoards":
                boards = [
                    {
                        "resourceId": resource["resourceId"],
                        "resourceType": resource["resourceType"],
                        "reviewsCount": reviews[resource["resourceId"]][0],
                        "averageRating": reviews[resource["resourceId"]][1],
                    }
                    for resource in body["variables"]["resources"]
                ]
                return _Response(
                    json.dumps(
                        {"data": {"mgetNolReviewResourceBoards": boards}}
                    ).encode()
                )
            payload = (
                primary_payload
                if body["variables"]["lon"] == "130.0000000"
                else secondary_payload
            )
            return _Response(json.dumps(payload).encode())

        service = _nol_service(opener=opener)
        results = await service.region_recommendations(
            requester_id="account-1",
            latitude=31,
            longitude=130,
            radius_km=30,
            points=((31, 130.2),),
        )

        self.assertEqual([result.id for result in results[:2]], [
            "nol:station",
            "nol:secondary",
        ])
        self.assertEqual(
            {result.id for result in results},
            {
                "nol:station",
                "nol:primary-second",
                "nol:shared",
                "nol:secondary",
            },
        )
        self.assertEqual(len(results), 4)
        search_requests = [
            request
            for request in requests
            if request["operationName"] == "SearchPois"
        ]
        self.assertEqual(len(search_requests), 2)
        self.assertTrue(
            all(request["variables"]["size"] == 20 for request in search_requests)
        )

    async def test_review_enrichment_uses_batches_of_at_most_thirty(self) -> None:
        batch_sizes = []

        def opener(request, *, timeout):
            body = json.loads(request.data)
            batch_sizes.append(len(body["variables"]["resources"]))
            return _Response(
                b'{"data":{"mgetNolReviewResourceBoards":[]}}'
            )

        results = [
            PlaceDiscoveryResult(
                id=f"nol:poi-{index}",
                name=f"POI {index}",
                address=None,
                latitude=0,
                longitude=0,
            )
            for index in range(65)
        ]
        resource_types = {
            f"poi-{index}": "attraction" for index in range(65)
        }

        summaries = await _nol_service(
            opener=opener,
        )._fetch_review_summaries(results, resource_types)

        self.assertEqual(summaries, {})
        self.assertEqual(sorted(batch_sizes), [5, 30, 30])

    async def test_multi_anchor_partial_failure_keeps_successful_candidates(
        self,
    ) -> None:
        def opener(request, *, timeout):
            body = json.loads(request.data)
            if body["operationName"] == "GetNolReviewResourceBoards":
                return _Response(
                    b'{"data":{"mgetNolReviewResourceBoards":[]}}'
                )
            if body["variables"]["lon"] == "130.2000000":
                raise socket.timeout()
            return _Response(
                json.dumps(_nol_payload(_nol_poi("primary", 31, 130))).encode()
            )

        results = await _nol_service(opener=opener).region_recommendations(
            requester_id="account-1",
            latitude=31,
            longitude=130,
            radius_km=30,
            points=((31, 130.2),),
        )

        self.assertEqual([result.id for result in results], ["nol:primary"])

    async def test_complete_region_fetch_rejects_partial_anchor_results(self) -> None:
        def opener(request, *, timeout):
            body = json.loads(request.data)
            if body["operationName"] == "GetNolReviewResourceBoards":
                return _Response(b'{"data":{"mgetNolReviewResourceBoards":[]}}')
            if body["variables"]["lon"] == "130.2000000":
                raise socket.timeout()
            return _Response(
                json.dumps(_nol_payload(_nol_poi("primary", 31, 130))).encode()
            )

        with self.assertRaises(PlaceDiscoveryTimeoutError):
            await _nol_service(opener=opener).region_recommendations(
                requester_id="account-1",
                latitude=31,
                longitude=130,
                radius_km=30,
                points=((31, 130.2),),
                bypass_cache=True,
                require_complete=True,
            )

    async def test_multi_anchor_rate_limit_is_never_hidden_by_partial_success(
        self,
    ) -> None:
        def opener(request, *, timeout):
            body = json.loads(request.data)
            if body["variables"]["lon"] == "130.2000000":
                raise HTTPError(request.full_url, 429, "limited", {}, None)
            return _Response(
                json.dumps(_nol_payload(_nol_poi("primary", 31, 130))).encode()
            )

        with self.assertRaises(PlaceDiscoveryRateLimitError):
            await _nol_service(opener=opener).region_recommendations(
                requester_id="account-1",
                latitude=31,
                longitude=130,
                radius_km=30,
                points=((31, 130.2),),
            )

    async def test_optional_region_calls_propagate_rate_limits(self) -> None:
        def area_limited_opener(request, *, timeout):
            body = json.loads(request.data)
            if body["variables"]["keyword"]:
                raise HTTPError(request.full_url, 429, "limited", {}, None)
            return _Response(json.dumps(NOL_POIS).encode())

        with self.assertRaises(PlaceDiscoveryRateLimitError):
            await _nol_service(
                opener=area_limited_opener
            ).region_recommendations(
                requester_id="account-1",
                latitude=31.5914152,
                longitude=130.5555641,
                radius_km=2,
                area_name="가고시마",
            )

        def reviews_limited_opener(request, *, timeout):
            body = json.loads(request.data)
            if body["operationName"] == "GetNolReviewResourceBoards":
                raise HTTPError(request.full_url, 429, "limited", {}, None)
            return _Response(json.dumps(NOL_POIS).encode())

        with self.assertRaises(PlaceDiscoveryRateLimitError):
            await _nol_service(
                opener=reviews_limited_opener
            ).region_recommendations(
                requester_id="account-1",
                latitude=31.5914152,
                longitude=130.5555641,
                radius_km=2,
            )

    async def test_multi_anchor_requests_are_bounded_and_point_sets_coalesce(
        self,
    ) -> None:
        lock = threading.Lock()
        calls = 0
        active = 0
        max_active = 0

        def opener(request, *, timeout):
            nonlocal calls, active, max_active
            with lock:
                calls += 1
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            return _Response(json.dumps(_nol_payload()).encode())

        service = _nol_service(opener=opener)
        arguments = {
            "latitude": 31,
            "longitude": 130,
            "radius_km": 5,
            "points": ((31.4, 130.4), (31.2, 130.2), (31.3, 130.3), (31.1, 130.1)),
        }
        await asyncio.gather(
            service.region_recommendations(requester_id="account-1", **arguments),
            service.region_recommendations(
                requester_id="account-2",
                **{**arguments, "points": tuple(reversed(arguments["points"]))},
            ),
        )

        self.assertEqual(calls, 5)
        self.assertLessEqual(max_active, 3)
        await service.region_recommendations(
            requester_id="account-3",
            latitude=31,
            longitude=130,
            radius_km=5,
            points=((31.5, 130.5),),
        )
        self.assertEqual(calls, 7)

    async def test_graphql_errors_are_unavailable(self) -> None:
        service = _nol_service(
            opener=lambda *_args, **_kwargs: _Response(
                b'{"errors":[{"message":"Unexpected error"}],"data":null}'
            )
        )

        with self.assertRaises(PlaceDiscoveryUnavailableError):
            await service.discover(query="카페", requester_id="account-1")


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

    async def test_route_dispatches_explicit_nol_provider(self) -> None:
        service = AsyncMock()
        service.discover.return_value = []

        with patch(
            "src.routers.places.get_nol_place_discovery_service",
            return_value=service,
        ):
            result = await discover_places(
                q="  카페  ",
                lat=None,
                lng=None,
                provider="nol",
                offset=20,
                user={"account_id": "account-7"},
            )

        self.assertEqual(result, [])
        service.discover.assert_awaited_once_with(
            query="카페",
            requester_id="account-7",
            latitude=None,
            longitude=None,
            offset=20,
        )

    async def test_region_route_passes_authenticated_account(self) -> None:
        service = AsyncMock()
        service.get_snapshot.return_value = RegionRecommendationSnapshot(
            places=(), fetched_at=datetime(2026, 1, 1, tzinfo=timezone.utc), stale=False
        )

        with patch(
            "src.routers.places.get_region_recommendation_snapshot_service",
            return_value=service,
        ):
            result = await get_region_recommendations(
                lat=31.59,
                lng=130.55,
                radiusKm=5,
                areaName="  가고시마  ",
                user={"account_id": "account-8"},
            )

        self.assertEqual(result, [])
        service.get_snapshot.assert_awaited_once_with(
            requester_id="account-8",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
            area_name="가고시마",
            force=False,
        )

    async def test_region_route_parses_normalizes_and_deduplicates_points(
        self,
    ) -> None:
        service = AsyncMock()
        service.get_snapshot.return_value = RegionRecommendationSnapshot(
            places=(), fetched_at=datetime(2026, 1, 1, tzinfo=timezone.utc), stale=False
        )

        with patch(
            "src.routers.places.get_region_recommendation_snapshot_service",
            return_value=service,
        ):
            await get_region_recommendations(
                lat=31.59,
                lng=130.55,
                radiusKm=5,
                areaName=None,
                point=[
                    "+31.59000001,+130.55000001",
                    "-0,+0",
                    "-0.0,0.0",
                ],
                user={"account_id": "account-8"},
            )

        service.get_snapshot.assert_awaited_once_with(
            requester_id="account-8",
            latitude=31.59,
            longitude=130.55,
            radius_km=5,
            area_name=None,
            points=((0.0, 0.0),),
            force=False,
        )

    async def test_region_route_rejects_invalid_or_excessive_points(self) -> None:
        cases = (
            ["1,1", "2,2", "3,3", "4,4", "5,5"],
            ["nan,1"],
            ["91,1"],
            ["1,181"],
            ["1"],
            ["north,1"],
        )
        for points in cases:
            with self.subTest(points=points), self.assertRaises(
                HTTPException
            ) as raised:
                await get_region_recommendations(
                    lat=31.59,
                    lng=130.55,
                    radiusKm=5,
                    areaName=None,
                    point=points,
                    user={"account_id": "account-8"},
                )
            self.assertEqual(raised.exception.status_code, 422)

        with self.assertRaises(HTTPException) as raised:
            await get_region_recommendations(
                lat=math.nan,
                lng=130.55,
                radiusKm=5,
                areaName=None,
                point=None,
                user={"account_id": "account-8"},
            )
        self.assertEqual(raised.exception.status_code, 422)

    async def test_reverse_address_route_passes_authenticated_account(self) -> None:
        service = AsyncMock()
        service.reverse_address.return_value = "Seoul, South Korea (KR)"

        with patch(
            "src.routers.places.get_place_discovery_service",
            return_value=service,
        ):
            result = await reverse_address(
                lat=37.579617,
                lng=126.977041,
                user={"account_id": "account-9"},
            )

        self.assertEqual(
            result.model_dump(),
            {"address": "Seoul, South Korea (KR)"},
        )
        service.reverse_address.assert_awaited_once_with(
            requester_id="account-9",
            latitude=37.579617,
            longitude=126.977041,
        )

    async def test_reverse_address_route_returns_null_when_missing(self) -> None:
        service = AsyncMock()
        service.reverse_address.return_value = None

        with patch(
            "src.routers.places.get_place_discovery_service",
            return_value=service,
        ):
            result = await reverse_address(
                lat=0,
                lng=0,
                user={"account_id": "account-9"},
            )

        self.assertEqual(result.model_dump(), {"address": None})

    async def test_reverse_address_route_maps_service_errors(self) -> None:
        cases = (
            (PlaceDiscoveryRateLimitError("limited"), 429, {"Retry-After": "60"}),
            (PlaceDiscoveryTimeoutError("timed out"), 504, None),
            (PlaceDiscoveryUnavailableError("unavailable"), 502, None),
        )
        for error, expected_status, expected_headers in cases:
            with self.subTest(error=type(error).__name__):
                service = AsyncMock()
                service.reverse_address.side_effect = error
                with (
                    patch(
                        "src.routers.places.get_place_discovery_service",
                        return_value=service,
                    ),
                    self.assertRaises(HTTPException) as raised,
                ):
                    await reverse_address(
                        lat=37.5,
                        lng=127,
                        user={"account_id": "account-9"},
                    )
                self.assertEqual(raised.exception.status_code, expected_status)
                if expected_headers is not None:
                    self.assertEqual(raised.exception.headers, expected_headers)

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
        self.assertTrue(discover_route.response_model_exclude_unset)
        region_route = next(
            route
            for route in router.routes
            if route.path == "/api/places/region-recommendations"
        )
        self.assertLess(
            router.routes.index(region_route), router.routes.index(dynamic_route)
        )
        self.assertIn(
            get_current_user,
            [dependency.call for dependency in region_route.dependant.dependencies],
        )
        self.assertTrue(region_route.response_model_exclude_unset)
        reverse_route = next(
            route
            for route in router.routes
            if route.path == "/api/places/reverse-address"
        )
        self.assertLess(
            router.routes.index(reverse_route), router.routes.index(dynamic_route)
        )
        self.assertIn(
            get_current_user,
            [dependency.call for dependency in reverse_route.dependant.dependencies],
        )

    async def test_photon_rejects_nol_offset(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            await discover_places(
                q="Tokyo",
                lat=None,
                lng=None,
                provider="photon",
                offset=20,
                user={"account_id": "account-1"},
            )
        self.assertEqual(raised.exception.status_code, 422)

    def test_provider_and_region_parameter_bounds_are_documented(self) -> None:
        app = FastAPI()
        app.include_router(router)
        schema = app.openapi()
        discover_parameters = {
            parameter["name"]: parameter["schema"]
            for parameter in schema["paths"]["/api/places/discover"]["get"][
                "parameters"
            ]
        }
        region_parameters = {
            parameter["name"]: parameter["schema"]
            for parameter in schema["paths"][
                "/api/places/region-recommendations"
            ]["get"]["parameters"]
        }
        reverse_parameters = {
            parameter["name"]: parameter["schema"]
            for parameter in schema["paths"]["/api/places/reverse-address"]["get"][
                "parameters"
            ]
        }

        self.assertEqual(discover_parameters["provider"]["enum"], ["photon", "nol"])
        self.assertEqual(discover_parameters["offset"]["minimum"], 0)
        self.assertEqual(region_parameters["radiusKm"]["exclusiveMinimum"], 0)
        self.assertEqual(region_parameters["radiusKm"]["maximum"], 50)
        point_schema = next(
            option
            for option in region_parameters["point"]["anyOf"]
            if option.get("type") == "array"
        )
        self.assertEqual(point_schema["maxItems"], 4)
        self.assertEqual(reverse_parameters["lat"]["minimum"], -90)
        self.assertEqual(reverse_parameters["lat"]["maximum"], 90)
        self.assertEqual(reverse_parameters["lng"]["minimum"], -180)
        self.assertEqual(reverse_parameters["lng"]["maximum"], 180)
        area_name_schema = next(
            option
            for option in region_parameters["areaName"]["anyOf"]
            if option.get("type") == "string"
        )
        self.assertEqual(area_name_schema["maxLength"], 80)


def _service(**overrides) -> PlaceDiscoveryService:
    options = {
        "endpoint_url": "https://photon.example.test/api",
        "user_agent": "test-agent",
        "timeout_seconds": 2.5,
        "reverse_timeout_seconds": 2.5,
        "result_limit": 6,
        "cache_ttl_seconds": 900,
        "cache_max_entries": 16,
        "user_rate_limit_per_minute": 20,
        "upstream_rate_limit_per_minute": 20,
    }
    options.update(overrides)
    return PlaceDiscoveryService(**options)


def _nol_service(**overrides) -> NolPlaceDiscoveryService:
    options = {
        "endpoint_url": "https://nol.example.test/graphql",
        "user_agent": "test-agent",
        "timeout_seconds": 2.5,
        "result_limit": 6,
        "cache_ttl_seconds": 900,
        "cache_max_entries": 16,
        "user_rate_limit_per_minute": 20,
        "upstream_rate_limit_per_minute": 20,
    }
    options.update(overrides)
    return NolPlaceDiscoveryService(**options)


if __name__ == "__main__":
    unittest.main()
