"""Whole runs with the kfs source on (A7) and the index split (A9, D31/D32):
`data/index.json` stays the 1.0 contract (dnb only), `data/index_v2.json`
carries dnb + kfs, and a kfs outage never rejects dnb."""

import dataclasses
import json
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from collector import config, kfs, output, sources
from collector.errors import CallFailed
from collector.http_client import RawResponse
from collector.tests.support import (
    FAKE_KEY,
    FIRST_RUN_UTC,
    KFS_TOTAL,
    KFS_WITH_GPX,
    SECOND_RUN_AT,
    KFS_CLOSED,
    FakeDurunubi,
    hand_bytes,
    kfs_page_body,
    real_kfs_rows,
    run_collect,
    snapshot,
    temp_repo,
)

CONTRACT_KEYS = [
    "id", "source", "name", "routeId", "seq", "region", "distanceKm", "durationMin", "level", "loop",
    "reservation", "start", "end", "bbox", "lineKm", "lineHash", "hasLine", "updated"]
DNB_DOC_KEYS = ["schemaVersion", "id", "generatedAt", "polyline", "pointCount", "lineKm",
                "summary", "description", "tourInfo", "travelerInfo", "sourceUrl"]
KFS_DOC_KEYS = ["schemaVersion", "id", "generatedAt", "polyline", "pointCount", "lineKm",
                "summary", "description", "tourInfo", "travelerInfo", "via", "sourceUrl"]
KFS_URL = "https://www.forest.go.kr/images/data/down/trail/1070_gpx.zip"
NO_GPX = {"kfs-dulle_13", "kfs-dulle_14", "kfs-dulle_4", "kfs-dulle_5"}


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def v1(repo):
    return read_json(repo / "data" / "index.json")


def v2(repo):
    return read_json(repo / "data" / "index_v2.json")


def kfs_items(index):
    return [item for item in index["items"] if item["source"] == "kfs"]


class IndexV1ContractTest(unittest.TestCase):
    def assert_v1_contract(self, index):
        self.assertEqual(list(index), ["schemaVersion", "generatedAt", "sources", "routes", "items"])
        self.assertEqual([s["id"] for s in index["sources"]], ["dnb"])
        self.assertTrue(all(route["source"] == "dnb" for route in index["routes"]))
        for item in index["items"]:
            self.assertEqual(item["source"], "dnb")
            self.assertTrue(item["id"].startswith("dnb-"))
            self.assertEqual(list(item), CONTRACT_KEYS)

    def test_index_json_is_identical_with_kfs_on_off_or_failing(self):
        texts = {}
        variants = {
            "on": (FakeDurunubi(), {}),
            "off": (FakeDurunubi(), {"kfs": False}),
            "api down": (FakeDurunubi(kfs_error=RawResponse(200, hand_bytes("api_gateway_error.xml"))), {}),
            "empty": (FakeDurunubi(kfs_rows=[]), {}),
        }
        for label, (server, switches) in variants.items():
            with temp_repo() as repo, mock.patch.dict(config.SOURCES, switches):
                result = run_collect(repo, server)
                self.assertEqual(result.code, 0, label + result.text)
                self.assert_v1_contract(v1(repo))
                texts[label] = (repo / "data" / "index.json").read_bytes()
        self.assertEqual(len(set(texts.values())), 1, list(texts))

    def test_v2_dnb_items_are_the_v1_items_plus_detail_hash(self):
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo).code, 0)
            old = v1(repo)
            new = v2(repo)
            dnb = [{k: v for k, v in item.items() if k != "detailHash"} for item in new["items"] if item["source"] == "dnb"]
            self.assertEqual(dnb, old["items"])
            self.assertEqual(new["routes"][: len(old["routes"])], old["routes"])
            self.assertEqual(new["sources"][0], old["sources"][0])


class IndexV2Test(unittest.TestCase):
    def test_first_run_with_kfs(self):
        with temp_repo() as repo:
            result = run_collect(repo)
            self.assertEqual(result.code, 0, result.text)
            index = v2(repo)
            self.assertEqual(list(index), ["schemaVersion", "generatedAt", "sources", "routes", "items"])
            self.assertEqual((index["schemaVersion"], index["generatedAt"]), (1, FIRST_RUN_UTC))
            self.assertEqual(index["sources"][1], {"id": "kfs", "name": "산림청 숲서비스 및 둘레길 정보",
                                                   "count": KFS_TOTAL, "fetchedAt": FIRST_RUN_UTC})
            self.assertEqual(index["routes"][-1], {"id": "kfs-r-jirisan", "source": "kfs", "name": "지리산둘레길", "summary": ""})
            self.assertEqual(len(index["items"]), 174 + KFS_TOTAL)
            for item in index["items"]:
                self.assertEqual(list(item), CONTRACT_KEYS + ["detailHash"])
            items = {item["id"]: item for item in kfs_items(index)}
            self.assertEqual(len(items), KFS_TOTAL)
            self.assertEqual({cid for cid, item in items.items() if not item["hasLine"]}, NO_GPX)
            first = items["kfs-dulle_18"]
            self.assertEqual(
                {k: first[k] for k in ("name", "routeId", "seq", "region", "distanceKm", "durationMin", "level",
                                       "loop", "reservation", "hasLine", "updated")},
                {"name": "지리산둘레길 성심원–운리", "routeId": "kfs-r-jirisan", "seq": None, "region": "경남 산청군",
                 "distanceKm": 13.4, "durationMin": 300, "level": None, "loop": False, "reservation": False,
                 "hasLine": True, "updated": None})
            self.assertAlmostEqual(first["lineKm"], 12.43, delta=0.05)
            self.assertEqual(first["end"], [35.31558, 127.90023])

    def test_course_files_for_kfs_with_and_without_line(self):
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo).code, 0)
            items = {item["id"]: item for item in v2(repo)["items"]}
            courses = repo / "data" / "courses"
            with_line = read_json(courses / "kfs-dulle_18.json")
            self.assertEqual(list(with_line), KFS_DOC_KEYS)
            self.assertEqual(with_line["sourceUrl"], "https://www.data.go.kr/data/15158968/openapi.do")
            self.assertEqual(output.line_hash(with_line["polyline"]), items["kfs-dulle_18"]["lineHash"])
            self.assertTrue(with_line["via"].startswith("성심원 – 아침재"))
            no_line = read_json(courses / "kfs-dulle_13.json")
            self.assertEqual(list(no_line), KFS_DOC_KEYS)
            self.assertEqual((no_line["polyline"], no_line["pointCount"], no_line["lineKm"]), (None, None, None))
            self.assertTrue(no_line["summary"].startswith("전라남도 구례군 산동면"))
            item = items["kfs-dulle_13"]
            self.assertEqual([item[k] for k in ("start", "end", "bbox", "lineKm", "lineHash", "hasLine")],
                             [None, None, None, None, None, False])
            for cid, item in items.items():
                self.assertEqual(item["detailHash"], output.detail_hash(read_json(courses / f"{cid}.json")), cid)
            self.assertEqual(list(read_json(courses / "dnb-T_CRS_MNG0000005116.json")), DNB_DOC_KEYS)

    def test_kfs_gpx_requests_are_https_without_key_or_query(self):
        with temp_repo() as repo:
            result = run_collect(repo)
            forest = [url for url in result.transport.calls if "forest.go.kr" in url]
            self.assertEqual(len(forest), KFS_WITH_GPX)
            for url in forest:
                parts = urllib.parse.urlsplit(url)
                self.assertEqual((parts.scheme, parts.netloc, parts.query), ("https", "www.forest.go.kr", ""))
                self.assertNotIn("serviceKey", url)
            kfs_api = [url for url in result.transport.calls if "/1400000/" in url]
            self.assertEqual(len(kfs_api), 1)
            state = read_json(repo / "state" / "gpx.json")
            self.assertEqual(state["kfs-dulle_18"]["url"], KFS_URL)
            self.assertEqual(state["kfs-dulle_18"]["modified"], "")
            self.assertEqual(sum(1 for cid in state if cid.startswith("kfs-")), KFS_WITH_GPX)
            self.assertIn("info: gpx kfs-dulle_18: tracks=3 used=2", result.out)
            self.assertIn("sourceKm=13.4", result.out)

    def test_second_run_downloads_nothing_and_keeps_files(self):
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo).code, 0)
            before = snapshot(repo)
            result = run_collect(repo, now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertEqual(result.transport.hosts().count("www.forest.go.kr"), 0)
            after = snapshot(repo)
            self.assertEqual(sorted(n for n in after if after[n] != before.get(n)),
                             ["data/index.json", "data/index_v2.json"])
            self.assertIn("(no course changes)", result.commit_message)

    def test_kfs_text_change_is_an_info_update(self):
        rows = real_kfs_rows()
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo, FakeDurunubi(kfs_rows=rows)).code, 0)
            changed = [dict(rows[0], dullegildetailintro="바뀐 소개")] + rows[1:]
            result = run_collect(repo, FakeDurunubi(kfs_rows=changed), now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertIn("~1 info", result.commit_message)
            self.assertIn("info: 지리산둘레길 성심원–운리 (kfs-dulle_18)", result.commit_message)
            self.assertEqual(result.transport.hosts().count("www.forest.go.kr"), 0)

    def test_first_v2_run_on_a_v1_repo_reuses_dnb_lines(self):
        with temp_repo() as repo:
            with mock.patch.dict(config.SOURCES, {"kfs": False}):
                self.assertEqual(run_collect(repo).code, 0)
            (repo / "data" / "index_v2.json").unlink()  # the repo as it is today
            result = run_collect(repo, now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertEqual(result.transport.hosts().count("www.durunubi.kr"), 0)
            self.assertEqual(result.transport.hosts().count("www.forest.go.kr"), KFS_WITH_GPX)
            self.assertIn(f"(+{KFS_TOTAL} new, ~0 line, ~0 info, -0 removed)", result.commit_message)


class KfsFailureTest(unittest.TestCase):
    def first_run(self, repo):
        self.assertEqual(run_collect(repo).code, 0)
        return snapshot(repo), v2(repo)

    def assert_kfs_kept(self, repo, before, old_index, result):
        self.assertEqual(result.code, 0, result.text)
        after = snapshot(repo)
        kept = {n: b for n, b in before.items() if n.startswith("data/courses/kfs-")}
        self.assertEqual({n: after.get(n) for n in kept}, kept)
        new_index = v2(repo)
        self.assertEqual(kfs_items(new_index), kfs_items(old_index))
        self.assertEqual(new_index["sources"][1], old_index["sources"][1])
        self.assertEqual(new_index["routes"][-1]["id"], "kfs-r-jirisan")
        old_state, new_state = json.loads(before["state/gpx.json"]), read_json(repo / "state" / "gpx.json")
        self.assertEqual({k: v for k, v in new_state.items() if k.startswith("kfs-")},
                         {k: v for k, v in old_state.items() if k.startswith("kfs-")})
        self.assertIn("(no course changes)", result.commit_message)
        self.assertIn("skipped: kfs (", result.commit_message)
        self.assertIn("⚠️", result.notice)
        self.assertIn("kfs", result.notice)
        self.assertIn("이전 자료 유지", result.notice)
        self.assertEqual(result.transport.hosts().count("www.forest.go.kr"), 0)

    def test_kfs_api_failure_keeps_previous_kfs_data(self):
        with temp_repo() as repo:
            before, old_index = self.first_run(repo)
            server = FakeDurunubi(kfs_error=RawResponse(500, b""))
            result = run_collect(repo, server, now=SECOND_RUN_AT)
            self.assert_kfs_kept(repo, before, old_index, result)
            self.assertIn("warning: kfs", result.out)
            self.assertEqual(len(v1(repo)["items"]), 174)

    def test_kfs_drop_over_20_percent_keeps_previous_kfs_data(self):
        with temp_repo() as repo:
            before, old_index = self.first_run(repo)
            # 25 published -> 19: over 20% (dulle_26, the last row, is closed anyway).
            result = run_collect(repo, FakeDurunubi(kfs_rows=real_kfs_rows()[:19]), now=SECOND_RUN_AT)
            self.assert_kfs_kept(repo, before, old_index, result)
            self.assertIn("25 -> 19", result.notice)

    def test_kfs_drop_within_20_percent_is_accepted(self):
        with temp_repo() as repo:
            self.first_run(repo)
            result = run_collect(repo, FakeDurunubi(kfs_rows=real_kfs_rows()[:21]), now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertEqual(len(kfs_items(v2(repo))), 21)
            self.assertIn("-4 removed", result.commit_message)
            self.assertEqual(len(list((repo / "data" / "courses").glob("kfs-*.json"))), 21)

    def test_kfs_mostly_invalid_keeps_previous_kfs_data(self):
        rows = [dict(row, dullegilid="bad id!") for row in real_kfs_rows()]
        with temp_repo() as repo:
            before, old_index = self.first_run(repo)
            result = run_collect(repo, FakeDurunubi(kfs_rows=rows), now=SECOND_RUN_AT)
            self.assert_kfs_kept(repo, before, old_index, result)

    def test_kfs_failure_on_the_first_run(self):
        with temp_repo() as repo:
            result = run_collect(repo, FakeDurunubi(kfs_error=RawResponse(200, hand_bytes("api_gateway_error.xml"))))
            self.assertEqual(result.code, 0, result.text)
            index = v2(repo)
            self.assertEqual([s["id"] for s in index["sources"]], ["dnb"])
            self.assertEqual(kfs_items(index), [])
            self.assertIn("⚠️", result.notice)
            self.assertEqual(len(v1(repo)["items"]), 174)

    def test_kfs_gpx_failure_or_broken_zip_means_no_line(self):
        for outcome in (RawResponse(500, b""), RawResponse(200, b"PK\x03\x04 broken"),
                        RawResponse(200, hand_bytes("gpx_doctype.gpx")), RawResponse(302, b"")):
            with temp_repo() as repo:
                result = run_collect(repo, FakeDurunubi(kfs_gpx={KFS_URL: outcome}))
                self.assertEqual(result.code, 0, result.text)
                item = next(i for i in v2(repo)["items"] if i["id"] == "kfs-dulle_18")
                self.assertEqual((item["hasLine"], item["start"]), (False, None))
                doc = read_json(repo / "data" / "courses" / "kfs-dulle_18.json")
                self.assertIsNone(doc["polyline"])
                # Recorded as failed (no file hash) so it is tried last next run.
                entry = read_json(repo / "state" / "gpx.json")["kfs-dulle_18"]
                self.assertEqual((entry["last"], entry["sha256"]), ("failed", ""))
                self.assertIn("warning: gpx kfs-dulle_18", result.out)

    def test_kfs_result_code_with_the_key_never_leaks(self):
        body = kfs_page_body([], 1, 100, 0, code=FAKE_KEY)
        with temp_repo() as repo:
            result = run_collect(repo, FakeDurunubi(kfs_error=RawResponse(200, body)))
            self.assertEqual(result.code, 0, result.text)
            for leak in (FAKE_KEY, urllib.parse.quote_plus(FAKE_KEY), "serviceKey="):
                self.assertNotIn(leak, result.text)
                for data in snapshot(repo).values():
                    self.assertNotIn(leak, data.decode("utf-8"))


def with_kfs_budget(seconds):
    """Patch the kfs GPX time budget (seconds of the fake clock)."""
    patched = dataclasses.replace(sources.REGISTRY["kfs"], gpx_budget_seconds=seconds)
    return mock.patch.dict(sources.REGISTRY, {"kfs": patched})


class ClosedCourseTest(unittest.TestCase):
    def test_closed_dulle_26_is_left_out_and_reported(self):
        with temp_repo() as repo:
            result = run_collect(repo)
            self.assertEqual(result.code, 0, result.text)
            ids = {item["id"] for item in v2(repo)["items"]}
            self.assertNotIn("kfs-dulle_26", ids)
            self.assertEqual(len(kfs_items(v2(repo))), KFS_TOTAL)
            self.assertEqual(v2(repo)["sources"][1]["count"], KFS_TOTAL)
            self.assertFalse((repo / "data" / "courses" / "kfs-dulle_26.json").exists())
            self.assertNotIn("kfs-dulle_26", read_json(repo / "state" / "gpx.json"))
            self.assertNotIn("1220_gpx.zip", " ".join(result.transport.calls))
            self.assertIn("closed=" + ",".join(KFS_CLOSED), result.out)
            self.assertIn("폐쇄로 제외 kfs-dulle_26", result.notice)
            self.assertIn("closed: kfs-dulle_26", result.commit_message)

    def test_closed_courses_do_not_count_for_the_20_percent_rule(self):
        rows = real_kfs_rows()
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo, FakeDurunubi(kfs_rows=rows)).code, 0)
            # 4 more sections say 폐쇄 (5/26 rows closed, under the closed cap):
            # 21 of 25 published is accepted because closed rows are not lost.
            closing = [dict(row, dullegilvia=row["dullegilvia"] + " (폐쇄)") if i < 4 else row for i, row in enumerate(rows)]
            result = run_collect(repo, FakeDurunubi(kfs_rows=closing), now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertNotIn("⚠️", result.notice)
            self.assertEqual(len(kfs_items(v2(repo))), KFS_TOTAL - 4)
            self.assertIn("-4 removed", result.commit_message)

    def test_previously_published_course_that_closes_is_removed(self):
        with temp_repo() as repo:
            with mock.patch.object(kfs, "is_closed", return_value=False):
                self.assertEqual(run_collect(repo).code, 0)
            self.assertTrue((repo / "data" / "courses" / "kfs-dulle_26.json").exists())
            result = run_collect(repo, now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertFalse((repo / "data" / "courses" / "kfs-dulle_26.json").exists())
            self.assertIn("removed: 지리산둘레길 목아재–당재 (kfs-dulle_26)", result.commit_message)


class SourceOrderTest(unittest.TestCase):
    def test_required_dnb_always_runs_first(self):
        order = [s.id for s in sources.enabled_sources({"kfs": True, "dnb": True, "std": False})]
        self.assertEqual(order, ["dnb", "kfs"])
        self.assertEqual(sources.REGISTRY["kfs"].gpx_budget_seconds, config.KFS_GPX_BUDGET_SECONDS)
        self.assertIsNone(sources.REGISTRY["dnb"].gpx_budget_seconds)
        self.assertLessEqual(config.KFS_GPX_BUDGET_SECONDS, 600)


class GpxBudgetTest(unittest.TestCase):
    def test_hanging_forest_server_stops_at_the_budget_and_dnb_is_written(self):
        hang = CallFailed("gpx", "request failed (timeout)")
        server = FakeDurunubi(kfs_gpx={}, gpx_error=None)
        server.kfs_gpx = _Always(hang)
        with temp_repo() as repo, with_kfs_budget(20.0):
            result = run_collect(repo, server)
            self.assertEqual(result.code, 0, result.text)
            forest = result.transport.hosts().count("www.forest.go.kr")
            # Each hanging course costs 3 tries + 6 s backoff on the fake clock.
            self.assertGreater(forest, 0)
            self.assertLessEqual(forest, 4 * 3)
            self.assertEqual(len(v1(repo)["items"]), 174)
            self.assertEqual(result.transport.hosts().count("www.durunubi.kr"), 174)
            self.assertFalse(any(item["hasLine"] for item in kfs_items(v2(repo))))
            self.assertEqual(len(kfs_items(v2(repo))), KFS_TOTAL)
            self.assertIn("time budget", result.out)
            self.assertRegex(result.notice, r"GPX 시간 초과로 건너뜀 \d+")

    def test_skipped_courses_keep_their_previous_lines(self):
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo).code, 0)
            old_items = kfs_items(v2(repo))
            old_state = read_json(repo / "state" / "gpx.json")
            with with_kfs_budget(3.0):
                result = run_collect(repo, args=["--refresh-gpx"], now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            forest = result.transport.hosts().count("www.forest.go.kr")
            self.assertGreater(forest, 0)
            self.assertLess(forest, KFS_WITH_GPX)
            self.assertEqual(result.transport.hosts().count("www.durunubi.kr"), 174)
            self.assertEqual(kfs_items(v2(repo)), old_items)
            new_state = read_json(repo / "state" / "gpx.json")
            same = lambda st: {k: (v["url"], v["sha256"]) for k, v in st.items() if k.startswith("kfs-")}  # noqa: E731
            self.assertEqual(same(new_state), same(old_state))
            self.assertIn("skipped", {v["last"] for k, v in new_state.items() if k.startswith("kfs-")})
            self.assertIn("time budget used up; kept previous line", result.out)

    def test_budget_is_not_touched_by_a_normal_run(self):
        with temp_repo() as repo:
            result = run_collect(repo)
            self.assertEqual(result.transport.hosts().count("www.forest.go.kr"), KFS_WITH_GPX)
            self.assertNotIn("time budget", result.out)
            self.assertNotIn("시간 초과", result.notice)


class _Always(dict):
    """A `kfs_gpx` override that answers every URL with one outcome."""

    def __init__(self, outcome):
        super().__init__()
        self.outcome = outcome

    def __contains__(self, key):
        return True

    def __getitem__(self, key):
        return self.outcome


if __name__ == "__main__":
    unittest.main()
