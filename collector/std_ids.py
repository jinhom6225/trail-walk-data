"""Stable ids for std rows (D26 + review HIGH 2): an id, once given, never
changes, because the app keys walks and cached course files by it.

The source has no id. `state/std_ids.json` remembers, per id, the row it was
given to: the base key 기관코드|길명|시작지점명 and the other fields that
tell rows of one base key apart (length, time, end spot, via). Each run:

1. rows are matched to known ids of their base key, best match first (the
   number of equal fields); an edited row keeps its id. A pair with no
   equal field matches only when the base key has one row and one known id
   (a single course whose every field was edited);
2. a row left over is new: it gets the D26 id sha1(base key), or
   sha1(base key|n) with the smallest n >= 2 not yet given to any row —
   ids of removed rows stay reserved, so a removed row that comes back gets
   its old id and a new row never takes it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

RowKey = Tuple[str, ...]  # base (3 parts) + fields (4 parts)
BASE_PARTS = 3
ID_PREFIX = "std-"
ID_HASH_LENGTH = 12


def key_text(value: object) -> str:
    return " ".join(str(value or "").split())


def course_id(*parts: object) -> str:
    """`std-` + the first 12 hex of sha1 of the parts joined by "|" (D26:
    기관코드|길명|시작지점명), whitespace-normalised so the id survives
    spacing fixes in the source."""
    key = "|".join(key_text(part) for part in parts)
    return ID_PREFIX + hashlib.sha1(key.encode("utf-8")).hexdigest()[:ID_HASH_LENGTH]


@dataclass(frozen=True)
class IdEntry:
    key: str
    fields: Tuple[str, ...]


def _score(a: Sequence[str], b: Sequence[str]) -> int:
    return sum(x == y for x, y in zip(a, b))


class IdRegistry:
    """The id map of one run. `lost`: the file existed but was unreadable
    (ids cannot be guaranteed); `existed`: there was a file at all."""

    def __init__(self, entries: Mapping[str, IdEntry], lost: bool = False, existed: bool = True) -> None:
        self.entries: Dict[str, IdEntry] = dict(entries)
        self.lost = lost
        self.existed = existed
        self.dirty = False

    @classmethod
    def load(cls, path: Path) -> "IdRegistry":
        if not path.exists():
            return cls({}, existed=False)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("not an object")
            entries = {}
            for course_id, value in raw.items():
                key, fields = (value.get("key"), value.get("fields")) if isinstance(value, dict) else (None, None)
                if not isinstance(key, str) or not isinstance(fields, list) or not all(isinstance(f, str) for f in fields):
                    raise ValueError("bad entry")
                entries[str(course_id)] = IdEntry(key, tuple(fields))
        except (OSError, ValueError):
            return cls({}, lost=True)
        return cls(entries)

    def assign(self, rows: Sequence[RowKey]) -> List[str]:
        """The id of every row (rows must be distinct)."""
        groups: Dict[str, List[int]] = {}
        for index, row in enumerate(rows):
            groups.setdefault("|".join(row[:BASE_PARTS]), []).append(index)
        known: Dict[str, List[str]] = {}
        for course_id, entry in self.entries.items():
            known.setdefault(entry.key, []).append(course_id)
        ids: List[Optional[str]] = [None] * len(rows)
        taken: Set[str] = set(self.entries)
        for key in sorted(groups):
            self._match(rows, groups[key], sorted(known.get(key, [])), ids)
        for key in sorted(groups):
            new_rows = sorted((i for i in groups[key] if ids[i] is None), key=lambda i: rows[i][BASE_PARTS:])
            for index in new_rows:
                ids[index] = self._new_id(rows[index][:BASE_PARTS], taken)
                taken.add(ids[index])  # type: ignore[arg-type]
        for index, row in enumerate(rows):
            entry = IdEntry("|".join(row[:BASE_PARTS]), tuple(row[BASE_PARTS:]))
            if self.entries.get(ids[index]) != entry:  # type: ignore[arg-type]
                self.entries[ids[index]] = entry  # type: ignore[index]
                self.dirty = True
        return ids  # type: ignore[return-value]

    def _match(self, rows: Sequence[RowKey], members: List[int], candidates: List[str], ids: List[Optional[str]]) -> None:
        lone = len(members) == 1 and len(candidates) == 1
        pairs = sorted(
            ((-_score(rows[i][BASE_PARTS:], self.entries[cid].fields), rows[i][BASE_PARTS:], cid, i)
             for i in members for cid in candidates),
        )
        used: Set[str] = set()
        for negative_score, _, cid, index in pairs:
            if ids[index] is not None or cid in used or (negative_score == 0 and not lone):
                continue
            ids[index] = cid
            used.add(cid)

    @staticmethod
    def _new_id(base: Sequence[str], taken: Set[str]) -> str:
        candidate = course_id(*base)
        number = 2
        while candidate in taken:
            candidate = course_id(*base, str(number))
            number += 1
        return candidate


def dumps_ids(entries: Mapping[str, IdEntry]) -> str:
    data = {course_id: {"key": e.key, "fields": list(e.fields)} for course_id, e in sorted(entries.items())}
    return json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
