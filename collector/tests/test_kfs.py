"""산림청 둘레길 (kfs, 15158968): list pages, rows -> courses, GPX URLs and
zipped GPX lines. Normal paths use the real responses saved 2026-12-07."""

import unittest

from collector import config, kfs
from collector.errors import CallFailed
from collector.http_client import ApiClient, RawResponse
from collector.records import RecordInvalid
from collector.tests.support import (
    FAKE_KEY,
    KFS_ROWS,
    KFS_ROWS_WITH_GPX,
    FakeClock,
    hand_bytes,
    kfs_page_body,
    real_bytes,
    real_kfs_rows,
)

ROWS = {row["dullegilid"]: row for row in real_kfs_rows()}
NO_GPX = {"dulle_13", "dulle_14", "dulle_4", "dulle_5"}


class SequenceTransport:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.urls = []

    def get(self, url, *, operation, timeout, max_bytes):
        self.urls.append(url)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def client(*outcomes):
    transport = SequenceTransport(*outcomes)
    return ApiClient(transport, FAKE_KEY, FakeClock().sleep), transport


class DecodePageTest(unittest.TestCase):
    def test_real_page(self):
        page = kfs.decode_page(real_bytes("kfs_course_list_p1.xml"))
        self.assertEqual((len(page.items), page.total_count), (KFS_ROWS, KFS_ROWS))
        first = page.items[0]
        self.assertEqual(first["dullegilid"], "dulle_18")
        self.assertEqual(first["dullegilsections"], "성심원")
        self.assertEqual(first["dullegilgpx"], "http://www.forest.go.kr/images/data/down/trail/1070_gpx.zip")
        self.assertEqual(sum(1 for row in page.items if row["dullegilgpx"].strip()), KFS_ROWS_WITH_GPX)

    def test_result_code_must_be_00(self):
        body = kfs_page_body(real_kfs_rows()[:1], 1, 100, 1, code="03")
        with self.assertRaises(CallFailed) as caught:
            kfs.decode_page(body)
        self.assertEqual(caught.exception.result_code, "03")

    def test_gateway_error_xml(self):
        with self.assertRaises(CallFailed) as caught:
            kfs.decode_page(hand_bytes("api_gateway_error.xml"))
        self.assertEqual(caught.exception.result_code, "30")

    def test_unsafe_result_code_is_not_echoed(self):
        body = kfs_page_body([], 1, 100, 0, code=FAKE_KEY)
        with self.assertRaises(CallFailed) as caught:
            kfs.decode_page(body)
        self.assertNotIn(FAKE_KEY, caught.exception.describe())
        self.assertEqual(caught.exception.result_code, "?")

    def test_refuses_doctype_nul_and_broken_xml(self):
        real = real_bytes("kfs_course_list_p1.xml")
        bodies = (
            real.replace(b"<response>", b'<!DOCTYPE r [<!ENTITY x "y">]><response>', 1),
            real.replace(b"<response>", b"<response>\x00", 1),
            real[: len(real) // 2],
            b"<html>gateway</html>",
            b"",
        )
        for body in bodies:
            with self.assertRaises(CallFailed, msg=body[:40]):
                kfs.decode_page(body)

    def test_bad_total_count(self):
        body = kfs_page_body([], 1, 100, 0).replace(b"<totalCount>0</totalCount>", b"<totalCount>x</totalCount>")
        with self.assertRaises(CallFailed):
            kfs.decode_page(body)


class FetchAllTest(unittest.TestCase):
    def test_one_page_is_enough_when_total_reached(self):
        api, transport = client(RawResponse(200, real_bytes("kfs_course_list_p1.xml")))
        rows = kfs.fetch_all(api)
        self.assertEqual(len(rows), KFS_ROWS)
        self.assertEqual(len(transport.urls), 1)
        url = transport.urls[0]
        self.assertTrue(url.startswith(config.KFS_COURSE_LIST + "?pageNo=1&numOfRows=100&serviceKey="), url)

    def test_pages_until_total_count(self):
        rows = real_kfs_rows()
        api, transport = client(
            RawResponse(200, kfs_page_body(rows[:10], 1, 10, KFS_ROWS)),
            RawResponse(200, kfs_page_body(rows[10:20], 2, 10, KFS_ROWS)),
            RawResponse(200, kfs_page_body(rows[20:], 3, 10, KFS_ROWS)),
        )
        self.assertEqual(kfs.fetch_all(api, page_size=10), rows)
        self.assertEqual(len(transport.urls), 3)

    def test_short_list_fails(self):
        rows = real_kfs_rows()
        api, _ = client(
            RawResponse(200, kfs_page_body(rows[:10], 1, 10, KFS_ROWS)),
            RawResponse(200, kfs_page_body([], 2, 10, KFS_ROWS)),
        )
        with self.assertRaises(CallFailed) as caught:
            kfs.fetch_all(api, page_size=10)
        self.assertIn("incomplete", caught.exception.reason)

    def test_too_many_pages(self):
        rows = real_kfs_rows()
        api, _ = client(*[RawResponse(200, kfs_page_body(rows[:1], p, 1, 999)) for p in (1, 2)])
        with self.assertRaises(CallFailed):
            kfs.fetch_all(api, page_size=1, max_pages=2)


class ParseCourseTest(unittest.TestCase):
    def test_first_row_maps_to_the_contract(self):
        course = kfs.parse_course(ROWS["dulle_18"])
        self.assertEqual(course.id, "kfs-dulle_18")
        self.assertEqual(course.source, "kfs")
        self.assertEqual(course.name, "지리산둘레길 성심원–운리")
        self.assertEqual(course.route_id, "kfs-r-jirisan")
        self.assertEqual((course.seq, course.level, course.loop, course.reservation), (None, None, False, False))
        self.assertEqual((course.region, course.distance_km, course.duration_min), ("경남 산청군", 13.4, 300))
        self.assertEqual(course.gpx_url, "https://www.forest.go.kr/images/data/down/trail/1070_gpx.zip")
        self.assertEqual((course.modified, course.updated), ("", None))
        self.assertTrue(course.summary.startswith("경상남도 산청군 읍내리 성심원과"))
        self.assertTrue(course.description.startswith("이 구간은 웅석봉 턱밑인"))
        self.assertEqual(course.via, "성심원 – 아침재 – 웅석봉하부헬기장 – 점촌마을 – 탑동마을 – 운리마을")
        self.assertEqual(course.source_url, "https://www.data.go.kr/data/15158968/openapi.do")
        self.assertEqual((course.tour_info, course.traveler_info), ("", ""))

    def test_every_real_row_parses(self):
        courses = [kfs.parse_course(row) for row in real_kfs_rows()]
        self.assertEqual(len({c.id for c in courses}), KFS_ROWS)
        self.assertEqual({c.id for c in courses if c.gpx_url is None}, {"kfs-" + i for i in NO_GPX})
        for course in courses:
            self.assertTrue(course.name.startswith("지리산둘레길 "), course.id)
            self.assertNotIn(None, (course.loop, course.reservation))

    def test_region_table(self):
        expected = {
            "dulle_1": "전북 남원시", "dulle_2": "경남 함양군", "dulle_3": "경남 함양군", "dulle_4": "경남 산청군",
            "dulle_5": None, "dulle_6": "경남 산청군", "dulle_7": None, "dulle_8": "경남 하동군",
            "dulle_9": "경남 하동군", "dulle_10": "경남 하동군", "dulle_11": "전남 구례군", "dulle_12": "전남 구례군",
            "dulle_13": "전남 구례군", "dulle_14": "전북 남원시", "dulle_15": "전북 남원시", "dulle_16": "전북 남원시",
            "dulle_17": "경남 산청군", "dulle_18": "경남 산청군", "dulle_19": "경남 하동군", "dulle_20": "경남 하동군",
            "dulle_21": "경남 하동군", "dulle_22": None, "dulle_23": "전남 구례군", "dulle_24": "전남 구례군",
            "dulle_25": None, "dulle_26": None,
        }
        self.assertEqual(set(expected), set(ROWS))
        actual = {key: kfs.parse_course(row).region for key, row in ROWS.items()}
        self.assertEqual(actual, expected)

    def test_duration_table(self):
        expected = {
            "dulle_1": 480, "dulle_2": 240, "dulle_3": 300, "dulle_4": None, "dulle_5": None, "dulle_6": 300,
            "dulle_7": 240, "dulle_8": 300, "dulle_9": 240, "dulle_10": 420, "dulle_11": 300, "dulle_12": 420,
            "dulle_13": None, "dulle_14": None, "dulle_15": 360, "dulle_16": 240, "dulle_17": 240, "dulle_18": 300,
            "dulle_19": 300, "dulle_20": 360, "dulle_21": 360, "dulle_22": 360, "dulle_23": 360, "dulle_24": 420,
            "dulle_25": 180, "dulle_26": 240,
        }
        actual = {key: kfs.parse_course(row).duration_min for key, row in ROWS.items()}
        self.assertEqual(actual, expected)

    def test_distance_empty_is_null(self):
        self.assertIsNone(kfs.parse_course(ROWS["dulle_13"]).distance_km)
        self.assertEqual(kfs.parse_course(ROWS["dulle_25"]).distance_km, 7.0)

    def test_blank_intro_is_empty_text(self):
        course = kfs.parse_course(ROWS["dulle_26"])
        self.assertEqual((course.summary, course.region), ("", None))

    def test_bad_rows_are_invalid(self):
        row = ROWS["dulle_18"]
        for bad in (dict(row, dullegilid="../x"), dict(row, dullegilid=""), dict(row, dullegilsections=" "),
                    {k: v for k, v in row.items() if k != "dullegilsectione"}, "not a row"):
            with self.assertRaises(RecordInvalid):
                kfs.parse_course(bad)


class ClosedTest(unittest.TestCase):
    def test_only_dulle_26_is_closed_in_the_real_list(self):
        closed = [row["dullegilid"] for row in real_kfs_rows() if kfs.is_closed(kfs.parse_course(row))]
        self.assertEqual(closed, ["dulle_26"])

    def test_closed_mark_in_any_text_field(self):
        course = kfs.parse_course(ROWS["dulle_18"])
        self.assertFalse(kfs.is_closed(course))
        for field in ("dullegilintro", "dullegildetailintro", "dullegilvia"):
            row = dict(ROWS["dulle_18"], **{field: "이 구간은 폐쇄되었습니다"})
            self.assertTrue(kfs.is_closed(kfs.parse_course(row)), field)


class TextRulesTest(unittest.TestCase):
    def test_duration_strings(self):
        cases = {"5": 300, "2~3": 180, "4~5": 300, " 5 ~ 6 ": 360, "2.5": 150, "3시간": 180, "2-3": 180,
                 "": None, " ": None, "약": None, "0": None, "-1": None, "nan": None, "1e9": None, None: None}
        for text, minutes in cases.items():
            self.assertEqual(kfs.parse_duration_min(text), minutes, repr(text))

    def test_distance_strings(self):
        cases = {"13.4": 13.4, "7": 7.0, "": None, "11.3.": None, "0": None, "inf": None, "-2": None, None: None}
        for text, km in cases.items():
            self.assertEqual(kfs.parse_distance_km(text), km, repr(text))

    def test_region_first_sentence_only(self):
        self.assertEqual(kfs.parse_region("전라북도 남원시 운봉읍"), "전북 남원시")
        self.assertEqual(kfs.parse_region("전북특별자치도 남원시에서 출발"), "전북 남원시")
        self.assertEqual(kfs.parse_region("경상북도 군위군 효령면"), "경북 군위군")
        self.assertIsNone(kfs.parse_region("송정에서 출발한다. 경상남도 하동군에 이른다."))
        self.assertIsNone(kfs.parse_region("산청군 읍내리"))
        self.assertIsNone(kfs.parse_region(""))


class GpxUrlTest(unittest.TestCase):
    def test_every_real_url_becomes_https(self):
        urls = [row["dullegilgpx"] for row in real_kfs_rows() if row["dullegilgpx"].strip()]
        self.assertEqual(len(urls), KFS_ROWS_WITH_GPX)
        for url in urls:
            checked = kfs.check_gpx_url(url)
            self.assertEqual(checked, "https://" + url[len("http://"):])

    def test_refuses_anything_else(self):
        good = "http://www.forest.go.kr/images/data/down/trail/1070_gpx.zip"
        self.assertIsNotNone(kfs.check_gpx_url(good))
        for url in (
            "", " ", None, 5,
            "ftp://www.forest.go.kr/images/data/down/trail/1070_gpx.zip",
            "http://evil.example/images/data/down/trail/1070_gpx.zip",
            "http://www.forest.go.kr.evil.example/images/data/down/trail/1070_gpx.zip",
            "http://user@www.forest.go.kr/images/data/down/trail/1070_gpx.zip",
            "http://www.forest.go.kr:8080/images/data/down/trail/1070_gpx.zip",
            "http://www.forest.go.kr/images/data/down/trail/1070_gpx.zip?x=1",
            "http://www.forest.go.kr/images/data/down/trail/1070_gpx.zip#x",
            "http://www.forest.go.kr/images/data/down/trail/1071_shp.zip",
            "http://www.forest.go.kr/images/data/down/trail/../1070_gpx.zip",
            "http://www.forest.go.kr/images/data/down/trail/1070_gpx.zip\n",
            "http://www.forest.go.kr/other/1070_gpx.zip",
        ):
            self.assertIsNone(kfs.check_gpx_url(url), repr(url))


class ReadLineTest(unittest.TestCase):
    def test_real_zips(self):
        read = {n: kfs.read_line(real_bytes(f"kfs_gpx_{n}.zip")) for n in ("1070", "1210", "1220")}
        # 1070: three tracks; the first (4.0 km) is a side piece, the next two
        # join end to start (9 m apart) into the 성심원–운리 course.
        self.assertEqual((read["1070"].tracks, read["1070"].used), (3, 2))
        self.assertAlmostEqual(read["1070"].line.line_km, 12.43, delta=0.05)
        self.assertEqual(read["1070"].line.end, (35.31558, 127.90023))
        # 1210: a 3-point stub after the real track is not joined (3.5 km jump).
        self.assertEqual((read["1210"].tracks, read["1210"].used), (2, 1))
        self.assertAlmostEqual(read["1210"].line.line_km, 6.78, delta=0.05)
        self.assertEqual((read["1220"].tracks, read["1220"].used), (1, 1))
        self.assertAlmostEqual(read["1220"].line.line_km, 11.64, delta=0.05)
        for result in read.values():
            self.assertLessEqual(result.line.point_count, 300)

    def test_not_a_zip(self):
        from collector.gpx import GpxError

        with self.assertRaises(GpxError):
            kfs.read_line(real_bytes("dnb_gpx_short.gpx"))


class RouteTest(unittest.TestCase):
    def test_single_route(self):
        self.assertEqual(kfs.ROUTE.to_json(), {"id": "kfs-r-jirisan", "source": "kfs", "name": "지리산둘레길", "summary": ""})


if __name__ == "__main__":
    unittest.main()
