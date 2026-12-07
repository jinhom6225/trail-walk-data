"""Stable std ids (review HIGH 2): an id, once given, never changes.

state/std_ids.json remembers which row fingerprint got which id. A row is
matched to a known id by its base key (기관코드|길명|시작지점명) and then by
the closest of length / time / end spot / via; only a brand-new row gets a
new id: the D26 base id, or base id + a counter when that id is taken."""

import json
import tempfile
import unittest
from pathlib import Path

from collector import std, std_ids
from collector.std_ids import IdRegistry

BASE = ("5410000", "우포늪생명길", "생태관")


def row(lt, time="1시간", end="생태관", via="생태관 → 전망대", base=BASE):
    return base + (lt, time, end, via)


A, B, C = row("1", "30분"), row("2.5", "1시간"), row("8.4", "3시간", via="생태관 → 제방")
SINGLE = ("3140000", "양천구 지역명소 탐방코스 9", "목2동 시장", "3.7", "2시간", "본각사", "목2동 시장 → 본각사")


def run(registry, rows):
    return dict(zip(rows, registry.assign(rows)))


class AssignTest(unittest.TestCase):
    def test_single_row_gets_the_pinned_base_id(self):
        self.assertEqual(IdRegistry({}).assign([SINGLE]), ["std-8dc3f1b3449b"])

    def test_fresh_group_is_unique_and_order_free(self):
        first = run(IdRegistry({}), [A, B, C])
        self.assertEqual(len(set(first.values())), 3)
        self.assertIn(std.course_id(*BASE), first.values())
        self.assertEqual(run(IdRegistry({}), [C, A, B]), first)

    def test_adding_a_colliding_row_keeps_the_old_id(self):
        registry = IdRegistry({})
        old = run(registry, [A])
        self.assertEqual(old[A], std.course_id(*BASE))
        new = run(IdRegistry(registry.entries), [B, A])
        self.assertEqual(new[A], old[A])
        self.assertNotEqual(new[B], old[A])

    def test_editing_fields_in_a_group_keeps_ids(self):
        registry = IdRegistry({})
        old = run(registry, [A, B, C])
        b2 = row("2.6", "1시간 10분")          # B: length and time edited
        c2 = row("8.4", "3시간", end="소목마을", via="생태관 → 소목")  # C: end and via edited
        new = run(IdRegistry(registry.entries), [A, b2, c2])
        self.assertEqual((new[A], new[b2], new[c2]), (old[A], old[B], old[C]))

    def test_single_row_keeps_its_id_whatever_is_edited(self):
        registry = IdRegistry({})
        old = registry.assign([SINGLE])
        edited = SINGLE[:3] + ("4", "3시간", "다른 곳", "새 경유")
        self.assertEqual(IdRegistry(registry.entries).assign([edited]), old)

    def test_removing_a_row_renumbers_nothing_and_it_can_come_back(self):
        registry = IdRegistry({})
        old = run(registry, [A, B, C])
        second = IdRegistry(registry.entries)
        self.assertEqual(run(second, [A, C]), {A: old[A], C: old[C]})
        self.assertEqual(run(IdRegistry(second.entries), [A, B, C]), old)

    def test_brand_new_row_never_takes_a_retired_id(self):
        registry = IdRegistry({})
        old = run(registry, [A, B])
        second = IdRegistry(registry.entries)
        run(second, [A])                       # B retired
        d = row("20", "9시간", end="산밖벌", via="완전히 다른 길")
        new = run(IdRegistry(second.entries), [A, d])
        self.assertEqual(new[A], old[A])
        self.assertNotIn(new[d], old.values())

    def test_dirty_only_when_something_changed(self):
        registry = IdRegistry({})
        registry.assign([A, B])
        self.assertTrue(registry.dirty)
        again = IdRegistry(registry.entries)
        again.assign([B, A])
        self.assertFalse(again.dirty)


class FileTest(unittest.TestCase):
    def test_round_trip(self):
        registry = IdRegistry({})
        registry.assign([A, B, SINGLE])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "std_ids.json"
            path.write_text(std_ids.dumps_ids(registry.entries), encoding="utf-8")
            loaded = IdRegistry.load(path)
            self.assertEqual(loaded.entries, registry.entries)
            self.assertFalse(loaded.lost)
            self.assertTrue(json.loads(path.read_text())["std-8dc3f1b3449b"]["key"].startswith("3140000|"))

    def test_missing_and_broken(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "std_ids.json"
            missing = IdRegistry.load(path)
            self.assertEqual((missing.entries, missing.lost, missing.existed), ({}, False, False))
            path.write_text("{", encoding="utf-8")
            broken = IdRegistry.load(path)
            self.assertTrue(broken.lost)
            path.write_text(json.dumps({"std-x": {"key": 1}}), encoding="utf-8")
            self.assertTrue(IdRegistry.load(path).lost)


if __name__ == "__main__":
    unittest.main()
