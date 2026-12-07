"""Address -> point with the juso API and state/geocode.json (A8, D27).

Juso responses here are HAND-MADE (fixtures/hand/juso_*.json, shapes from
the business.juso.go.kr developer docs): no juso key existed when this was
written. Re-record real fixtures once the keys are issued."""

import json
import tempfile
import unittest
import urllib.parse
from unittest import mock
from pathlib import Path

from collector import geocode
from collector.errors import CallFailed
from collector.geocode import CacheEntry, Geocoder
from collector.http_client import RawResponse
from collector.records import Address
from collector.tests.support import (
    FAKE_JUSO_COORD_KEY,
    FAKE_JUSO_SEARCH_KEY,
    FAKE_KEY,
    FakeClock,
    FakeJuso,
    FakeTransport,
    hand_bytes,
)

ROAD = "서울특별시 양천구 목동중앙북로16길3"
JIBUN = "서울특별시 양천구 목동 617-3"
TODAY = "2026-12-07"


def make(server=None, *, keys=True, cache=None, max_calls=3000, budget=600.0, today=TODAY, worst_call=0.0,
         overrides=None):
    server = server or FakeJuso()
    transport = FakeTransport(server)
    clock = FakeClock()
    lines = []
    geocoder = geocode.make_geocoder(
        transport,
        (FAKE_JUSO_SEARCH_KEY, FAKE_JUSO_COORD_KEY) if keys else None,
        dict(cache or {}),
        today,
        clock.sleep,
        clock.monotonic,
        lines.append,
        max_calls=max_calls,
        budget_seconds=budget,
        worst_call_seconds=worst_call,
        overrides=overrides or {},
    )
    return geocoder, transport, clock, lines


class NormalizeTest(unittest.TestCase):
    def test_cleaning_is_conservative(self):
        cases = {
            ROAD: ROAD,
            "  서울특별시   양천구 목동 617-3 ": JIBUN,
            "대전광역시 서구 배재로 197번길 41 /": "대전광역시 서구 배재로 197번길 41",
            "대전광역시 서구 도마2동 426 / 서구 월평동 191-5": "대전광역시 서구 도마2동 426",
            "대전광역시 서구 배재로 197번길 41 / 임의부락": "대전광역시 서구 배재로 197번길 41",
            "전라남도 광양시 다압면 하천리 23번지": "전라남도 광양시 다압면 하천리 23",
            "경상남도 거창군 남상면 남상면 무촌리 40-1": "경상남도 거창군 남상면 무촌리 40-1",
            "서울특별시 종로구 율곡로 99 (와룡동)": "서울특별시 종로구 율곡로 99",
            "서울특별시 종로구 율곡로 99 [정문]": "서울특별시 종로구 율곡로 99",
            "경기도 수원시 권선구 오목천동 40,": "경기도 수원시 권선구 오목천동 40",
        }
        for raw, expected in cases.items():
            self.assertEqual(geocode.normalize_address(raw), expected, raw)

    def test_long_keywords_are_cut_after_the_house_number(self):
        # juso E0010: keyword over 40 Hangul (80 Latin/digit) characters.
        cases = {
            "경상남도 거창군 남상면 감악산로 1035-59 감악산 자연휴양림 입구 주차장 옆 안내판 앞 광장 일대":
                "경상남도 거창군 남상면 감악산로 1035-59",
            "전라남도 광양시 옥룡면 추산리 산136 백계산 동백림 옥룡사지 입구 마을회관 앞 정자":
                "전라남도 광양시 옥룡면 추산리 산136",
        }
        for raw, expected in cases.items():
            self.assertGreater(len(raw), 40)
            self.assertEqual(geocode.normalize_address(raw), expected, raw)
            self.assertLessEqual(geocode.keyword_weight(expected), 80)
        self.assertEqual(geocode.normalize_address("서울특별시 종로구 율곡로 99 창덕궁 돈화문 앞"),
                         "서울특별시 종로구 율곡로 99")

    def test_too_long_without_a_house_number_is_not_searched(self):
        raw = "강원특별자치도 평창군 대관령면 횡계리 대관령 옛길 반정 선자령 풍차길 양떼목장 하늘목장 입구"
        self.assertGreater(geocode.keyword_weight(raw), 80)
        self.assertEqual(geocode.normalize_address(raw), "")

    def test_not_geocodable(self):
        for raw in ("", "   ", "양천구 목동 617-3", "서울특별시", "서울특별시 " + "가" * 80, None):
            self.assertEqual(geocode.normalize_address(raw), "", raw)


class DecodeTest(unittest.TestCase):
    def test_search_hit(self):
        hit = geocode.decode_search(hand_bytes("juso_search_hit.json"), "서울")
        self.assertEqual((hit.adm_cd, hit.rn_mgt_sn, hit.udrt_yn, hit.buld_mnnm, hit.buld_slno),
                         ("1147010100", "114703005083", "0", "3", "0"))

    def test_search_no_result(self):
        self.assertIsNone(geocode.decode_search(hand_bytes("juso_search_empty.json"), "서울"))
        null_rows = json.loads(hand_bytes("juso_search_empty.json"))
        null_rows["results"]["juso"] = None
        self.assertIsNone(geocode.decode_search(json.dumps(null_rows).encode(), "서울"))

    def test_search_in_another_province_is_no_result(self):
        self.assertIsNone(geocode.decode_search(hand_bytes("juso_search_hit.json"), "부산"))

    def two_rows(self, first, second):
        document = json.loads(hand_bytes("juso_search_hit.json"))
        row = document["results"]["juso"][0]
        document["results"]["juso"] = [dict(row, **first), dict(row, **second)]
        document["results"]["common"]["totalCount"] = "2"
        return json.dumps(document, ensure_ascii=False).encode("utf-8")

    def test_first_row_in_the_same_province_and_district_wins(self):
        body = self.two_rows({"siNm": "부산광역시", "sggNm": "중구", "admCd": "2611010100"},
                             {"siNm": "서울특별시", "sggNm": "양천구", "admCd": "1147010100"})
        self.assertEqual(geocode.decode_search(body, ROAD).adm_cd, "1147010100")
        other_district = self.two_rows({"siNm": "서울특별시", "sggNm": "중구", "admCd": "1114010100"},
                                       {"siNm": "서울특별시", "sggNm": "양천구", "admCd": "1147010100"})
        self.assertEqual(geocode.decode_search(other_district, ROAD).adm_cd, "1147010100")

    def test_city_with_districts_and_sejong(self):
        body = self.two_rows({"siNm": "경기도", "sggNm": "수원시 권선구", "admCd": "4111310100"},
                             {"siNm": "경기도", "sggNm": "수원시 장안구", "admCd": "4111110100"})
        self.assertEqual(geocode.decode_search(body, "경기도 수원시 권선구 오목천동 40").adm_cd, "4111310100")
        self.assertEqual(geocode.decode_search(body, "경기도 수원시 장안구 정자동 1").adm_cd, "4111110100")
        self.assertEqual(geocode.decode_search(body, "경기도 수원시 오목천동 40").adm_cd, "4111310100")
        sejong = self.two_rows({"siNm": "세종특별자치시", "sggNm": "", "admCd": "3611010100"},
                               {"siNm": "세종특별자치시", "sggNm": "", "admCd": "3611010200"})
        self.assertEqual(geocode.decode_search(sejong, "세종특별자치시 한누리대로 2130").adm_cd, "3611010100")

    def test_no_row_in_the_same_district_is_not_found(self):
        body = self.two_rows({"siNm": "부산광역시", "sggNm": "중구"}, {"siNm": "서울특별시", "sggNm": "중구"})
        self.assertIsNone(geocode.decode_search(body, ROAD))

    def test_search_with_bad_codes_is_a_failure_not_a_result(self):
        # Not cached as "no such address": a wrong assumption about the real
        # shape must not mark every address unknown for 30 days.
        for field, value in (("admCd", "11470"), ("rnMgtSn", "x" * 12), ("udrtYn", "2"), ("buldMnnm", ""),
                             ("buldSlno", "-1"), ("admCd", "1147010100&confmKey=x")):
            document = json.loads(hand_bytes("juso_search_hit.json"))
            document["results"]["juso"][0][field] = value
            with self.assertRaises(CallFailed, msg=field) as caught:
                geocode.decode_search(json.dumps(document).encode(), "서울")
            self.assertFalse(caught.exception.retryable)

    def test_numbers_may_come_as_numbers(self):
        document = json.loads(hand_bytes("juso_search_hit.json"))
        document["results"]["juso"][0].update(buldMnnm=3, buldSlno=0)
        hit = geocode.decode_search(json.dumps(document).encode(), "서울")
        self.assertEqual((hit.buld_mnnm, hit.buld_slno), ("3", "0"))

    def test_keyword_errors_are_no_result(self):
        for code in ("E0005", "E0006", "E0008", "E0009", "E0011", "E0012", "E0013", "E0015"):
            body = json.dumps({"results": {"common": {"errorCode": code, "errorMessage": "x"}, "juso": None}}).encode()
            self.assertIsNone(geocode.decode_search(body, "서울"), code)

    def test_unknown_codes_are_failures(self):
        for code in ("E0002", "E0099", "E1234"):
            body = json.dumps({"results": {"common": {"errorCode": code}, "juso": None}}).encode()
            for decode in (lambda b: geocode.decode_search(b, "서울"), geocode.decode_coord):
                with self.assertRaises(CallFailed, msg=code):
                    decode(body)

    def test_key_and_rate_errors_stop(self):
        for name, code in (("juso_error_E0001.json", "E0001"), ("juso_error_E0007.json", "E0007")):
            with self.assertRaises(geocode.JusoRefused) as caught:
                geocode.decode_search(hand_bytes(name), "서울")
            self.assertEqual(caught.exception.result_code, code)
            self.assertFalse(caught.exception.retryable)

    def test_system_error_and_broken_bodies_are_retryable_failures(self):
        system = json.dumps({"results": {"common": {"errorCode": "-999"}}}).encode()
        for body in (system, b"<html>oops</html>", b"{", json.dumps({"results": 1}).encode()):
            with self.assertRaises(CallFailed) as caught:
                geocode.decode_search(body, "서울")
            self.assertNotIsInstance(caught.exception, geocode.JusoRefused)

    def test_coord(self):
        self.assertEqual(geocode.decode_coord(hand_bytes("juso_coord_hit.json")), (945684.251, 1949658.4013))
        with self.assertRaises(CallFailed):  # codes from a search hit always have a building
            geocode.decode_coord(hand_bytes("juso_search_empty.json"))
        for bad in ("nan", "", "x"):
            document = json.loads(hand_bytes("juso_coord_hit.json"))
            document["results"]["juso"][0]["entX"] = bad
            with self.assertRaises(CallFailed, msg=bad):
                geocode.decode_coord(json.dumps(document).encode())


class GeocoderTest(unittest.TestCase):
    def test_road_address_hit(self):
        geocoder, transport, _, _ = make()
        point = geocoder.locate(Address(ROAD, JIBUN))
        self.assertIsNotNone(point)
        lat, lon = point
        self.assertTrue(33 < lat < 39 and 124 < lon < 132)
        self.assertEqual((round(lat, 5), round(lon, 5)), point)
        self.assertEqual(len(transport.calls), 2)
        entry = geocoder.cache[ROAD]
        self.assertEqual((entry.lat, entry.lon, entry.method, entry.date), (lat, lon, "road", TODAY))
        self.assertTrue(geocoder.dirty)

    def test_calls_use_the_documented_endpoints_and_their_own_keys(self):
        geocoder, transport, _, _ = make()
        geocoder.locate(Address(ROAD, ""))
        search, coord = (urllib.parse.urlsplit(url) for url in transport.calls)
        self.assertEqual((search.scheme, search.netloc, search.path), ("https", "business.juso.go.kr", "/addrlink/addrLinkApi.do"))
        self.assertEqual(coord.path, "/addrlink/addrCoordApi.do")
        sq, cq = dict(urllib.parse.parse_qsl(search.query)), dict(urllib.parse.parse_qsl(coord.query))
        self.assertEqual((sq["keyword"], sq["resultType"], sq["currentPage"], sq["countPerPage"]), (ROAD, "json", "1", "5"))
        self.assertEqual(sq["confmKey"], FAKE_JUSO_SEARCH_KEY)
        self.assertEqual(cq["confmKey"], FAKE_JUSO_COORD_KEY)
        self.assertEqual(sorted(cq), ["admCd", "buldMnnm", "buldSlno", "confmKey", "resultType", "rnMgtSn", "udrtYn"])
        for url in transport.calls:
            self.assertNotIn("serviceKey", url)
            self.assertNotIn(urllib.parse.quote_plus(FAKE_KEY), url)

    def test_road_miss_then_jibun(self):
        geocoder, transport, _, _ = make(FakeJuso(missing={ROAD}))
        point = geocoder.locate(Address(ROAD, JIBUN))
        self.assertIsNotNone(point)
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(geocoder.cache[JIBUN].method, "jibun")
        self.assertEqual((geocoder.cache[ROAD].method, geocoder.cache[ROAD].lat), ("none", None))

    def test_cache_hit_makes_no_call(self):
        cache = {ROAD: CacheEntry(37.5, 126.9, "road", "2026-06-01")}  # under 365 days old
        geocoder, transport, _, _ = make(cache=cache)
        self.assertEqual(geocoder.locate(Address(ROAD, JIBUN)), (37.5, 126.9))
        self.assertEqual(transport.calls, [])
        self.assertFalse(geocoder.dirty)

    def test_same_address_twice_in_a_run_is_asked_once(self):
        geocoder, transport, _, _ = make(FakeJuso(missing={ROAD, JIBUN}))
        self.assertIsNone(geocoder.locate(Address(ROAD, JIBUN)))
        self.assertIsNone(geocoder.locate(Address(ROAD, JIBUN)))
        self.assertEqual(len(transport.calls), 2)

    def test_negative_entries_are_retried_after_30_days(self):
        fresh = {ROAD: CacheEntry(None, None, "none", "2026-11-20")}
        geocoder, transport, _, _ = make(cache=fresh)
        self.assertIsNone(geocoder.locate(Address(ROAD, "")))
        self.assertEqual(transport.calls, [])
        old = {ROAD: CacheEntry(None, None, "none", "2026-11-06")}
        geocoder, transport, _, _ = make(cache=old)
        self.assertIsNotNone(geocoder.locate(Address(ROAD, "")))
        self.assertEqual(geocoder.cache[ROAD].method, "road")

    def test_without_keys_only_the_cache_is_used(self):
        cache = {ROAD: CacheEntry(37.5, 126.9, "road", TODAY)}
        geocoder, transport, _, _ = make(keys=False, cache=cache)
        self.assertEqual(geocoder.locate(Address(ROAD, "")), (37.5, 126.9))
        self.assertIsNone(geocoder.locate(Address("부산광역시 중구 중앙대로 1", "")))
        self.assertEqual(transport.calls, [])
        self.assertFalse(geocoder.dirty)
        self.assertIn("키 없음", geocoder.notice())
        self.assertNotIn("⚠️", geocoder.notice())

    def test_refused_key_stops_and_caches_nothing(self):
        geocoder, transport, _, lines = make(FakeJuso(error=RawResponse(200, hand_bytes("juso_error_E0001.json"))))
        self.assertIsNone(geocoder.locate(Address(ROAD, JIBUN)))
        self.assertIsNone(geocoder.locate(Address("부산광역시 중구 중앙대로 1", "")))
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(geocoder.cache, {})
        self.assertIn("E0001", geocoder.stopped)
        self.assertIn("⚠️", geocoder.notice())

    def test_rate_limit_answer_stops(self):
        geocoder, transport, _, _ = make(FakeJuso(error=RawResponse(200, hand_bytes("juso_error_E0007.json"))))
        geocoder.locate(Address(ROAD, JIBUN))
        self.assertEqual(len(transport.calls), 1)
        self.assertIn("E0007", geocoder.stopped)

    def test_consecutive_failures_stop_and_cache_nothing(self):
        geocoder, transport, _, _ = make(FakeJuso(error=CallFailed("juso", "request failed (timeout)")))
        for number in range(10):
            geocoder.locate(Address(f"서울특별시 양천구 목동로 {number + 1}", ""))
        # 3 addresses x (1 try + 1 retry), then no more calls.
        self.assertEqual(len(transport.calls), 6)
        self.assertEqual(geocoder.cache, {})
        self.assertIn("unavailable", geocoder.stopped)

    def test_a_failure_is_not_retried_in_the_same_run(self):
        server = FakeJuso(failing={ROAD})
        geocoder, transport, _, _ = make(server)
        geocoder.locate(Address(ROAD, ""))
        calls = len(transport.calls)
        geocoder.locate(Address(ROAD, ""))
        self.assertEqual(len(transport.calls), calls)
        self.assertNotIn(ROAD, geocoder.cache)

    def test_call_cap(self):
        geocoder, transport, _, _ = make(max_calls=5)
        found = [geocoder.locate(Address(f"서울특별시 양천구 목동로 {n + 1}", "")) for n in range(10)]
        self.assertEqual(len(transport.calls), 5)
        self.assertEqual(sum(point is not None for point in found), 2)
        self.assertIn("call cap", geocoder.stopped)
        self.assertNotIn("⚠️", geocoder.notice())

    def test_time_budget_and_rate_limit(self):
        geocoder, transport, clock, _ = make(budget=2.0)
        for n in range(50):
            geocoder.locate(Address(f"서울특별시 양천구 목동로 {n + 1}", ""))
        self.assertTrue(all(abs(s - 0.2) < 1e-9 for s in clock.sleeps), clock.sleeps[:5])
        self.assertLessEqual(len(transport.calls), 11)
        self.assertIn("time budget", geocoder.stopped)

    def test_point_outside_korea_is_a_failure_and_stops(self):
        geocoder, transport, _, _ = make(FakeJuso(coord_override=(0.0, 0.0)))
        for n in range(5):
            self.assertIsNone(geocoder.locate(Address(f"서울특별시 양천구 목동로 {n + 1}", "")))
        self.assertEqual(geocoder.cache, {})
        self.assertEqual(len(transport.calls), 6)  # 3 addresses x (search + coord)
        self.assertIn("unavailable", geocoder.stopped)

    def test_coordinates_out_of_utmk_range_are_failures(self):
        for x, y in (("1e300", "1950000"), ("-1e9", "1950000"), ("950000", "NaN"), ("950000", "1e300"),
                     ("500000", "1950000"), ("950000", "2400000")):
            document = json.loads(hand_bytes("juso_coord_hit.json"))
            document["results"]["juso"][0].update(entX=x, entY=y)
            with self.assertRaises(CallFailed, msg=(x, y)):
                geocode.decode_coord(json.dumps(document).encode())

    def test_huge_coordinates_through_the_geocoder_cache_nothing(self):
        geocoder, _, _, _ = make(FakeJuso(coord_override=(1e300, 1e300)))
        self.assertIsNone(geocoder.locate(Address(ROAD, JIBUN)))
        self.assertEqual(geocoder.cache, {})

    def test_an_unexpected_error_fails_one_address_only(self):
        geocoder, _, _, lines = make()
        with mock.patch.object(geocode, "to_point", side_effect=OverflowError("math range error")):
            self.assertIsNone(geocoder.locate(Address(ROAD, "")))
        self.assertEqual(geocoder.cache, {})
        self.assertTrue(any("OverflowError" in line for line in lines))
        self.assertIsNotNone(geocoder.locate(Address(JIBUN, "")))

    def test_keyword_too_long_answer_is_never_cached(self):
        body = json.dumps({"results": {"common": {"errorCode": "E0010"}, "juso": None}}).encode()
        geocoder, _, _, _ = make(FakeJuso(error=RawResponse(200, body)))
        self.assertIsNone(geocoder.locate(Address(ROAD, JIBUN)))
        self.assertEqual(geocoder.cache, {})

    def test_unknown_code_stops_and_caches_nothing(self):
        body = json.dumps({"results": {"common": {"errorCode": "E0099"}, "juso": None}}).encode()
        geocoder, transport, _, _ = make(FakeJuso(error=RawResponse(200, body)))
        for n in range(5):
            geocoder.locate(Address(f"서울특별시 양천구 목동로 {n + 1}", ""))
        self.assertEqual(geocoder.cache, {})
        self.assertEqual(len(transport.calls), 3)  # not retried, 3 failures stop
        self.assertIn("unavailable", geocoder.stopped)


class ExpiryOverrideBudgetTest(unittest.TestCase):
    """Review LOW 6 and LOW 7."""

    def test_points_are_asked_again_after_365_days(self):
        old = {ROAD: CacheEntry(37.5, 126.9, "road", "2025-12-06")}
        geocoder, transport, _, _ = make(cache=old)
        point = geocoder.locate(Address(ROAD, ""))
        self.assertEqual(len(transport.calls), 2)
        self.assertNotEqual(point, (37.5, 126.9))
        self.assertEqual(geocoder.cache[ROAD].date, TODAY)
        recent = {ROAD: CacheEntry(37.5, 126.9, "road", "2025-12-08")}
        geocoder, transport, _, _ = make(cache=recent)
        self.assertEqual(geocoder.locate(Address(ROAD, "")), (37.5, 126.9))
        self.assertEqual(transport.calls, [])

    def test_an_old_point_survives_failures_and_not_found(self):
        old = {ROAD: CacheEntry(37.5, 126.9, "road", "2024-01-01")}
        for server, keys in ((FakeJuso(error=CallFailed("juso", "request failed")), True),
                             (FakeJuso(), False), (FakeJuso(missing={ROAD}), True)):
            geocoder, _, _, _ = make(server, keys=keys, cache=old)
            self.assertEqual(geocoder.locate(Address(ROAD, "")), (37.5, 126.9))
            self.assertEqual(geocoder.cache[ROAD].point, (37.5, 126.9))
        # Not found again: the point stays and is not asked every day.
        self.assertEqual(geocoder.cache[ROAD].date, TODAY)

    def test_overrides_win_over_cache_and_juso(self):
        cache = {ROAD: CacheEntry(37.5, 126.9, "road", TODAY)}
        geocoder, transport, _, _ = make(cache=cache, overrides={ROAD: (37.6, 126.8)})
        self.assertEqual(geocoder.locate(Address(ROAD, JIBUN)), (37.6, 126.8))
        self.assertEqual(transport.calls, [])
        self.assertEqual(geocoder.cache[ROAD].point, (37.5, 126.9))

    def test_override_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "geocode_overrides.json"
            self.assertEqual(geocode.load_overrides(path), ({}, None))
            path.write_text(json.dumps({
                "  서울특별시   양천구 목동 617-3 ": {"lat": 37.544661, "lon": 126.885136},
                "부산광역시 중구 중앙대로 1": {"lat": 10.0, "lon": 10.0},
                "양천구 목동": {"lat": 37.5, "lon": 126.9},
                "서울특별시 종로구 율곡로 99": {"lat": "x"},
            }, ensure_ascii=False), encoding="utf-8")
            overrides, warning = geocode.load_overrides(path)
            self.assertEqual(overrides, {JIBUN: (37.54466, 126.88514)})
            self.assertIn("3", warning)
            path.write_text("[", encoding="utf-8")
            self.assertIn("unreadable", geocode.load_overrides(path)[1])

    def test_no_call_starts_without_time_for_its_worst_case(self):
        geocoder, transport, clock, _ = make(budget=100.0, worst_call=62.0)
        for n in range(400):
            geocoder.locate(Address(f"서울특별시 양천구 목동로 {n + 1}", ""))
        self.assertIn("time budget", geocoder.stopped)
        self.assertLessEqual(clock.now - 1000.0, 100.0 - 62.0 + 0.2)
        geocoder, transport, _, _ = make(budget=50.0, worst_call=62.0)
        geocoder.locate(Address(ROAD, ""))
        self.assertEqual(transport.calls, [])

    def test_default_worst_case_covers_timeouts_and_retry(self):
        self.assertEqual(geocode.Limits().worst_call_seconds, 30.0 * 2 + 2.0)


class CacheFileTest(unittest.TestCase):
    def test_round_trip_and_format(self):
        entries = {ROAD: CacheEntry(37.54466, 126.88514, "road", TODAY),
                   JIBUN: CacheEntry(None, None, "none", TODAY)}
        text = geocode.dumps_cache(entries)
        self.assertEqual(json.loads(text)[JIBUN], {"lat": None, "lon": None, "method": "none", "date": TODAY})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "geocode.json"
            path.write_text(text, encoding="utf-8")
            self.assertEqual(geocode.load_cache(path), (entries, None))

    def test_missing_broken_and_bad_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "geocode.json"
            self.assertEqual(geocode.load_cache(path), ({}, None))
            path.write_text("{", encoding="utf-8")
            entries, warning = geocode.load_cache(path)
            self.assertEqual(entries, {})
            self.assertIn("unreadable", warning)
            path.write_text(json.dumps({
                ROAD: {"lat": 37.5, "lon": 126.9, "method": "road", "date": TODAY},
                "a": {"lat": "x", "lon": 1, "method": "road", "date": TODAY},
                "b": {"lat": 10.0, "lon": 10.0, "method": "road", "date": TODAY},
                "c": {"lat": None, "lon": None, "method": "none", "date": "yesterday"},
            }), encoding="utf-8")
            entries, warning = geocode.load_cache(path)
            self.assertEqual(list(entries), [ROAD])
            self.assertIn("3", warning)


if __name__ == "__main__":
    unittest.main()
