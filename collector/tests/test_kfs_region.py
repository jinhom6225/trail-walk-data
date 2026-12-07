"""kfs 시군 for rows whose first intro sentence names no "○○도 ○○군/시"
(QA 2026-12-07: dulle_5, 7, 22, 25 had an empty region). The gap is filled
from the row's own text, read against what the other rows of the same list
say ("구례군" -> 전남, "시천면" -> 산청군); nothing is guessed."""

import dataclasses
import unittest

from collector import kfs
from collector.tests.support import real_kfs_rows

COURSES = [kfs.parse_course(row) for row in real_kfs_rows()]


def by_id(courses):
    return {course.id.removeprefix("kfs-"): course for course in courses}


def with_texts(course, summary, description=""):
    return dataclasses.replace(course, region=None, summary=summary, description=description)


class FillRegionsRealTest(unittest.TestCase):
    def test_region_table_after_filling(self):
        expected = {
            "dulle_1": "전북 남원시", "dulle_2": "경남 함양군", "dulle_3": "경남 함양군", "dulle_4": "경남 산청군",
            "dulle_5": None, "dulle_6": "경남 산청군", "dulle_7": "경남 산청군", "dulle_8": "경남 하동군",
            "dulle_9": "경남 하동군", "dulle_10": "경남 하동군", "dulle_11": "전남 구례군", "dulle_12": "전남 구례군",
            "dulle_13": "전남 구례군", "dulle_14": "전북 남원시", "dulle_15": "전북 남원시", "dulle_16": "전북 남원시",
            "dulle_17": "경남 산청군", "dulle_18": "경남 산청군", "dulle_19": "경남 하동군", "dulle_20": "경남 하동군",
            "dulle_21": "경남 하동군", "dulle_22": "전남 구례군", "dulle_23": "전남 구례군", "dulle_24": "전남 구례군",
            "dulle_25": "경남 하동군", "dulle_26": None,
        }
        filled = by_id(kfs.fill_regions(COURSES))
        self.assertEqual({key: course.region for key, course in filled.items()}, expected)

    def test_only_the_region_changes_and_input_is_kept(self):
        before = list(COURSES)
        filled = kfs.fill_regions(COURSES)
        self.assertEqual(COURSES, before)
        self.assertEqual([c.id for c in filled], [c.id for c in COURSES])
        for old, new in zip(COURSES, filled):
            self.assertEqual(dataclasses.replace(new, region=old.region), old)

    def test_a_region_read_from_the_first_sentence_is_never_replaced(self):
        filled = by_id(kfs.fill_regions(COURSES))
        for course in COURSES:
            if course.region is not None:
                self.assertEqual(filled[course.id.removeprefix("kfs-")].region, course.region, course.id)


class FillRegionsRuleTest(unittest.TestCase):
    def setUp(self):
        self.base = by_id(COURSES)["dulle_18"]  # "경상남도 산청군 …" (teaches 산청군 -> 경남)
        self.other = dataclasses.replace(by_id(COURSES)["dulle_6"])  # "산청군 단성면 … 산청군 시천면 …"

    def fill_one(self, summary, description="", *teachers):
        target = dataclasses.replace(with_texts(self.base, summary, description), id="kfs-x")
        return kfs.fill_regions([*teachers, target])[-1].region

    def test_bare_county_known_from_other_rows(self):
        self.assertEqual(self.fill_one("산청군 금서면을 걷는 길", "", self.base), "경남 산청군")

    def test_unknown_county_is_not_guessed(self):
        self.assertIsNone(self.fill_one("영동군 황간면을 걷는 길", "", self.base))

    def test_town_known_from_other_rows(self):
        self.assertEqual(self.fill_one("덕산에서", "이 구간은 시천면 사리를 지난다.", self.other), "경남 산청군")

    def test_seat_town_of_a_known_county(self):
        self.assertEqual(self.fill_one("산청읍에 와서 걷는다.", "", self.base), "경남 산청군")
        self.assertIsNone(self.fill_one("운봉읍에 와서 걷는다.", "", self.base))  # no 운봉군 known

    def test_first_mention_wins_and_intro_before_detail(self):
        teachers = (self.other, by_id(COURSES)["dulle_8"])  # 시천면 -> 산청군, 옥종면 -> 하동군
        self.assertEqual(self.fill_one("옥종면 위태에서 시천면까지", "", *teachers), "경남 하동군")
        self.assertEqual(self.fill_one("시작", "시천면 사리, 옥종면 위태", *teachers), "경남 산청군")
        self.assertEqual(self.fill_one("하동군 옥종면", "산청군 시천면", *teachers), "경남 하동군")

    def test_word_inside_another_word_is_not_a_place(self):
        self.assertIsNone(self.fill_one("대산청군청 앞", "", self.base))

    def test_county_named_under_two_provinces_takes_the_majority(self):
        # dulle_14 writes "전라북도 구례군" once; the rest say 전라남도.
        rows = by_id(COURSES)
        self.assertEqual(rows["dulle_14"].summary.count("전라북도 구례군"), 1)
        self.assertEqual(by_id(kfs.fill_regions(COURSES))["dulle_22"].region, "전남 구례군")

    def test_tie_between_provinces_is_unknown(self):
        a = with_texts(self.base, "경상남도 고성군 하일면")
        b = dataclasses.replace(with_texts(self.base, "강원도 고성군 토성면"), id="kfs-b")
        self.assertIsNone(self.fill_one("고성군을 걷는다", "", a, b))

    def test_no_text_stays_none(self):
        self.assertIsNone(self.fill_one("", "", self.base))


if __name__ == "__main__":
    unittest.main()
