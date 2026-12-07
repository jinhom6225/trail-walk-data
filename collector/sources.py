"""Which sources a run collects, and how each one is fetched and read.

Adding a source: write `collector/<source>.py` with a fetch function
returning `Fetched`, register it in `REGISTRY` below and turn it on in
`config.SOURCES`. A switched-on source that is not registered is a
configuration error (nothing is called). A source without GPX files has
`read_line=None` and `Course.gpx_url=None` for every course (no line); a
source without coordinates or ids (std) has `locate`, which gives each
course its stable id (collector/std_ids.py) and its start/end points from
the geocoder, and leaves out the ones without a start.
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass
from typing import Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from . import kfs, kfs_orient, std
from .config import DNB_COURSE_LIST, DNB_ROUTE_LIST, INDEX_V1_SOURCES, KFS_GPX_BUDGET_SECONDS, KFS_GPX_REFETCH_DAYS
from .durunubi import fetch_all as dnb_fetch_all
from .errors import ConfigError
from .errors import RunAborted
from .geocode import Geocoder
from .std_ids import IdRegistry
from .geometry import Line, LineRead, build_line
from .gpx import parse_gpx, parse_gpx_tracks
from .http_client import ApiClient
from .records import Course, RecordInvalid, Route, parse_course, parse_route

Log = Callable[[str], None]
_NUMBER = re.compile(r"(\d+)$")


@dataclass(frozen=True)
class Fetched:
    """`closed`: ids left out because the source says they are closed; they
    are neither invalid nor lost rows for the 20% rule. `unlocated`: ids
    left out because no start point was found (they do count as lost);
    `duplicates`: ids of rows that repeated an earlier row (kept once)."""

    source: str
    courses: Tuple[Course, ...]
    routes: Tuple[Route, ...]
    raw_count: int
    invalid: int
    closed: Tuple[str, ...] = ()
    unlocated: Tuple[str, ...] = ()
    duplicates: Tuple[str, ...] = ()


@dataclass(frozen=True)
class LocateTools:
    """What `Source.locate` needs, built once per run by collect.py.
    `previous_ids`: the source's ids in the last published index_v2."""

    geocoder: Geocoder
    ids: IdRegistry
    previous_ids: FrozenSet[str] = frozenset()


@dataclass(frozen=True)
class Source:
    """`required`: a failure stops the whole run (the 1.0 index source);
    otherwise the run goes on with this source's previous data. Required
    sources always run first, so another source can never delay them.
    `gpx_budget_seconds`: wall-clock limit for this source's GPX downloads
    in one run (None = no limit). `refetch_days`: for a source without a
    change stamp, download GPX again after this many days (collector/
    refetch.py; None = only when the source's stamp or URL changes).
    `locate`: for a source without ids or coordinates, gives the fetched
    courses their stable ids and points (run after the invalid-row guard,
    before the drop guard). `orient`: turns the lines of the source's
    courses that run against the course name (kfs, collector/kfs_orient.py);
    it gets every line of the run, downloaded or reused."""

    id: str
    fetch: Callable[[ApiClient, Log], Fetched]
    read_line: Optional[Callable[[bytes], LineRead]]
    line_note: Callable[[Course, LineRead], Optional[str]]
    required: bool
    gpx_budget_seconds: Optional[float] = None
    refetch_days: Optional[int] = None
    locate: Optional[Callable[[Fetched, LocateTools, Log], Fetched]] = None
    orient: Optional[Callable[[Sequence[Course], Mapping[str, Line]], kfs_orient.Oriented]] = None


def parse_rows(
    rows: Sequence[object],
    parse: Callable[[object], Course],
    log: Log,
    label: str = "course",
) -> Tuple[List[Course], int]:
    courses: Dict[str, Course] = {}
    invalid = 0
    for position, raw in enumerate(rows, start=1):
        try:
            course = parse(raw)
            if course.id in courses:
                raise RecordInvalid("duplicate id")
        except RecordInvalid as error:
            invalid += 1
            log(f"warning: invalid {label} #{position}: {error}")
            continue
        courses[course.id] = course
    return list(courses.values()), invalid


def fetch_dnb(client: ApiClient, log: Log) -> Fetched:
    raw_courses = dnb_fetch_all(client, DNB_COURSE_LIST, "courseList")
    raw_routes = dnb_fetch_all(client, DNB_ROUTE_LIST, "routeList")
    courses, invalid = parse_rows(raw_courses, parse_course, log)
    routes: List[Route] = []
    for position, raw in enumerate(raw_routes, start=1):
        try:
            routes.append(parse_route(raw))
        except RecordInvalid as error:
            log(f"warning: invalid route #{position}: {error}")
    courses.sort(key=lambda c: (c.route_id, c.seq if c.seq is not None else 1_000_000, c.id))
    log(f"fetched: courses={len(raw_courses)} invalid={invalid} routes={len(routes)}")
    return Fetched("dnb", tuple(courses), tuple(routes), len(raw_courses), invalid)


def _number_of(course_id: str) -> Tuple[int, str]:
    match = _NUMBER.search(course_id)
    return (int(match.group(1)) if match else 1_000_000, course_id)


def _id_number(course: Course) -> Tuple[int, str]:
    return _number_of(course.id)


def fetch_kfs(client: ApiClient, log: Log) -> Fetched:
    rows = kfs.fetch_all(client)
    parsed, invalid = parse_rows(rows, kfs.parse_course, log, label="kfs course")
    parsed = kfs.fill_regions(parsed)
    closed = tuple(sorted((c.id for c in parsed if kfs.is_closed(c)), key=_number_of))
    courses = sorted((c for c in parsed if c.id not in closed), key=_id_number)
    for course_id in closed:
        log(f"info: {course_id}: closed in the source text; left out")
    for course in courses:
        if course.region is None:
            log(f"info: {course.id}: no 시군 in the source text; region null")
    log(f"fetched kfs: courses={len(rows)} invalid={invalid} closed={len(closed)} "
        f"noGpx={sum(c.gpx_url is None for c in courses)} noRegion={sum(c.region is None for c in courses)}")
    return Fetched("kfs", tuple(courses), (kfs.ROUTE,) if courses else (), len(rows), invalid, closed)


def fetch_std(client: ApiClient, log: Log) -> Fetched:
    rows = std.fetch_all(client)
    parsed = std.parse_rows(rows, log)
    log(f"fetched std: courses={len(rows)} invalid={parsed.invalid} duplicates={len(parsed.duplicates)}")
    return Fetched("std", parsed.courses, (), len(rows), parsed.invalid, duplicates=parsed.duplicates)


def _std_order(course: Course) -> Tuple[str, str, str]:
    return (course.region or "~", course.name, course.id)


def _stable_ids(fetched: Fetched, tools: LocateTools) -> Tuple[Course, ...]:
    """The courses with their stable ids. Without a readable id map while
    ids were published, ids cannot be guaranteed: the source is skipped
    (previous data kept) until state/std_ids.json is restored."""
    if tools.ids.lost or (not tools.ids.existed and tools.previous_ids):
        raise RunAborted("state/std_ids.json missing or unreadable while std ids are published; restore it from git")
    ids = tools.ids.assign([course.match_key for course in fetched.courses])
    return tuple(dataclasses.replace(course, id=course_id) for course, course_id in zip(fetched.courses, ids))


def locate_std(fetched: Fetched, tools: LocateTools, log: Log) -> Fetched:
    """Stable ids, then start points for every course (they decide what is
    kept), then end points; a course without a start is left out and
    reported."""
    geocoder = tools.geocoder
    fetched = dataclasses.replace(fetched, courses=_stable_ids(fetched, tools))
    starts = {course.id: geocoder.locate(course.start_address) for course in fetched.courses}
    located = [course for course in fetched.courses if starts[course.id] is not None]
    unlocated = tuple(course.id for course in fetched.courses if starts[course.id] is None)
    courses = sorted(
        (dataclasses.replace(course, start=starts[course.id], end=geocoder.locate(course.end_address))
         for course in located),
        key=_std_order,
    )
    for course_id in unlocated:
        log(f"info: {course_id}: no start point; left out")
    log(geocoder.summary())
    log(f"located std: courses={len(courses)} unlocated={len(unlocated)} "
        f"noEnd={sum(course.end is None for course in courses)}")
    return dataclasses.replace(fetched, courses=tuple(courses), unlocated=unlocated)


def read_dnb_line(data: bytes) -> LineRead:
    tracks = len(parse_gpx_tracks(data))
    return LineRead(build_line(parse_gpx(data)), tracks, 1)


def _dnb_note(course: Course, read: LineRead) -> Optional[str]:
    return f"{read.tracks} tracks, first used" if read.tracks > 1 else None


def _kfs_note(course: Course, read: LineRead) -> Optional[str]:
    source_km = "null" if course.distance_km is None else f"{course.distance_km:g}"
    return f"tracks={read.tracks} used={read.used} lineKm={read.line.line_km:g} sourceKm={source_km}"


REGISTRY: Mapping[str, Source] = {
    "dnb": Source("dnb", fetch_dnb, read_dnb_line, _dnb_note, required=True),
    "kfs": Source("kfs", fetch_kfs, kfs.read_line, _kfs_note, required=False,
                  gpx_budget_seconds=KFS_GPX_BUDGET_SECONDS, refetch_days=KFS_GPX_REFETCH_DAYS,
                  orient=kfs_orient.orient_lines),
    "std": Source("std", fetch_std, None, lambda course, read: None, required=False, locate=locate_std),
}


def enabled_sources(switches: Mapping[str, bool]) -> List[Source]:
    """The switched-on sources, required ones first, otherwise in
    `config.SOURCES` order; the 1.0 index sources must be on and every
    switched-on source must be registered."""
    enabled: List[Source] = []
    for source_id, on in switches.items():
        if not on:
            continue
        source = REGISTRY.get(source_id)
        if source is None:
            raise ConfigError(f"{source_id} source is switched on but has no collector yet")
        enabled.append(source)
    if [s.id for s in enabled if s.id in INDEX_V1_SOURCES] != list(INDEX_V1_SOURCES):
        raise ConfigError("dnb source must stay on (data/index.json)")
    return sorted(enabled, key=lambda source: not source.required)
