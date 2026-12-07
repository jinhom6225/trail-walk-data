"""kfs line direction (QA 2026-12-07): some 지리산둘레길 GPX lines run
against the course name "A–B" (dulle_22 송정–오미 starts at 오미, dulle_25
하동읍–서당 starts at 서당). The collector turns such a line around only when
the neighbouring courses clearly put the name's first place at the line's
last point, and the result never depends on how the lines came in."""

import json
import unittest
from typing import Dict

from collector import kfs, kfs_orient
from collector.geometry import Line, build_line, decode_polyline, haversine_m
from collector.tests.support import REAL, real_bytes, real_kfs_rows

COURSES = {course.id: course for course in map(kfs.parse_course, real_kfs_rows())}
# 서당 is where dulle_25's real GPX line starts (적량면), on dulle_10's way.
SEODANG = (35.10166, 127.76002)
HADONG_EUP = (35.07126, 127.74728)


def real_ends() -> Dict[str, Line]:
    """Every real kfs line as a straight 2-point line between its real ends."""
    ends = json.loads((REAL / "kfs_line_ends.json").read_text(encoding="utf-8"))
    return {course_id: build_line([tuple(a), tuple(b)]) for course_id, (a, b) in ends.items()}


def dulle_10_line() -> Line:
    """삼화실 -> 서당마을 -> 대축 (real ends, 서당 vertex beside dulle_25's start)."""
    return build_line([(35.11907, 127.77042), (35.1010, 127.7595), (35.12, 127.73), (35.14483, 127.70319)])


def real_1210() -> Line:
    return kfs.read_line(real_bytes("kfs_gpx_1210.zip")).line


def orient(lines: Dict[str, Line]) -> kfs_orient.Oriented:
    return kfs_orient.orient_lines(list(COURSES.values()), lines)


class ReverseLineTest(unittest.TestCase):
    def test_reversed_line_runs_the_other_way(self):
        line = kfs.read_line(real_bytes("kfs_gpx_1070.zip")).line
        turned = kfs_orient.reverse_line(line)
        self.assertEqual(decode_polyline(turned.polyline), decode_polyline(line.polyline)[::-1])
        self.assertEqual((turned.start, turned.end), (line.end, line.start))
        self.assertEqual((turned.bbox, turned.line_km, turned.point_count), (line.bbox, line.line_km, line.point_count))
        self.assertNotEqual(turned.line_hash, line.line_hash)

    def test_reversing_twice_gives_the_same_line_on_real_files(self):
        for number in ("1070", "1210", "1220"):
            line = kfs.read_line(real_bytes(f"kfs_gpx_{number}.zip")).line
            self.assertEqual(kfs_orient.reverse_line(kfs_orient.reverse_line(line)), line, number)


class PlaceNamesTest(unittest.TestCase):
    def test_name_and_via_places(self):
        self.assertEqual(kfs_orient.place_names(COURSES["kfs-dulle_25"]), ("하동읍", "서당"))
        self.assertIn("서당마을", kfs_orient.via_places(COURSES["kfs-dulle_10"].via))
        self.assertIn("삼화실", kfs_orient.via_places(COURSES["kfs-dulle_10"].via))

    def test_a_name_that_cannot_be_split_has_no_places(self):
        import dataclasses
        odd = dataclasses.replace(COURSES["kfs-dulle_25"], name="지리산둘레길 하동–읍–서당")
        self.assertIsNone(kfs_orient.place_names(odd))


class RealChainTest(unittest.TestCase):
    def test_only_dulle_22_is_turned_among_the_real_lines(self):
        lines = real_ends()
        result = orient(lines)
        self.assertEqual(result.flipped, ("kfs-dulle_22",))
        turned = result.lines["kfs-dulle_22"]
        self.assertEqual(turned.start, lines["kfs-dulle_22"].end)
        # 송정 end of dulle_21 (가탄–송정) is where dulle_22 now starts.
        self.assertLess(haversine_m(turned.start, lines["kfs-dulle_21"].end), 100)
        for course_id, line in lines.items():
            if course_id != "kfs-dulle_22":
                self.assertIs(result.lines[course_id], line, course_id)

    def test_dulle_25_turns_by_the_via_of_dulle_10(self):
        lines = {**real_ends(), "kfs-dulle_10": dulle_10_line(), "kfs-dulle_25": real_1210()}
        self.assertLess(haversine_m(lines["kfs-dulle_25"].start, SEODANG), 50)  # the real file starts at 서당
        result = orient(lines)
        self.assertEqual(result.flipped, ("kfs-dulle_22", "kfs-dulle_25"))
        self.assertLess(haversine_m(result.lines["kfs-dulle_25"].start, HADONG_EUP), 50)

    def test_without_evidence_a_line_is_left_as_it_is(self):
        # dulle_10 as a straight line: 서당 is 2 km+ from it, so no vote.
        lines = {**real_ends(), "kfs-dulle_25": real_1210()}
        self.assertEqual(orient(lines).flipped, ("kfs-dulle_22",))
        alone = orient({"kfs-dulle_22": real_ends()["kfs-dulle_22"]})
        self.assertEqual(alone.flipped, ())


class StableTest(unittest.TestCase):
    def lines(self) -> Dict[str, Line]:
        return {**real_ends(), "kfs-dulle_10": dulle_10_line(), "kfs-dulle_25": real_1210()}

    def test_orienting_twice_changes_nothing(self):
        once = orient(self.lines())
        twice = orient(once.lines)
        self.assertEqual(twice.flipped, ())
        self.assertEqual(twice.lines, once.lines)

    def test_any_subset_already_reversed_gives_the_same_lines(self):
        baseline = orient(self.lines()).lines
        ids = sorted(self.lines())
        for step in (1, 2, 3, 5):
            for offset in range(step):
                mixed = {cid: kfs_orient.reverse_line(line) if index % step == offset else line
                         for index, (cid, line) in enumerate(sorted(self.lines().items()))}
                self.assertEqual(orient(mixed).lines, baseline, (step, offset))
        self.assertEqual(len(ids), 21)

    def test_input_is_not_mutated(self):
        lines = self.lines()
        before = dict(lines)
        orient(lines)
        self.assertEqual(lines, before)


class SyntheticChainTest(unittest.TestCase):
    """가촌–나촌–다촌–라촌 chain on a line of longitude, 5 km apart; places
    are written by their first letter here ("가" = 가촌)."""

    def course(self, cid: str, start: str, end: str, via: str = ""):
        import dataclasses
        name = f"지리산둘레길 {start}촌–{end}촌"
        return dataclasses.replace(COURSES["kfs-dulle_18"], id=cid, name=name, via=via)

    def setUp(self):
        self.points = {name: (35.0 + 0.045 * index, 127.5) for index, name in enumerate("가나다라")}
        self.courses = [self.course("kfs-a", "가", "나"), self.course("kfs-b", "나", "다"),
                        self.course("kfs-c", "다", "라")]

    def line(self, start: str, end: str) -> Line:
        return build_line([self.points[start], (self.points[start][0] + 0.02, 127.51), self.points[end]])

    def test_middle_course_reversed_is_turned(self):
        lines = {"kfs-a": self.line("가", "나"), "kfs-b": self.line("다", "나"), "kfs-c": self.line("다", "라")}
        result = kfs_orient.orient_lines(self.courses, lines)
        self.assertEqual(result.flipped, ("kfs-b",))
        self.assertEqual(result.lines["kfs-b"].start, self.points["나"])

    def test_end_courses_are_judged_by_one_neighbour(self):
        lines = {"kfs-a": self.line("나", "가"), "kfs-b": self.line("나", "다"), "kfs-c": self.line("라", "다")}
        self.assertEqual(kfs_orient.orient_lines(self.courses, lines).flipped, ("kfs-a", "kfs-c"))

    def test_conflicting_evidence_leaves_the_line(self):
        # 나 near the last point but 다 also near the last point: keep and flip votes -> no turn.
        lines = {"kfs-a": self.line("가", "나"), "kfs-b": self.line("다", "나"), "kfs-c": self.line("나", "라")}
        result = kfs_orient.orient_lines(self.courses, lines)
        self.assertNotIn("kfs-b", result.flipped)

    def test_both_ends_near_the_neighbour_is_no_evidence(self):
        short = build_line([self.points["나"], (self.points["나"][0] + 0.005, 127.5)])  # 0.55 km course
        courses = [self.course("kfs-a", "가", "나"), self.course("kfs-s", "다", "나")]
        lines = {"kfs-a": self.line("가", "나"), "kfs-s": short}
        self.assertEqual(kfs_orient.orient_lines(courses, lines).flipped, ())

    def test_far_neighbours_are_no_evidence(self):
        lines = {"kfs-a": self.line("가", "나"), "kfs-b": self.line("다", "나")}
        far = {"kfs-a": build_line([(36.0, 128.0), (36.05, 128.0)]), "kfs-b": lines["kfs-b"]}
        self.assertEqual(kfs_orient.orient_lines(self.courses, far).flipped, ())

    def test_courses_without_a_line_are_skipped(self):
        lines = {"kfs-b": self.line("다", "나")}
        self.assertEqual(kfs_orient.orient_lines(self.courses, lines).flipped, ())

    def test_loop_is_never_turned(self):
        loop = build_line([self.points["나"], (self.points["나"][0] + 0.02, 127.52), self.points["나"]])
        courses = [self.course("kfs-a", "가", "나"), self.course("kfs-l", "나", "나")]
        lines = {"kfs-a": self.line("가", "나"), "kfs-l": loop}
        self.assertEqual(kfs_orient.orient_lines(courses, lines).flipped, ())

    def test_a_place_named_nowhere_else_is_found_on_a_line_whose_via_passes_it(self):
        # kfs-x 마촌–나촌: 마촌 is no course's end, but kfs-v passes "마촌마을" mid-line.
        ma = (35.2, 127.6)
        courses = [self.course("kfs-a", "가", "나"), self.course("kfs-x", "마", "나"),
                   self.course("kfs-v", "바", "사", via="바촌 – 마촌마을 – 사촌")]
        lines = {"kfs-a": self.line("가", "나"),
                 "kfs-x": build_line([self.points["나"], (35.1, 127.55), ma]),
                 "kfs-v": build_line([(35.2, 127.7), (ma[0] + 0.001, ma[1]), (35.3, 127.6)])}
        result = kfs_orient.orient_lines(courses, lines)
        self.assertEqual(result.flipped, ("kfs-x",))
        self.assertEqual(result.lines["kfs-x"].start, ma)
        # 마 alone (나 named nowhere else) is enough too.
        alone = kfs_orient.orient_lines(courses[1:], {k: v for k, v in lines.items() if k != "kfs-a"})
        self.assertEqual(alone.flipped, ("kfs-x",))

    def test_a_name_match_wins_over_a_via_mention(self):
        # 나 is kfs-a's end (at kfs-x's first point); a via mention of 나 on a line
        # beside kfs-x's last point must not outvote it.
        ma = (35.2, 127.6)
        courses = [self.course("kfs-a", "가", "나"), self.course("kfs-x", "나", "마"),
                   self.course("kfs-v", "바", "사", via="바촌 – 나촌나루 – 사촌")]
        lines = {"kfs-a": self.line("가", "나"),
                 "kfs-x": build_line([self.points["나"], (35.1, 127.55), ma]),
                 "kfs-v": build_line([(35.2, 127.7), (ma[0] + 0.001, ma[1]), (35.3, 127.6)])}
        self.assertEqual(kfs_orient.orient_lines(courses, lines).flipped, ())


if __name__ == "__main__":
    unittest.main()
