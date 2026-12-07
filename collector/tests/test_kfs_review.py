"""Review fixes for the kfs source: failure isolation (HIGH 1), closed
courses (HIGH 2), weekly GPX re-check (MEDIUM 3), fetch order against
budget starvation (MEDIUM 4), zip compression (LOW 5) and an unreadable
index_v2.json (LOW 6)."""

import dataclasses
import io
import json
import unittest
import zipfile
from unittest import mock

from collector import kfs, refetch, sources
from collector.errors import CallFailed
from collector.gpx import GpxError, gpx_from_zip, parse_gpx
from collector.http_client import RawResponse
from collector.state import GpxEntry
from collector.tests.support import (
    KFS_TOTAL,
    KFS_WITH_GPX,
    SECOND_RUN_AT,
    FakeDurunubi,
    real_bytes,
    real_kfs_rows,
    run_collect,
    snapshot,
    temp_repo,
)

KFS_URL = "https://www.forest.go.kr/images/data/down/trail/1070_gpx.zip"
ROWS = {row["dullegilid"]: row for row in real_kfs_rows()}
DAY3_AT = "2026-11-10T04:10:00+09:00"
DAY8_AT = "2026-11-15T04:10:00+09:00"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def v2(repo):
    return read_json(repo / "data" / "index_v2.json")


def kfs_items(index):
    return [item for item in index["items"] if item["source"] == "kfs"]


def kfs_state(repo):
    return {k: v for k, v in read_json(repo / "state" / "gpx.json").items() if k.startswith("kfs-")}


def patch_kfs(**changes):
    patched = dataclasses.replace(sources.REGISTRY["kfs"], **changes)
    return mock.patch.dict(sources.REGISTRY, {"kfs": patched})


def real_gpx_member(number="1220") -> bytes:
    with zipfile.ZipFile(io.BytesIO(real_bytes(f"kfs_gpx_{number}.zip"))) as archive:
        return archive.read(next(n for n in archive.namelist() if n.lower().endswith(".gpx")))


def zip_of(gpx: bytes, compression=zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        archive.writestr("a.gpx", gpx)
    return buffer.getvalue()


def with_encoding(data: bytes, encoding: bytes) -> bytes:
    return data.replace(b'encoding="UTF-8"', b'encoding="' + encoding + b'"', 1)


class EncodingTest(unittest.TestCase):
    """HIGH 1: odd XML encodings become the module's own errors."""

    def test_kfs_list_in_other_encodings_is_a_call_failure(self):
        real = real_bytes("kfs_course_list_p1.xml")
        for encoding in (b"EUC-KR", b"x-unknown"):
            with self.assertRaises(CallFailed, msg=encoding):
                kfs.decode_page(with_encoding(real, encoding))

    def test_gpx_in_other_encodings_is_a_gpx_error(self):
        real = real_gpx_member()
        for encoding in (b"EUC-KR", b"x-unknown"):
            with self.assertRaises(GpxError, msg=encoding):
                parse_gpx(with_encoding(real, encoding))
            with self.assertRaises(GpxError, msg=encoding):
                kfs.read_line(zip_of(with_encoding(real, encoding)))


class IsolationTest(unittest.TestCase):
    """HIGH 1: nothing kfs does can stop data/index.json being written."""

    def first_run(self, repo):
        self.assertEqual(run_collect(repo).code, 0)
        return kfs_items(v2(repo))

    def assert_kept(self, repo, old_items, result):
        self.assertEqual(result.code, 0, result.text)
        self.assertEqual(len(read_json(repo / "data" / "index.json")["items"]), 174)
        self.assertEqual(kfs_items(v2(repo)), old_items)
        self.assertIn("⚠️ kfs 건너뜀", result.notice)

    def test_euc_kr_list_response_skips_kfs(self):
        body = with_encoding(real_bytes("kfs_course_list_p1.xml"), b"EUC-KR")
        with temp_repo() as repo:
            old = self.first_run(repo)
            result = run_collect(repo, FakeDurunubi(kfs_error=RawResponse(200, body)), now=SECOND_RUN_AT)
            self.assert_kept(repo, old, result)

    def test_unknown_gpx_encoding_means_no_line_for_that_course_only(self):
        bad = zip_of(with_encoding(real_gpx_member(), b"x-unknown"))
        with temp_repo() as repo:
            result = run_collect(repo, FakeDurunubi(kfs_gpx={KFS_URL: RawResponse(200, bad)}))
            self.assertEqual(result.code, 0, result.text)
            lines = {item["id"]: item["hasLine"] for item in kfs_items(v2(repo))}
            self.assertFalse(lines["kfs-dulle_18"])
            self.assertEqual(sum(lines.values()), KFS_WITH_GPX - 1)

    def test_unexpected_error_while_fetching_kfs(self):
        boom = RuntimeError("boom https://apis.data.go.kr/x?serviceKey=SECRET")
        with temp_repo() as repo:
            old = self.first_run(repo)
            with patch_kfs(fetch=mock.Mock(side_effect=boom)):
                result = run_collect(repo, now=SECOND_RUN_AT)
            self.assert_kept(repo, old, result)
            self.assertIn("unexpected error (RuntimeError)", result.notice)
            self.assertNotIn("boom", result.text)
            self.assertNotIn("SECRET", result.text)

    def test_unexpected_error_while_building_kfs_lines(self):
        boom = RuntimeError("boom")
        with temp_repo() as repo:
            old = self.first_run(repo)
            before = snapshot(repo)
            with patch_kfs(read_line=mock.Mock(side_effect=boom)):
                result = run_collect(repo, args=["--refresh-gpx"], now=SECOND_RUN_AT)
            self.assert_kept(repo, old, result)
            after = snapshot(repo)
            kfs_files = {n: b for n, b in before.items() if n.startswith("data/courses/kfs-")}
            self.assertEqual({n: after.get(n) for n in kfs_files}, kfs_files)
            self.assertNotIn("boom", result.text)

    def test_unexpected_error_in_dnb_still_stops_the_run(self):
        with temp_repo() as repo:
            dnb = dataclasses.replace(sources.REGISTRY["dnb"], fetch=mock.Mock(side_effect=RuntimeError("x")))
            with mock.patch.dict(sources.REGISTRY, {"dnb": dnb}):
                result = run_collect(repo)
            self.assertEqual(result.code, 4)
            self.assertEqual(snapshot(repo), {})


class ClosedRuleTest(unittest.TestCase):
    """HIGH 2: a narrow 폐쇄 rule and a 20% cap on closed rows."""

    def course(self, **fields):
        return kfs.parse_course(dict(ROWS["dulle_18"], **fields))

    def test_rule(self):
        self.assertTrue(kfs.is_closed(kfs.parse_course(ROWS["dulle_26"])))  # via "(2019년에 폐쇄)"
        self.assertTrue(kfs.is_closed(self.course(dullegilvia="A – B (폐쇄)")))
        self.assertTrue(kfs.is_closed(self.course(dullegilintro="이 구간은 2019년에 폐쇄되었습니다.")))
        self.assertTrue(kfs.is_closed(self.course(dullegildetailintro="소개. 이 길은 폐쇄됐다.")))
        for text in ("봄철 산불조심기간 일부 탐방로 폐쇄", "산불조심기간에는 이 구간이 폐쇄됩니다.",
                     "일부 구간 임시 폐쇄 중", "주차장 폐쇄", "폐쇄된 옛 철길을 지난다"):
            self.assertFalse(kfs.is_closed(self.course(dullegildetailintro=text)), text)

    def closing(self, count):
        rows = real_kfs_rows()
        return [dict(row, dullegilvia=row["dullegilvia"] + " (폐쇄)") if i < count else row for i, row in enumerate(rows)]

    def test_closed_over_20_percent_of_rows_skips_kfs(self):
        for count in (5, 26):  # with dulle_26: 6/26 = 23%, and every row
            with temp_repo() as repo:
                self.assertEqual(run_collect(repo).code, 0)
                old = kfs_items(v2(repo))
                result = run_collect(repo, FakeDurunubi(kfs_rows=self.closing(count)), now=SECOND_RUN_AT)
                self.assertEqual(result.code, 0, result.text)
                self.assertEqual(kfs_items(v2(repo)), old, count)
                self.assertIn("closed courses", result.notice)
                self.assertIn("⚠️ kfs 건너뜀", result.notice)

    def test_closed_within_20_percent_is_accepted(self):
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo).code, 0)
            result = run_collect(repo, FakeDurunubi(kfs_rows=self.closing(4)), now=SECOND_RUN_AT)  # 5/26
            self.assertEqual(result.code, 0, result.text)
            self.assertNotIn("⚠️", result.notice)
            self.assertEqual(len(kfs_items(v2(repo))), KFS_TOTAL - 4)


class WeeklyRecheckTest(unittest.TestCase):
    """MEDIUM 3: kfs has no change stamp, so its GPX is checked weekly."""

    def test_recheck_after_a_week_and_compare_sha(self):
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo).code, 0)
            first = kfs_state(repo)
            self.assertEqual(first["kfs-dulle_18"]["fetched"], "2026-11-06")
            self.assertEqual(first["kfs-dulle_18"]["last"], "ok")
            soon = run_collect(repo, now=DAY3_AT)
            self.assertEqual(soon.transport.hosts().count("www.forest.go.kr"), 0)
            week = run_collect(repo, now=DAY8_AT)
            self.assertEqual(week.code, 0, week.text)
            self.assertEqual(week.transport.hosts().count("www.forest.go.kr"), KFS_WITH_GPX)
            self.assertIn("(no course changes)", week.commit_message)
            state = kfs_state(repo)
            self.assertEqual(state["kfs-dulle_18"]["fetched"], "2026-11-14")
            self.assertEqual(state["kfs-dulle_18"]["sha256"], first["kfs-dulle_18"]["sha256"])

    def test_changed_zip_at_the_weekly_check_changes_the_line(self):
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo).code, 0)
            other = RawResponse(200, real_bytes("kfs_gpx_1210.zip"))
            result = run_collect(repo, FakeDurunubi(kfs_gpx={KFS_URL: other}), now=DAY8_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertIn("~1 line", result.commit_message)
            self.assertIn("line: 지리산둘레길 성심원–운리 (kfs-dulle_18)", result.commit_message)

    def test_dnb_state_entries_have_no_new_fields(self):
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo).code, 0)
            dnb = read_json(repo / "state" / "gpx.json")["dnb-T_CRS_MNG0000005116"]
            self.assertEqual(sorted(dnb), ["modified", "sha256", "url"])


class FetchOrderTest(unittest.TestCase):
    """MEDIUM 4: courses skipped last run go first, failures go last."""

    def test_priority(self):
        entry = GpxEntry("", "u", "abc", "2026-11-01", "ok")
        ranked = sorted(
            [("failed", dataclasses.replace(entry, last="failed")), ("old", entry),
             ("new", dataclasses.replace(entry, fetched="2026-11-05")), ("never", None),
             ("skipped", dataclasses.replace(entry, last="skipped"))],
            key=lambda pair: refetch.priority(pair[1]))
        self.assertEqual([name for name, _ in ranked], ["skipped", "never", "old", "new", "failed"])

    def test_skipped_courses_are_fetched_first_next_run(self):
        with temp_repo() as repo:
            with patch_kfs(gpx_budget_seconds=4.0):
                first = run_collect(repo)
                fetched_first = [u for u in first.transport.calls if "forest.go.kr" in u]
                self.assertLess(len(fetched_first), KFS_WITH_GPX)
                skipped = {cid for cid, e in kfs_state(repo).items() if e["last"] == "skipped"}
                self.assertTrue(skipped)
                second = run_collect(repo, now=SECOND_RUN_AT)
            fetched_second = [u for u in second.transport.calls if "forest.go.kr" in u]
            self.assertTrue(fetched_second)
            self.assertNotIn(fetched_second[0], fetched_first)
            self.assertTrue(set(fetched_second).isdisjoint(fetched_first))

    def test_failed_course_is_recorded_and_tried_last(self):
        with temp_repo() as repo:
            result = run_collect(repo, FakeDurunubi(kfs_gpx={KFS_URL: RawResponse(500, b"")}))
            self.assertEqual(result.code, 0, result.text)
            entry = kfs_state(repo)["kfs-dulle_18"]
            self.assertEqual((entry["last"], entry["sha256"]), ("failed", ""))
            again = run_collect(repo, now=DAY8_AT)
            forest = [u for u in again.transport.calls if "forest.go.kr" in u]
            self.assertEqual(forest[-1], KFS_URL)
            self.assertEqual(kfs_state(repo)["kfs-dulle_18"]["last"], "ok")


class ZipCompressionTest(unittest.TestCase):
    """LOW 5: only stored or deflated members are unpacked."""

    def test_bzip2_and_lzma_members_are_refused(self):
        gpx = real_gpx_member()
        for compression in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
            with self.assertRaises(GpxError):
                gpx_from_zip(zip_of(gpx, compression))
        self.assertEqual(gpx_from_zip(zip_of(gpx, zipfile.ZIP_STORED)), gpx)


class UnreadableV2Test(unittest.TestCase):
    """LOW 6: index_v2.json broken and kfs failing: kfs files and state stay."""

    def test_kfs_files_and_state_survive(self):
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo).code, 0)
            (repo / "data" / "index_v2.json").write_text("{", encoding="utf-8")
            before = snapshot(repo)
            old_state = kfs_state(repo)
            result = run_collect(repo, FakeDurunubi(kfs_error=RawResponse(500, b"")), now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertIn("data/index_v2.json unreadable", result.out)
            after = snapshot(repo)
            kfs_files = {n: b for n, b in before.items() if n.startswith("data/courses/kfs-")}
            self.assertEqual(len(kfs_files), KFS_TOTAL)
            self.assertEqual({n: after.get(n) for n in kfs_files}, kfs_files)
            self.assertEqual(kfs_state(repo), old_state)
            self.assertEqual(len(read_json(repo / "data" / "index.json")["items"]), 174)


if __name__ == "__main__":
    unittest.main()
