"""Whole runs: kfs lines that run against the course name are turned around
(dulle_22, dulle_25), the count is in the summary line, and the turn is
stable — a second run or a --refresh-gpx run changes no line or file."""

import dataclasses
import io
import json
import re
import unittest
import zipfile
from typing import Dict, Sequence, Tuple
from unittest import mock

from collector import kfs, sources
from collector.geometry import haversine_m
from collector.http_client import RawResponse
from collector.tests.support import (
    REAL,
    SECOND_RUN_AT,
    FakeDurunubi,
    real_bytes,
    real_kfs_rows,
    run_collect,
    snapshot,
    temp_repo,
)

Point = Tuple[float, float]
SEODANG_VERTEX = (35.1010, 127.7595)
HADONG_EUP = (35.07126, 127.74728)


def gpx_of(points: Sequence[Point]) -> bytes:
    trkpts = "".join(f'<trkpt lat="{lat}" lon="{lon}"></trkpt>' for lat, lon in points)
    return ('<?xml version="1.0" encoding="UTF-8"?><gpx version="1.1" creator="test" '
            'xmlns="http://www.topografix.com/GPX/1/1"><trk><name>t</name><trkseg>'
            f"{trkpts}</trkseg></trk></gpx>").encode("utf-8")


def zip_of(gpx: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("a.gpx", gpx)
    return buffer.getvalue()


def chain_server() -> FakeDurunubi:
    """Every kfs GPX as a line between its real ends (dulle_22 as the real
    file has it, from 오미); dulle_10 passes 서당; dulle_25 is the real zip."""
    ends: Dict[str, list] = json.loads((REAL / "kfs_line_ends.json").read_text(encoding="utf-8"))
    overrides = {}
    for row in real_kfs_rows():
        course = kfs.parse_course(row)
        if course.gpx_url is None or course.id not in ends:
            continue
        start, end = (tuple(p) for p in ends[course.id])
        middle = ((start[0] + end[0]) / 2 + 0.002, (start[1] + end[1]) / 2)
        points = [start, middle, end]
        if course.id == "kfs-dulle_10":
            points = [start, SEODANG_VERTEX, (35.12, 127.73), end]
        if course.id == "kfs-dulle_25":
            overrides[course.gpx_url] = RawResponse(200, real_bytes("kfs_gpx_1210.zip"))
        else:
            overrides[course.gpx_url] = RawResponse(200, zip_of(gpx_of(points)))
    return FakeDurunubi(kfs_gpx=overrides)


def kfs_items(repo):
    index = json.loads((repo / "data" / "index_v2.json").read_text(encoding="utf-8"))
    return {item["id"]: item for item in index["items"] if item["source"] == "kfs"}


def flipped_count(out: str) -> int:
    match = re.search(r"^summary: .* lineFlipped=(\d+)$", out, re.M)
    assert match, out
    return int(match.group(1))


class OrientationRunTest(unittest.TestCase):
    def test_reversed_lines_are_turned_and_counted(self):
        with temp_repo() as repo:
            result = run_collect(repo, chain_server())
            self.assertEqual(result.code, 0, result.text)
            self.assertEqual(flipped_count(result.out), 2)
            items = kfs_items(repo)
            ends = json.loads((REAL / "kfs_line_ends.json").read_text(encoding="utf-8"))
            self.assertEqual(items["kfs-dulle_22"]["start"], ends["kfs-dulle_22"][1])  # 송정 first
            self.assertLess(haversine_m(tuple(items["kfs-dulle_25"]["start"]), HADONG_EUP), 50)
            self.assertEqual(items["kfs-dulle_21"]["start"], ends["kfs-dulle_21"][0])
            course = json.loads((repo / "data" / "courses" / "kfs-dulle_22.json").read_text(encoding="utf-8"))
            self.assertIsInstance(course["polyline"], str)

    def test_second_run_and_refresh_keep_the_turned_lines(self):
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo, chain_server()).code, 0)
            before = snapshot(repo / "data" / "courses")
            hashes = {cid: item["lineHash"] for cid, item in kfs_items(repo).items()}
            second = run_collect(repo, chain_server(), now=SECOND_RUN_AT)
            self.assertEqual(second.code, 0, second.text)
            self.assertEqual(flipped_count(second.out), 0)
            self.assertIn("lineChanged=0", second.out)
            refresh = run_collect(repo, chain_server(), args=["--refresh-gpx"], now=SECOND_RUN_AT)
            self.assertEqual(refresh.code, 0, refresh.text)
            self.assertIn("lineChanged=0", refresh.out)
            self.assertEqual(flipped_count(refresh.out), 2)  # read again from the files, turned again
            self.assertEqual(snapshot(repo / "data" / "courses"), before)
            self.assertEqual({cid: item["lineHash"] for cid, item in kfs_items(repo).items()}, hashes)

    def test_a_line_published_before_the_fix_is_turned_once(self):
        unturned = dataclasses.replace(sources.REGISTRY["kfs"], orient=None)
        with temp_repo() as repo:
            with mock.patch.dict(sources.REGISTRY, {"kfs": unturned}):
                self.assertEqual(run_collect(repo, chain_server()).code, 0)
            old = kfs_items(repo)["kfs-dulle_22"]
            # Same files, reused lines: the published lines are turned now.
            second = run_collect(repo, chain_server(), now=SECOND_RUN_AT)
            self.assertEqual(second.code, 0, second.text)
            self.assertEqual(second.transport.hosts().count("www.forest.go.kr"), 0)
            self.assertEqual(flipped_count(second.out), 2)
            self.assertIn("lineChanged=2", second.out)
            new = kfs_items(repo)["kfs-dulle_22"]
            self.assertEqual((new["start"], new["end"]), (old["end"], old["start"]))
            third = run_collect(repo, chain_server(), now=SECOND_RUN_AT)
            self.assertEqual(flipped_count(third.out), 0)
            self.assertIn("lineChanged=0", third.out)

    def test_regions_are_filled_in_a_run(self):
        with temp_repo() as repo:
            result = run_collect(repo)
            self.assertEqual(result.code, 0, result.text)
            items = kfs_items(repo)
            self.assertEqual(items["kfs-dulle_22"]["region"], "전남 구례군")
            self.assertEqual(items["kfs-dulle_25"]["region"], "경남 하동군")
            self.assertEqual(items["kfs-dulle_7"]["region"], "경남 산청군")
            self.assertIsNone(items["kfs-dulle_5"]["region"])
            self.assertIn("noRegion=1", result.out)
            self.assertIn("info: kfs-dulle_5: no 시군 in the source text; region null", result.out)


if __name__ == "__main__":
    unittest.main()
