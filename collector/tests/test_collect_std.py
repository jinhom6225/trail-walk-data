"""Whole runs with the std source (A8) and its index_v2 share (A9 std half).

`data/index.json` stays dnb only; std goes to `data/index_v2.json` only.
Juso answers are hand-made (support.FakeJuso, see fixtures/hand/README.md).
"""

import copy
import json
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from collector import config, output
from collector.errors import CallFailed
from collector.http_client import RawResponse
from collector.tests.support import (
    FAKE_JUSO_COORD_KEY,
    FAKE_JUSO_SEARCH_KEY,
    FAKE_KEY,
    FIRST_RUN_UTC,
    JUSO_ENV,
    SECOND_RUN_AT,
    FakeDurunubi,
    FakeJuso,
    hand_bytes,
    real_std_rows,
    run_collect,
    snapshot,
    temp_repo,
)

KEYS_ENV = {config.KEY_ENV: FAKE_KEY, **JUSO_ENV}
CONTRACT_KEYS = [
    "id", "source", "name", "routeId", "seq", "region", "distanceKm", "durationMin", "level", "loop",
    "reservation", "start", "end", "bbox", "lineKm", "lineHash", "hasLine", "updated", "detailHash"]
STD_DOC_KEYS = ["schemaVersion", "id", "generatedAt", "polyline", "pointCount", "lineKm", "summary", "description",
                "tourInfo", "travelerInfo", "via", "agency", "phone", "sourceUrl"]
FIRST_ID = "std-8dc3f1b3449b"
STD_TOTAL = 100


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def v2(repo):
    return read_json(repo / "data" / "index_v2.json")


def std_items(index):
    return [item for item in index["items"] if item["source"] == "std"]


def juso_calls(result):
    return [url for url in result.transport.calls if "business.juso.go.kr" in url]


def std_files(repo):
    return {k: v for k, v in snapshot(repo / "data" / "courses").items() if k.startswith("std-")}


_std_on = mock.patch.dict(config.SOURCES, {"std": True})


def setUpModule():
    """std is off in this repository (A19); its code is tested switched on."""
    _std_on.start()


def tearDownModule():
    _std_on.stop()


class FirstRunTest(unittest.TestCase):
    def test_index_json_is_identical_with_std_on_off_or_failing(self):
        texts = {}
        variants = {
            "on": (FakeDurunubi(), {}, KEYS_ENV),
            "no keys": (FakeDurunubi(), {}, None),
            "off": (FakeDurunubi(), {"std": False}, KEYS_ENV),
            "api down": (FakeDurunubi(std_error=RawResponse(200, hand_bytes("api_gateway_error.xml"))), {}, KEYS_ENV),
            "juso down": (FakeDurunubi(juso=FakeJuso(error=CallFailed("juso", "request failed"))), {}, KEYS_ENV),
        }
        for label, (server, switches, env) in variants.items():
            with temp_repo() as repo, mock.patch.dict(config.SOURCES, switches):
                result = run_collect(repo, server, env=env)
                self.assertEqual(result.code, 0, label + result.text)
                index = read_json(repo / "data" / "index.json")
                self.assertTrue(all(item["source"] == "dnb" for item in index["items"]))
                texts[label] = (repo / "data" / "index.json").read_bytes()
        self.assertEqual(len(set(texts.values())), 1, list(texts))

    def test_first_run_with_keys(self):
        with temp_repo() as repo:
            result = run_collect(repo, env=KEYS_ENV)
            self.assertEqual(result.code, 0, result.text)
            index = v2(repo)
            self.assertEqual(index["sources"][2], {"id": "std", "name": "전국길관광정보표준데이터",
                                                   "count": STD_TOTAL, "fetchedAt": FIRST_RUN_UTC})
            self.assertFalse([route for route in index["routes"] if route["source"] == "std"])
            items = {item["id"]: item for item in std_items(index)}
            self.assertEqual(len(items), STD_TOTAL)
            for item in items.values():
                self.assertEqual(list(item), CONTRACT_KEYS)
                self.assertEqual([item[k] for k in ("routeId", "seq", "level", "loop", "reservation", "bbox",
                                                    "lineKm", "lineHash", "hasLine")],
                                 [None, None, None, False, False, None, None, None, False])
                lat, lon = item["start"]
                self.assertTrue(32 < lat < 40 and 123 < lon < 132)
                self.assertEqual([round(lat, 5), round(lon, 5)], item["start"])
            first = items[FIRST_ID]
            self.assertEqual(
                {k: first[k] for k in ("name", "region", "distanceKm", "durationMin", "updated")},
                {"name": "양천구 지역명소 탐방코스 9", "region": "서울 양천구", "distanceKm": 3.7, "durationMin": 120,
                 "updated": "2026-09-17"})
            self.assertIsNotNone(first["end"])
            doc = read_json(repo / "data" / "courses" / f"{FIRST_ID}.json")
            self.assertEqual(list(doc), STD_DOC_KEYS)
            self.assertEqual((doc["polyline"], doc["pointCount"], doc["lineKm"]), (None, None, None))
            self.assertEqual((doc["agency"], doc["phone"]), ("서울특별시 양천구청", "02-2620-3400"))
            self.assertEqual(doc["sourceUrl"], "https://www.data.go.kr/data/15017321/standard.do")
            self.assertEqual(first["detailHash"], output.detail_hash(doc))
            cache = read_json(repo / "state" / "geocode.json")
            self.assertEqual(cache["서울특별시 양천구 목동중앙북로16길3"]["method"], "road")
            self.assertIn("주소 변환 호출", result.notice)
            self.assertIn("std 100", result.notice)

    def test_kfs_course_files_keep_their_keys(self):
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo, env=KEYS_ENV).code, 0)
            self.assertNotIn("agency", read_json(repo / "data" / "courses" / "kfs-dulle_18.json"))

    def test_juso_gets_only_its_own_keys(self):
        with temp_repo() as repo:
            result = run_collect(repo, env=KEYS_ENV)
            calls = juso_calls(result)
            self.assertTrue(calls)
            for url in calls:
                query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
                self.assertNotIn("serviceKey", query)
                self.assertIn(query["confmKey"], (FAKE_JUSO_SEARCH_KEY, FAKE_JUSO_COORD_KEY))
            for url in result.transport.calls:
                if "business.juso.go.kr" not in url:
                    self.assertNotIn("confmKey", url)

    def test_without_juso_keys_std_publishes_nothing_quietly(self):
        with temp_repo() as repo:
            result = run_collect(repo)
            self.assertEqual(result.code, 0, result.text)
            self.assertEqual(std_items(v2(repo)), [])
            self.assertEqual(juso_calls(result), [])
            self.assertFalse((repo / "state" / "geocode.json").exists())
            self.assertNotIn("⚠️", result.notice)
            self.assertIn("키 없음", result.notice)

    def test_override_file_wins_and_is_never_rewritten(self):
        with temp_repo() as repo:
            path = repo / "state" / "geocode_overrides.json"
            path.parent.mkdir(parents=True)
            text = json.dumps({"서울특별시 양천구 목동중앙북로16길3": {"lat": 37.52, "lon": 126.87}}, ensure_ascii=False)
            path.write_text(text, encoding="utf-8")
            self.assertEqual(run_collect(repo, env=KEYS_ENV).code, 0)
            item = {i["id"]: i for i in std_items(v2(repo))}[FIRST_ID]
            self.assertEqual(item["start"], [37.52, 126.87])
            self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_unlocated_course_is_left_out_and_reported(self):
        row = real_std_rows()[0]
        juso = FakeJuso(missing={row["beginRdnmadr"], row["beginLnmadr"]})
        with temp_repo() as repo:
            result = run_collect(repo, FakeDurunubi(juso=juso), env=KEYS_ENV)
            self.assertEqual(result.code, 0, result.text)
            ids = {item["id"] for item in std_items(v2(repo))}
            self.assertNotIn(FIRST_ID, ids)
            self.assertEqual(len(ids), STD_TOTAL - 1)
            self.assertIn("좌표 없음으로 제외 1", result.notice)
            self.assertIn("unlocated: 1 std", result.commit_message)
            self.assertEqual(read_json(repo / "state" / "geocode.json")[row["beginRdnmadr"]]["method"], "none")

    def test_missing_end_point_keeps_the_course(self):
        row = real_std_rows()[0]
        juso = FakeJuso(missing={row["endRdnmadr"], row["endLnmadr"]})
        with temp_repo() as repo:
            self.assertEqual(run_collect(repo, FakeDurunubi(juso=juso), env=KEYS_ENV).code, 0)
            item = {i["id"]: i for i in std_items(v2(repo))}[FIRST_ID]
            self.assertIsNotNone(item["start"])
            self.assertIsNone(item["end"])

    def test_duplicate_rows_are_reported(self):
        rows = real_std_rows()
        with temp_repo() as repo:
            result = run_collect(repo, FakeDurunubi(std_rows=rows + [copy.deepcopy(rows[0])]), env=KEYS_ENV)
            self.assertEqual(result.code, 0, result.text)
            self.assertEqual(len(std_items(v2(repo))), STD_TOTAL)
            self.assertIn("중복 1", result.notice)


class LaterRunTest(unittest.TestCase):
    def first(self, repo, **server):
        result = run_collect(repo, FakeDurunubi(**server), env=KEYS_ENV)
        self.assertEqual(result.code, 0, result.text)
        return result

    def test_second_run_calls_juso_never_and_rewrites_nothing(self):
        with temp_repo() as repo:
            self.first(repo)
            files, cache = std_files(repo), snapshot(repo / "state")
            result = run_collect(repo, env=KEYS_ENV, now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertEqual(juso_calls(result), [])
            self.assertEqual(std_files(repo), files)
            self.assertEqual(snapshot(repo / "state"), cache)
            self.assertIn("(no course changes)", result.commit_message)

    def test_juso_outage_or_missing_keys_keep_every_std_course(self):
        outages = {
            "refused": (FakeDurunubi(juso=FakeJuso(error=RawResponse(200, hand_bytes("juso_error_E0001.json")))), KEYS_ENV),
            "timeout": (FakeDurunubi(juso=FakeJuso(error=CallFailed("juso", "request failed (timeout)"))), KEYS_ENV),
            "no keys": (FakeDurunubi(), None),
        }
        for label, (server, env) in outages.items():
            with temp_repo() as repo:
                self.first(repo)
                before = std_items(v2(repo))
                # A new course: the outage leaves it out, the rest stays.
                rows = real_std_rows()
                rows.append(dict(rows[1], stretNm="새 길", beginRdnmadr="부산광역시 중구 중앙대로 1"))
                server.std_rows = rows
                result = run_collect(repo, server, env=env, now=SECOND_RUN_AT)
                self.assertEqual(result.code, 0, label + result.text)
                self.assertEqual(std_items(v2(repo)), before, label)
                self.assertNotIn("std 건너뜀", result.notice, label)

    def test_cache_loss_without_keys_carries_previous_std_forward(self):
        with temp_repo() as repo:
            self.first(repo)
            before = std_items(v2(repo))
            (repo / "state" / "geocode.json").unlink()
            result = run_collect(repo, now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertEqual(std_items(v2(repo)), before)
            self.assertIn("⚠️ std 건너뜀", result.notice)

    def test_std_api_failure_keeps_previous_std_data(self):
        with temp_repo() as repo:
            self.first(repo)
            before, files = std_items(v2(repo)), std_files(repo)
            server = FakeDurunubi(std_error=RawResponse(200, hand_bytes("api_gateway_error.xml")))
            result = run_collect(repo, server, env=KEYS_ENV, now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertEqual(std_items(v2(repo)), before)
            self.assertEqual(std_files(repo), files)
            self.assertIn("⚠️ std 건너뜀", result.notice)

    def test_std_drop_over_20_percent_keeps_previous(self):
        with temp_repo() as repo:
            self.first(repo)
            before = std_items(v2(repo))
            result = run_collect(repo, FakeDurunubi(std_rows=real_std_rows()[:70]), env=KEYS_ENV, now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertEqual(std_items(v2(repo)), before)
            self.assertIn("100 -> 70", result.notice)

    def test_std_drop_within_20_percent_removes_courses_and_files(self):
        with temp_repo() as repo:
            self.first(repo)
            result = run_collect(repo, FakeDurunubi(std_rows=real_std_rows()[:90]), env=KEYS_ENV, now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertEqual(len(std_items(v2(repo))), 90)
            self.assertEqual(len(std_files(repo)), 90)
            self.assertIn("-10 removed", result.commit_message)


class StableIdTest(unittest.TestCase):
    """Review HIGH 2: a published std id never changes."""

    def ids(self, repo):
        return {item["id"] for item in std_items(v2(repo))}

    def first(self, repo, rows):
        result = run_collect(repo, FakeDurunubi(std_rows=rows), env=KEYS_ENV)
        self.assertEqual(result.code, 0, result.text)
        self.assertTrue((repo / "state" / "std_ids.json").exists())
        return self.ids(repo)

    def test_editing_a_row_of_a_same_key_group_keeps_every_id(self):
        rows = real_std_rows()
        with temp_repo() as repo:
            before = self.first(repo, rows)
            edited = copy.deepcopy(rows)
            edited[36]["stretLt"] = "2.6"
            edited[38]["coursInfo"] += " ↔ 새 쉼터"
            result = run_collect(repo, FakeDurunubi(std_rows=edited), env=KEYS_ENV, now=SECOND_RUN_AT)
            self.assertEqual(result.code, 0, result.text)
            self.assertEqual(self.ids(repo), before)

    def test_a_new_row_in_a_same_key_group_keeps_the_old_ids(self):
        rows = real_std_rows()
        with temp_repo() as repo:
            before = self.first(repo, rows[:36] + rows[37:])
            run_collect(repo, FakeDurunubi(std_rows=rows), env=KEYS_ENV, now=SECOND_RUN_AT)
            after = self.ids(repo)
            self.assertTrue(before < after)
            self.assertEqual(len(after - before), 1)

    def test_removing_a_row_renumbers_nothing(self):
        rows = real_std_rows()
        with temp_repo() as repo:
            before = self.first(repo, rows)
            run_collect(repo, FakeDurunubi(std_rows=rows[:35] + rows[36:]), env=KEYS_ENV, now=SECOND_RUN_AT)
            after = self.ids(repo)
            self.assertEqual(len(after), STD_TOTAL - 1)
            self.assertTrue(after < before)

    def test_lost_id_map_keeps_previous_std_data(self):
        for damage in ("broken", "missing"):
            with temp_repo() as repo:
                self.first(repo, real_std_rows())
                before = std_items(v2(repo))
                path = repo / "state" / "std_ids.json"
                if damage == "broken":
                    path.write_text("{", encoding="utf-8")
                else:
                    path.unlink()
                result = run_collect(repo, env=KEYS_ENV, now=SECOND_RUN_AT)
                self.assertEqual(result.code, 0, damage + result.text)
                self.assertEqual(std_items(v2(repo)), before, damage)
                self.assertIn("⚠️ std 건너뜀", result.notice, damage)
                self.assertIn("std_ids", result.notice, damage)


class SafetyTest(unittest.TestCase):
    def test_hanging_juso_stops_and_dnb_is_written(self):
        server = FakeDurunubi(juso=FakeJuso(error=CallFailed("juso", "request failed (timeout)")))
        with temp_repo() as repo:
            result = run_collect(repo, server, env=KEYS_ENV)
            self.assertEqual(result.code, 0, result.text)
            self.assertLessEqual(len(juso_calls(result)), 6)
            self.assertTrue((repo / "data" / "index.json").exists())
            self.assertIn("⚠️ 주소 변환", result.notice)
            self.assertFalse((repo / "state" / "geocode.json").exists())

    def test_juso_keys_never_leak(self):
        echo = json.dumps({"results": {"common": {"errorCode": FAKE_JUSO_SEARCH_KEY,
                                                  "errorMessage": FAKE_JUSO_COORD_KEY}}}).encode()
        servers = [FakeDurunubi(), FakeDurunubi(juso=FakeJuso(error=RawResponse(200, echo))),
                   FakeDurunubi(juso=FakeJuso(error=RawResponse(500, echo)))]
        leaks = []
        for key in (FAKE_KEY, FAKE_JUSO_SEARCH_KEY, FAKE_JUSO_COORD_KEY):
            leaks += [key, urllib.parse.quote(key, safe=""), urllib.parse.quote_plus(key)]
        leaks += ["serviceKey=", "confmKey="]
        for server in servers:
            with temp_repo() as repo:
                result = run_collect(repo, server, env=KEYS_ENV)
                self.assertEqual(result.code, 0, result.text)
                for leak in leaks:
                    self.assertNotIn(leak, result.text)
                for name, data in snapshot(repo).items():
                    for leak in leaks:
                        self.assertNotIn(leak, data.decode("utf-8"), name)

    def test_juso_key_with_whitespace_is_ignored_not_fatal(self):
        env = dict(KEYS_ENV, JUSO_SEARCH_KEY="bad key")
        with temp_repo() as repo:
            result = run_collect(repo, env=env)
            self.assertEqual(result.code, 0, result.text)
            self.assertEqual(juso_calls(result), [])


if __name__ == "__main__":
    unittest.main()
