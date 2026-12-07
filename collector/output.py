"""Documents of the data contract (research.md §6-2) and their files.

- `data/index.json`: envelope + sources + routes + items (rewritten every
  run so `generatedAt` stays fresh for the app's 48-hour stale rule). The
  1.0 contract: Durunubi (`dnb`) only, never another source (D31);
- `data/index_v2.json`: the same envelope with every source, and each item
  also carries `detailHash` (the course file's hash, D32) — read by 1.1;
- `data/courses/<id>.json`: one line per course, rewritten only when its
  content changes (its `generatedAt` is kept otherwise). Courses of v2-only
  sources also get a file without a line (`polyline: null`) for their text
  (std adds `agency` and `phone`);
- `state/gpx.json`, `state/geocode.json`, `state/std_ids.json`: written
  only when they change.
Files are written atomically (temp file + rename) after the whole run is
built and checked; nothing is written when the run is aborted.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .config import (
    COURSES_DIR,
    DETAIL_HASH_LENGTH,
    INDEX_PATH,
    INDEX_V1_SOURCES,
    INDEX_V2_PATH,
    SCHEMA_VERSION,
    STATE_PATH,
)
from .geometry import Line, decode_polyline, line_hash
from .records import Course, Route

Document = Dict[str, Any]
_COURSE_FILE = re.compile(r"^(?:dnb|kfs|std)-[A-Za-z0-9_]{1,64}\.json$")
# Course-file keys only a source without line or route has (std, D26/D28).
_CONTACT_SOURCES = ("std",)


@dataclass(frozen=True)
class Previous:
    items: Dict[str, Document]
    first_run: bool
    warning: Optional[str]
    routes: Tuple[Document, ...] = ()
    sources: Tuple[Document, ...] = ()


@dataclass(frozen=True)
class WriteStats:
    courses_written: int
    courses_deleted: int


def _point_list(point: Optional[Tuple[float, float]]) -> Optional[List[float]]:
    return list(point) if point is not None else None


def index_item(course: Course, line: Optional[Line]) -> Document:
    """A course without a line may still have geocoded `start`/`end` (std)."""
    return {
        "id": course.id,
        "source": course.source,
        "name": course.name,
        "routeId": course.route_id,
        "seq": course.seq,
        "region": course.region,
        "distanceKm": course.distance_km,
        "durationMin": course.duration_min,
        "level": course.level,
        "loop": course.loop,
        "reservation": course.reservation,
        "start": list(line.start) if line else _point_list(course.start),
        "end": list(line.end) if line else _point_list(course.end),
        "bbox": list(line.bbox) if line else None,
        "lineKm": line.line_km if line else None,
        "lineHash": line.line_hash if line else None,
        "hasLine": line is not None,
        "updated": course.updated,
    }


def course_document(course: Course, line: Optional[Line], generated_at: str) -> Document:
    """The course file. Durunubi files keep their 1.0 keys exactly; other
    sources add `via` and may have no line (`polyline` etc. null)."""
    doc: Document = {
        "schemaVersion": SCHEMA_VERSION,
        "id": course.id,
        "generatedAt": generated_at,
        "polyline": line.polyline if line else None,
        "pointCount": line.point_count if line else None,
        "lineKm": line.line_km if line else None,
        "summary": course.summary,
        "description": course.description,
        "tourInfo": course.tour_info,
        "travelerInfo": course.traveler_info,
    }
    if course.source not in INDEX_V1_SOURCES:
        doc["via"] = course.via
    if course.source in _CONTACT_SOURCES:
        doc["agency"] = course.agency
        doc["phone"] = course.phone
    doc["sourceUrl"] = course.source_url
    return doc


def detail_hash(doc: Mapping[str, Any]) -> str:
    """Hash of a course file without its `generatedAt`: the app's cache key
    for a course file (D32), also for courses without a line."""
    body = {k: v for k, v in doc.items() if k != "generatedAt"}
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:DETAIL_HASH_LENGTH]


def index_v2_item(item: Mapping[str, Any], doc: Optional[Mapping[str, Any]]) -> Document:
    return dict(item, detailHash=detail_hash(doc) if doc is not None else None)


def index_document(generated_at: str, sources: Sequence[Document], routes: Sequence[Route], items: Sequence[Document]) -> Document:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": generated_at,
        "sources": list(sources),
        "routes": [route.to_json() for route in routes],
        "items": list(items),
    }


def keep_generated_at(new: Document, previous: Optional[Mapping[str, Any]]) -> Document:
    """The previous file's `generatedAt` when nothing else changed, so an
    unchanged course file is not rewritten every day."""
    if previous is None or "generatedAt" not in previous:
        return new
    if {k: v for k, v in new.items() if k != "generatedAt"} == {k: v for k, v in previous.items() if k != "generatedAt"}:
        return dict(new, generatedAt=previous["generatedAt"])
    return new


def _point(value: Any) -> Optional[tuple]:
    if isinstance(value, list) and len(value) == 2 and all(isinstance(v, (int, float)) for v in value):
        return (float(value[0]), float(value[1]))
    return None


def line_from_previous(item: Optional[Mapping[str, Any]], doc: Optional[Mapping[str, Any]]) -> Optional[Line]:
    """The previous run's line, when both files agree; else None."""
    if not item or not doc or item.get("hasLine") is not True:
        return None
    polyline, point_count = doc.get("polyline"), doc.get("pointCount")
    if not isinstance(polyline, str) or not isinstance(point_count, int) or isinstance(point_count, bool):
        return None
    try:
        if line_hash(polyline) != item.get("lineHash") or len(decode_polyline(polyline)) != point_count:
            return None
    except ValueError:
        return None
    start, end, box, line_km = _point(item.get("start")), _point(item.get("end")), item.get("bbox"), item.get("lineKm")
    if start is None or end is None or not isinstance(line_km, (int, float)):
        return None
    if not isinstance(box, list) or len(box) != 4 or not all(isinstance(v, (int, float)) for v in box):
        return None
    return Line(polyline, point_count, line_km, start, end, tuple(box), item["lineHash"])  # type: ignore[arg-type]


def _objects(value: Any) -> Tuple[Document, ...]:
    return tuple(entry for entry in value if isinstance(entry, dict)) if isinstance(value, list) else ()


def _read_index(path: Path) -> Previous:
    document = json.loads(path.read_text(encoding="utf-8"))
    items = document["items"]
    if not isinstance(items, list):
        raise ValueError("items")
    by_id = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise ValueError("item")
        by_id[item["id"]] = item
    return Previous(by_id, False, None, _objects(document.get("routes")), _objects(document.get("sources")))


def load_previous(repo: Path) -> Previous:
    """The last run: `data/index_v2.json` (every source) when readable, else
    the 1.0 `data/index.json` (the repo before the split), else a first run."""
    unreadable: List[str] = []
    for relative in (INDEX_V2_PATH, INDEX_PATH):
        path = repo / relative
        if not path.exists():
            continue
        try:
            previous = _read_index(path)
        except (OSError, ValueError, KeyError, TypeError):
            unreadable.append(relative.as_posix())
            continue
        warning = f"{', '.join(unreadable)} unreadable; {relative.as_posix()} used" if unreadable else None
        return Previous(previous.items, False, warning, previous.routes, previous.sources)
    if unreadable:
        return Previous({}, True, f"{', '.join(unreadable)} unreadable; treated as a first run")
    return Previous({}, True, None)


def load_course_file(repo: Path, course_id: str) -> Optional[Document]:
    name = f"{course_id}.json"
    if not _COURSE_FILE.match(name):
        return None
    try:
        document = json.loads((repo / COURSES_DIR / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def dumps_compact(document: Mapping[str, Any]) -> str:
    return json.dumps(document, ensure_ascii=False, separators=(",", ":")) + "\n"


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as file:
            file.write(text)
        os.replace(temp_name, path)
    except BaseException:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
        raise


def _write_if_changed(path: Path, text: str) -> bool:
    try:
        if path.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    write_text_atomic(path, text)
    return True


def apply(
    repo: Path,
    index: Document,
    courses: Mapping[str, Document],
    state_text: str,
    index_v2: Optional[Document] = None,
    extra_state: Optional[Mapping[Path, str]] = None,
) -> WriteStats:
    """Write course files, remove course files no longer listed, then the
    state (and `extra_state`: repo-relative path -> text, e.g. the geocode
    cache and the std id map) and finally the indexes (the files the app
    reads first)."""
    stray = [item.get("source") for item in index["items"] if item.get("source") not in INDEX_V1_SOURCES]
    if stray:
        raise ValueError("data/index.json may only list Durunubi courses")
    courses_dir = repo / COURSES_DIR
    written = sum(_write_if_changed(courses_dir / f"{cid}.json", dumps_compact(doc)) for cid, doc in sorted(courses.items()))
    deleted: List[Path] = []
    if courses_dir.exists():
        for path in sorted(courses_dir.iterdir()):
            if _COURSE_FILE.match(path.name) and path.stem not in courses:
                path.unlink()
                deleted.append(path)
    _write_if_changed(repo / STATE_PATH, state_text)
    for relative, text in sorted((extra_state or {}).items()):
        _write_if_changed(repo / relative, text)
    if index_v2 is not None:
        write_text_atomic(repo / INDEX_V2_PATH, dumps_compact(index_v2))
    write_text_atomic(repo / INDEX_PATH, dumps_compact(index))
    return WriteStats(courses_written=written, courses_deleted=len(deleted))
