"""전국길관광정보표준데이터 (15017321, plan A8): list pages and rows.

The list page is the real response saved on 2026-12-07
(fixtures/real/std_list_p1.json: 100 of 1,344 rows, no `response` wrapper,
camelCase fields)."""

import copy
import hashlib
import json
import unittest
import urllib.parse

from collector import std
from collector.errors import CallFailed
from collector.http_client import ApiClient, RawResponse
from collector.records import Address, RecordInvalid
from collector.tests.support import FAKE_KEY, FakeTransport, hand_bytes, real_bytes

STD_PATH = "/openapi/tn_pubr_public_stret_tursm_info_api"


def real_rows():
    return json.loads(real_bytes("std_list_p1.json"))["body"]["items"]["item"]


def page_body(rows, page, total, code="00"):
    document = {
        "header": {"resultCode": code, "resultMsg": "NORMAL SERVICE."},
        "body": {"items": {"item": rows} if rows else [], "totalCount": total, "numOfRows": 100, "pageNo": page},
    }
    return json.dumps(document, ensure_ascii=False).encode("utf-8")


def numbered_rows(count):
    """`count` distinct rows made from the real ones (names numbered)."""
    base = real_rows()
    rows = []
    for index in range(count):
        row = dict(base[index % len(base)])
        row["stretNm"] = f"{row['stretNm']} #{index}"
        rows.append(row)
    return rows


class DecodePageTest(unittest.TestCase):
    def test_real_page(self):
        page = std.decode_page(real_bytes("std_list_p1.json"))
        self.assertEqual(page.total_count, 1344)
        self.assertEqual(len(page.items), 100)
        self.assertEqual(page.items[0]["stretNm"], "양천구 지역명소 탐방코스 9")

    def test_response_wrapper_is_also_read(self):
        inner = json.loads(real_bytes("std_list_p1.json"))
        body = json.dumps({"response": inner}, ensure_ascii=False).encode("utf-8")
        self.assertEqual(len(std.decode_page(body).items), 100)

    def test_failing_result_code(self):
        with self.assertRaises(CallFailed) as caught:
            std.decode_page(page_body([], 1, 0, code="30"))
        self.assertEqual(caught.exception.result_code, "30")

    def test_gateway_xml_error(self):
        with self.assertRaises(CallFailed) as caught:
            std.decode_page(hand_bytes("api_gateway_error.xml"))
        self.assertEqual(caught.exception.result_code, "30")

    def test_result_code_is_never_echoed_when_unsafe(self):
        with self.assertRaises(CallFailed) as caught:
            std.decode_page(page_body([], 1, 0, code=FAKE_KEY))
        self.assertNotIn(FAKE_KEY, caught.exception.describe())

    def test_empty_items_and_bad_total(self):
        self.assertEqual(std.decode_page(page_body([], 15, 1344)).items, ())
        with self.assertRaises(CallFailed):
            std.decode_page(page_body([], 1, "many"))


class FetchAllTest(unittest.TestCase):
    def fetch(self, rows, total=None, page_size=100):
        total = len(rows) if total is None else total

        def handler(url):
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
            page, size = int(query["pageNo"]), int(query["numOfRows"])
            return RawResponse(200, page_body(rows[(page - 1) * size: page * size], page, total))

        transport = FakeTransport(handler)
        client = ApiClient(transport, FAKE_KEY, lambda seconds: None)
        return std.fetch_all(client, page_size=page_size), transport

    def test_pages_until_total_count(self):
        rows, transport = self.fetch(numbered_rows(1344))
        self.assertEqual(len(rows), 1344)
        self.assertEqual(len(transport.calls), 14)
        first = urllib.parse.urlsplit(transport.calls[0])
        self.assertEqual((first.scheme, first.netloc, first.path), ("https", "api.data.go.kr", STD_PATH))
        query = urllib.parse.parse_qsl(first.query)
        self.assertEqual(query[:4], [("pageNo", "1"), ("numOfRows", "100"), ("type", "json"), ("serviceKey", FAKE_KEY)])

    def test_short_list_is_an_error(self):
        with self.assertRaises(CallFailed) as caught:
            self.fetch(numbered_rows(150), total=300)
        self.assertIn("incomplete", caught.exception.describe())


class ParseHelpersTest(unittest.TestCase):
    def test_duration(self):
        cases = {
            "2시간": 120, "1시간 30분": 90, "2시간30분": 150, "3~4시간": 240, "1~2시간": 120, "40분": 40,
            "총 11시간 20분": 680, "3시간08분": 188, "약 2시간": 120, "1시간~1시간30분": 90, "2시간 내외": 120,
            "4 ~ 5 시간": 300, "1.5시간": 90,
            "": None, "반나절": None, "0분": None, "2": None, None: None, "2시간 / 3시간": None,
        }
        for text, minutes in cases.items():
            self.assertEqual(std.parse_duration_min(text), minutes, text)

    def test_distance(self):
        cases = {"3.7": 3.7, "24": 24.0, "449": 449.0, "3.7km": 3.7, "약 5 km": 5.0, " 4.63 ": 4.63,
                 "": None, "0": None, "abc": None, "1,200": None, None: None, "3~4": None}
        for text, km in cases.items():
            self.assertEqual(std.parse_distance_km(text), km, text)

    def test_region(self):
        cases = {
            "서울특별시 양천구 목동중앙북로16길3": "서울 양천구",
            "충청남도 부여군 부여읍 구교리 34-2": "충남 부여군",
            "경기도 수원시 권선구 오목천동 40": "경기 수원시",
            "전북특별자치도 장수군 장수읍 수분리 587": "전북 장수군",
            "강원특별자치도 춘천시 중앙로 1": "강원 춘천시",
            "세종특별자치시 한누리대로 2130": "세종",
            "대전광역시 서구 배재로 197번길 41 /": "대전 서구",
            "양천구 목동": None, "": None,
        }
        for address, region in cases.items():
            self.assertEqual(std.region_of(address), region, address)

    def test_id_is_pinned(self):
        # Permanent: the app keys walks and caches by this id.
        self.assertEqual(std.course_id("3140000", "양천구 지역명소 탐방코스 9", "목2동 시장"), "std-8dc3f1b3449b")
        self.assertEqual(std.course_id(" 3140000 ", "양천구  지역명소 탐방코스 9", "목2동 시장 "), "std-8dc3f1b3449b")
        digest = hashlib.sha1("3140000|양천구 지역명소 탐방코스 9|목2동 시장".encode("utf-8")).hexdigest()[:12]
        self.assertEqual("std-" + digest, "std-8dc3f1b3449b")


class ParseRowsTest(unittest.TestCase):
    def test_first_real_row(self):
        parsed = std.parse_rows(real_rows(), lambda line: None)
        course = parsed.courses[0]
        self.assertEqual(course.id, "std-8dc3f1b3449b")
        self.assertEqual(
            (course.source, course.name, course.route_id, course.seq, course.region, course.distance_km,
             course.duration_min, course.level, course.loop, course.reservation, course.updated, course.gpx_url),
            ("std", "양천구 지역명소 탐방코스 9", None, None, "서울 양천구", 3.7, 120, None, False, False,
             "2026-09-17", None))
        self.assertEqual(course.summary, "목2동 시장에서 본각사까지 시장과 문화재를 다양하게 탐방")
        self.assertTrue(course.via.startswith("목2동 시장 → 목동문화체육센터"))
        self.assertEqual((course.agency, course.phone), ("서울특별시 양천구청", "02-2620-3400"))
        self.assertEqual(course.source_url, "https://www.data.go.kr/data/15017321/standard.do")
        self.assertEqual(course.start_address, Address("서울특별시 양천구 목동중앙북로16길3", "서울특별시 양천구 목동 617-3"))
        self.assertEqual(course.end_address, Address("서울특별시 양천구 목동중앙로13나길 20-22", "서울특별시 양천구 목동 202-9"))
        self.assertIsNone(course.start)
        self.assertIsNone(course.end)

    def test_every_real_row_is_valid_with_a_distinct_key(self):
        parsed = std.parse_rows(real_rows(), lambda line: None)
        self.assertEqual((len(parsed.courses), parsed.invalid, parsed.duplicates), (100, 0, ()))
        self.assertEqual(len({c.match_key for c in parsed.courses}), 100)
        for course in parsed.courses:
            self.assertRegex(course.id, r"^std-[0-9a-f]{12}$")
            self.assertEqual(course.id, std.course_id(*course.match_key[:3]))  # provisional base id

    def test_same_base_key_rows_are_all_kept(self):
        # Real rows 35, 36, 38, 39: 우포늪생명길 from 생태관, four lengths.
        # Their stable ids come from collector/std_ids.py (test_std_ids).
        rows = real_rows()
        parsed = std.parse_rows([rows[i] for i in (35, 36, 38, 39)], lambda line: None)
        self.assertEqual(len(parsed.courses), 4)
        self.assertEqual(parsed.duplicates, ())

    def test_exact_duplicates_are_reported_not_invalid(self):
        rows = real_rows()
        lines = []
        parsed = std.parse_rows([rows[0], copy.deepcopy(rows[0]), rows[1]], lines.append)
        self.assertEqual((len(parsed.courses), parsed.invalid), (2, 0))
        self.assertEqual(parsed.duplicates, ("std-8dc3f1b3449b",))
        self.assertTrue(any("duplicate" in line for line in lines))

    def test_invalid_rows(self):
        rows = real_rows()
        cases = [
            dict(rows[0], stretNm=""),
            dict(rows[0], stretNm="가" * 81),       # app name limit 80
            dict(rows[0], beginRdnmadr="", beginLnmadr=""),
            dict(rows[0], insttCode=""),
            "not an object",
        ]
        for raw in cases:
            with self.assertRaises(RecordInvalid):
                std.parse_row(raw, "std-000000000000")
        parsed = std.parse_rows(cases + [rows[1]], lambda line: None)
        self.assertEqual((len(parsed.courses), parsed.invalid), (1, 5))

    def test_optional_fields(self):
        row = dict(real_rows()[0], stretLt="", reqreTime="반나절", referenceDate="2026/09/17",
                   phoneNumber="<script>", endRdnmadr="", endLnmadr="")
        course = std.parse_row(row, "std-000000000000")
        self.assertEqual((course.distance_km, course.duration_min, course.updated, course.phone), (None, None, None, ""))
        self.assertIsNone(course.end_address)
        self.assertEqual(std.parse_row(dict(row, beginRdnmadr="", beginLnmadr="세종특별자치시 도담동 1"),
                                       "std-000000000000").region, "세종")


if __name__ == "__main__":
    unittest.main()
