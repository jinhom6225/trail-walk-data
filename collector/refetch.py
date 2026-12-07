"""GPX download policy for sources without a change stamp (kfs).

- A line is reused while the state entry is current (same URL) and its
  `fetched` day is less than `refetch_days` old; after that the file is
  downloaded again and compared by sha256 (same file: the old line stays).
- Fetch order under the time budget: courses skipped for time last run
  first, then never downloaded, then oldest download first, and courses
  whose download failed last run at the end, so a few hanging files cannot
  starve the rest run after run.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Optional, Tuple

from .records import Course
from .state import GpxEntry, is_current

OK, FAILED, SKIPPED = "ok", "failed", "skipped"
_RANK = {SKIPPED: 0, None: 1, OK: 2, FAILED: 3}


def _day(text: Optional[str]) -> Optional[date]:
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        return None


def is_recent(entry: Optional[GpxEntry], course: Course, today: str, refetch_days: int) -> bool:
    """Current and downloaded fewer than `refetch_days` days before `today`."""
    if entry is None or not entry.sha256 or not is_current(entry, course):
        return False
    fetched, now = _day(entry.fetched), _day(today)
    return fetched is not None and now is not None and 0 <= (now - fetched).days < refetch_days


def priority(entry: Optional[GpxEntry]) -> Tuple[int, str]:
    """Sort key: lower is downloaded earlier."""
    if entry is None:
        return (_RANK[None], "")
    return (_RANK.get(entry.last, _RANK[OK]), entry.fetched or "")


def downloaded(course: Course, sha256: str, today: str) -> GpxEntry:
    assert course.gpx_url is not None
    return GpxEntry(course.modified, course.gpx_url, sha256, today, OK)


def missed(entry: Optional[GpxEntry], course: Course, last: str) -> GpxEntry:
    """The entry after a failed or skipped download: the previous file hash
    and day stay (the line is kept), only `last` changes."""
    assert course.gpx_url is not None
    if entry is None or entry.url != course.gpx_url:
        return GpxEntry(course.modified, course.gpx_url, "", None, last)
    return replace(entry, last=last)
