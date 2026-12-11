from __future__ import annotations

import asyncio
import unittest

from src.services.google_maps_links import parse_google_maps_url
from src.services.place_links import _extract_google_place_id, resolve_place_link


KOMEDA_FINAL_URL = (
    "https://www.google.com/maps/place/"
    "%EC%BD%94%EB%A9%94%EB%8B%A4%EC%BB%A4%ED%94%BC+"
    "%EC%B9%B4%EA%B3%A0%EC%8B%9C%EB%A7%88+"
    "%ED%85%90%EB%AA%AC%EC%B9%B8%EC%A0%90/"
    "@31.5903737,130.5534864,19.24z/data="
    "!3m1!5s0x353e60aaa2d6a0b9:0x9264263aeb828ca0"
    "!4m7!3m6!1s0x353e60aaa2e55555:0x7c27368c03dcd76c"
    "!8m2!3d31.5906377!4d130.5545533"
    "!15sCg_qs6DrqZTri6Tsu6TtlLxaEyIR6rOgIOuplOuLpCDsu6TtlLySAQRjYWZl4AEA"
    "!16s%2Fg%2F11f2wc2hqw!18m1!1e1?entry=tts"
    "&g_ep=EgoyMDI2MTIwOC4wIOC7DCoASAFQAw%3D%3D"
)
REMM_FINAL_URL = (
    "https://www.google.com/maps/place/"
    "%EB%A0%98+%EA%B0%80%EA%B3%A0%EC%8B%9C%EB%A7%88/"
    "@31.5900501,130.5529496,19.24z/data="
    "!4m9!3m8!1s0x353e675531c95753:0x7df28fcee10a23a1"
    "!5m2!4m1!1i2!8m2!3d31.5901196!4d130.5531487"
    "!16s%2Fg%2F1tj1pvhp!18m1!1e1?entry=tts"
    "&g_ep=EgoyMDI2MTIwOC4wIOC7DCoASAFQAw%3D%3D"
)


class GoogleMapsLinkParserTests(unittest.TestCase):
    def test_komeda_redirect_prefers_place_target_over_camera_and_building(self):
        parsed = parse_google_maps_url(KOMEDA_FINAL_URL)
        resolved = asyncio.run(resolve_place_link(KOMEDA_FINAL_URL))

        self.assertEqual(parsed.latitude, 31.5906377)
        self.assertEqual(parsed.longitude, 130.5545533)
        self.assertEqual(resolved.provider, "google")
        self.assertEqual(
            resolved.source_place_id,
            "0x353e60aaa2e55555:0x7c27368c03dcd76c",
        )
        self.assertNotEqual(
            resolved.source_place_id,
            "0x353e60aaa2d6a0b9:0x9264263aeb828ca0",
        )

    def test_remm_redirect_prefers_place_target_over_camera(self):
        parsed = parse_google_maps_url(REMM_FINAL_URL)

        self.assertEqual(parsed.latitude, 31.5901196)
        self.assertEqual(parsed.longitude, 130.5531487)
        self.assertEqual(
            _extract_google_place_id(REMM_FINAL_URL),
            "0x353e675531c95753:0x7df28fcee10a23a1",
        )

    def test_parses_coordinates_from_maps_short_link_destination(self):
        url = (
            "https://www.google.com/maps/place/"
            "%EB%8D%94%EC%88%B2+%EC%95%84%EC%B9%B4%EB%8D%B0%EB%AF%B8%ED%95%98%EC%9A%B0%EC%8A%A4/"
            "data=!4m6!3m5!1s0x357ca18eccd46885:0x8724d1f4254d66f!8m2"
            "!3d37.6400262!4d127.0002986!16s%2Fg%2F1tf18pqz"
        )

        parsed = parse_google_maps_url(url)

        self.assertEqual(parsed.query_text, "더숲 아카데미하우스")
        self.assertEqual(parsed.latitude, 37.6400262)
        self.assertEqual(parsed.longitude, 127.0002986)

    def test_parses_coordinates_from_viewport_url(self):
        parsed = parse_google_maps_url(
            "https://www.google.com/maps/place/Test/@37.5,127.25,17z"
        )

        self.assertEqual(parsed.latitude, 37.5)
        self.assertEqual(parsed.longitude, 127.25)

    def test_parses_coordinates_from_ll_query(self):
        parsed = parse_google_maps_url(
            "https://maps.google.com/?q=Test&ll=37.5%2C127.25"
        )

        self.assertEqual(parsed.latitude, 37.5)
        self.assertEqual(parsed.longitude, 127.25)

    def test_parses_coordinate_only_query(self):
        parsed = parse_google_maps_url(
            "https://maps.google.com/?q=37.5%2C127.25"
        )

        self.assertEqual(parsed.latitude, 37.5)
        self.assertEqual(parsed.longitude, 127.25)

    def test_final_pin_coordinate_is_not_part_of_tracking_query(self):
        parsed = parse_google_maps_url(
            "https://www.google.com/maps/place/Cafe/@1,2,14z/"
            "data=!3m3!1s0xab:0xcd!8m2!3d31.59!4d130.55?entry=share"
        )
        self.assertEqual((parsed.latitude, parsed.longitude), (31.59, 130.55))

    def test_rejects_out_of_range_coordinates(self):
        parsed = parse_google_maps_url(
            "https://www.google.com/maps/place/Test/@137.5,227.25,17z"
        )

        self.assertIsNone(parsed.latitude)
        self.assertIsNone(parsed.longitude)

    def test_invalid_place_target_falls_back_to_valid_camera(self):
        url = (
            "https://www.google.com/maps/place/Test/@37.5,127.25,17z/data="
            "!4m6!3m5!1s0x357ca18eccd46885:0x8724d1f4254d66f"
            "!8m2!3d137.5!4d227.25"
        )

        parsed = parse_google_maps_url(url)

        self.assertEqual(parsed.latitude, 37.5)
        self.assertEqual(parsed.longitude, 127.25)
        self.assertIsNone(_extract_google_place_id(url))

    def test_does_not_use_unrelated_route_pin_as_place_target(self):
        url = (
            "https://www.google.com/maps/dir/Origin/Destination/"
            "@37.5,127.25,12z/data=!4m2!3m1"
            "!1s0x357ca18eccd46885:0x8724d1f4254d66f"
            "!3d36.25!4d128.5"
        )

        parsed = parse_google_maps_url(url)

        self.assertEqual(parsed.latitude, 37.5)
        self.assertEqual(parsed.longitude, 127.25)
        self.assertIsNone(_extract_google_place_id(url))


if __name__ == "__main__":
    unittest.main()
