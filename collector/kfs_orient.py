"""kfs line direction: a course named "A–B" should start at A.

Some 지리산둘레길 GPX files run the other way (QA 2026-12-07: dulle_22
송정–오미 starts at 오미, dulle_25 하동읍–서당 starts at 서당). The 둘레길 is
a chain of sections, so the neighbours say where each place is:

- a place is where another course with that place in its own name starts or
  ends (either end of that course's line: neighbours may run either way);
- only for a place no other course is named after: anywhere on the line of
  a course whose via list passes it ("서당마을" on dulle_10 삼화실–대축).

A place votes for the end of this line within `KFS_ORIENT_NEAR_M` of that
evidence when the other end is farther than that and at least twice as far.
The line is turned only when some vote says "turned" and none says "as is";
otherwise it is left as the file gives it.

The evidence uses the other lines' ends and points as unordered sets, so
the result does not depend on which lines were already turned (lines reused
from the previous run are): orienting twice changes nothing, and the line
hashes stay put between runs.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .config import KFS_ORIENT_NEAR_M, KFS_ROUTE_NAME
from .geometry import EARTH_RADIUS_M, Line, Point, decode_polyline, encode_polyline, haversine_m, line_hash
from .records import Course

_NAME_DASH = "–"
_VIA_SPLIT = re.compile(r"\s*[–\-~]\s*")
_MIN_PLACE = 2


@dataclass(frozen=True)
class Oriented:
    """`lines`: every given line, turned or as it was; `flipped`: the ids
    of the turned ones, sorted."""

    lines: Dict[str, Line]
    flipped: Tuple[str, ...]


def reverse_line(line: Line) -> Line:
    """The same line the other way round: same points, bbox and length,
    so its hash is the only thing (besides start/end) that changes."""
    polyline = encode_polyline(decode_polyline(line.polyline)[::-1])
    return replace(line, polyline=polyline, start=line.end, end=line.start, line_hash=line_hash(polyline))


def place_names(course: Course) -> Optional[Tuple[str, str]]:
    """("하동읍", "서당") from "지리산둘레길 하동읍–서당"; None when the name
    does not split into exactly two places."""
    name = course.name
    prefix = KFS_ROUTE_NAME + " "
    if not name.startswith(prefix):
        return None
    parts = name[len(prefix):].split(_NAME_DASH)
    if len(parts) != 2:
        return None
    start, end = (part.strip() for part in parts)
    return (start, end) if start and end else None


def via_places(via: str) -> Tuple[str, ...]:
    """"삼화실(삼화실안내소) – 이정마을 – 서당마을" -> ("삼화실", "이정마을", "서당마을")."""
    places = (part.split("(", 1)[0].strip(" )") for part in _VIA_SPLIT.split(via or ""))
    return tuple(place for place in places if place)


def _plane(origin: Point):
    scale_x = math.cos(math.radians(origin[0])) * EARTH_RADIUS_M

    def project(point: Point) -> Tuple[float, float]:
        return (math.radians(point[1] - origin[1]) * scale_x, math.radians(point[0] - origin[0]) * EARTH_RADIUS_M)

    return project


def _segment_m(point: Point, a: Point, b: Point) -> float:
    project = _plane(point)
    (ax, ay), (bx, by) = project(a), project(b)
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / length2))
    return math.hypot(ax + t * dx, ay + t * dy)


def _to_points(point: Point, ends: Sequence[Point]) -> float:
    return min(haversine_m(point, end) for end in ends)


def _to_paths(point: Point, paths: Sequence[Sequence[Point]]) -> float:
    return min(_segment_m(point, a, b) if a != b else haversine_m(point, a)
               for path in paths for a, b in zip(path, path[1:] or path))


@dataclass(frozen=True)
class _Course:
    id: str
    places: Tuple[str, str]
    via: Tuple[str, ...]
    line: Line


def _distances(place: str, me: _Course, others: Sequence[_Course]) -> Optional[Tuple[float, float]]:
    """(from my first point, from my last point) to where the others put
    `place`; None without evidence."""
    named = [other.line for other in others if place in other.places]
    if named:
        ends = [point for line in named for point in (line.start, line.end)]
        return _to_points(me.line.start, ends), _to_points(me.line.end, ends)
    passing = [decode_polyline(other.line.polyline) for other in others
               if any(stop.startswith(place) for stop in other.via)]
    if not passing:
        return None
    return _to_paths(me.line.start, passing), _to_paths(me.line.end, passing)


def _vote(distances: Optional[Tuple[float, float]]) -> Optional[str]:
    """"first" or "last": the end of my line where the place clearly is."""
    if distances is None:
        return None
    first, last = distances
    near, far = min(first, last), max(first, last)
    if near > KFS_ORIENT_NEAR_M or far <= KFS_ORIENT_NEAR_M or far < 2 * near:
        return None
    return "first" if first < last else "last"


def _should_flip(me: _Course, others: Sequence[_Course]) -> bool:
    start, end = me.places
    if start == end or min(len(start), len(end)) < _MIN_PLACE:
        return False
    votes = [_vote(_distances(start, me, others)), _vote(_distances(end, me, others))]
    keep = (votes[0] == "first") + (votes[1] == "last")
    flip = (votes[0] == "last") + (votes[1] == "first")
    return flip > 0 and keep == 0


def orient_lines(courses: Sequence[Course], lines: Mapping[str, Line]) -> Oriented:
    """Every line of `lines` (course id -> line), turned where the course
    name and the neighbouring courses clearly say it runs the wrong way.
    Courses without a line or without a two-place name give no evidence
    and are never turned. The input mapping is not changed."""
    known: List[_Course] = []
    for course in courses:
        places = place_names(course)
        if course.id in lines and places is not None:
            known.append(_Course(course.id, places, via_places(course.via), lines[course.id]))
    flipped = tuple(sorted(me.id for me in known
                           if _should_flip(me, [other for other in known if other.id != me.id])))
    result = dict(lines)
    for course_id in flipped:
        result[course_id] = reverse_line(lines[course_id])
    return Oriented(result, flipped)
