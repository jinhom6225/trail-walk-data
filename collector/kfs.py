"""산림청 숲서비스 및 둘레길 정보 (15158968): 지리산둘레길 sections.

Real-response facts (fixtures in tests/fixtures/real/kfs_*, 2026-12-07):
- `getforestservice` answers XML; `resultCode` "00" is success; 26 rows,
  all 지리산둘레길 (`dullegilgbn` 2809040100), no coordinates in the list;
- `dullegilgpx` is `http://www.forest.go.kr/.../NNNN_gpx.zip`, which
  redirects to https: the URL is rewritten to https (redirects stay
  refused). 4 rows have no GPX (and no distance or time);
- each zip holds one GPX (MapSource, several tracks) and an xlsx, with
  mis-encoded member names;
- `dullegiltime` is hours as text ("5", "2~3");
- `dullegilid` numbers are not the official section order, so `seq` is
  null; the source has no loop field and no change stamp.
"""

from __future__ import annotations

import dataclasses
import math
import re
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .config import (
    KFS_CLOSED_MARK,
    KFS_COURSE_LIST,
    KFS_GPX_ORIGINS,
    KFS_ROUTE_ID,
    KFS_ROUTE_NAME,
    KFS_SOURCE_URL,
    KFS_SUCCESS_CODE,
    KFS_TRACK_JOIN_M,
    MAX_PAGES,
    PAGE_SIZE,
)
from .durunubi import Page
from .errors import CallFailed
from .geometry import LineRead, build_line
from .gpx import GpxError, gpx_from_zip, join_tracks, parse_gpx, parse_gpx_tracks, refuse_declarations
from .http_client import ApiClient
from .records import Course, RecordInvalid, Route
from .regions import PROVINCES
from .textclean import clean_text

SOURCE = "kfs"
OPERATION = "getforestservice"
ROUTE = Route(id=KFS_ROUTE_ID, source=SOURCE, name=KFS_ROUTE_NAME, summary="")

Row = Dict[str, str]
_SAFE_CODE = re.compile(r"^[0-9A-Za-z_]{1,40}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9_]{1,60}$")
_ZIP_PATH = re.compile(r"^/images/data/down/trail/[0-9]{1,8}_gpx\.zip$")
_HOURS = re.compile(r"^(\d{1,2}(?:\.\d+)?)\s*(?:[~\-–]\s*(\d{1,2}(?:\.\d+)?))?\s*(?:시간)?$")
_DISTANCE = re.compile(r"^\d{1,4}(?:\.\d+)?$")
# A sentence ends at a period that is not a decimal point ("13.4km").
_SENTENCE_END = re.compile(r"\.(?!\d)")
_REGION = re.compile(
    "(" + "|".join(sorted(map(re.escape, PROVINCES), key=len, reverse=True)) + ")"
    r"\s*([가-힣]{1,6}?[시군구])(?=$|[^가-힣]|에서|과|와|의|을|를)"
)


# --- list pages -------------------------------------------------------------


def _safe_code(value: Optional[str]) -> str:
    text = (value or "").strip()
    return text if _SAFE_CODE.match(text) else "?"


def _root(body: bytes) -> ET.Element:
    if body.startswith(b"\xef\xbb\xbf"):
        body = body[3:]
    try:
        refuse_declarations(body)
    except GpxError:
        raise CallFailed(OPERATION, "XML refused", retryable=False) from None
    try:
        return ET.fromstring(body)
    except ET.ParseError:
        raise CallFailed(OPERATION, "broken XML") from None
    except (ValueError, LookupError):
        # expat: multi-byte (EUC-KR) or unknown declared encodings.
        raise CallFailed(OPERATION, "unsupported XML encoding", retryable=False) from None


def _row(item: ET.Element) -> Row:
    return {child.tag: child.text or "" for child in item if len(child) == 0}


def decode_page(body: bytes) -> Page:
    """One list page. Never echoes `resultMsg` or any other body text."""
    root = _root(body)
    if root.tag != "response":
        # Gateway errors (key, quota) come as <OpenAPI_ServiceResponse>.
        code = root.findtext(".//returnReasonCode")
        raise CallFailed(OPERATION, "gateway error", result_code=_safe_code(code) if code else None)
    code = root.findtext("header/resultCode")
    if code is None or code.strip() != KFS_SUCCESS_CODE:
        raise CallFailed(OPERATION, "result code", result_code=_safe_code(code))
    body_element = root.find("body")
    if body_element is None:
        return Page(items=(), total_count=None)
    total = body_element.findtext("totalCount")
    try:
        total_count = None if total is None else int(total.strip())
    except ValueError:
        raise CallFailed(OPERATION, "bad totalCount", retryable=False) from None
    items = body_element.find("items")
    rows = tuple(_row(item) for item in items.findall("item")) if items is not None else ()
    return Page(items=rows, total_count=total_count)


def fetch_all(client: ApiClient, page_size: int = PAGE_SIZE, max_pages: int = MAX_PAGES) -> List[Row]:
    """Every row, page by page until `totalCount` rows are in; a page that
    comes back empty before that means the list is incomplete."""
    rows: List[Row] = []
    for page_no in range(1, max_pages + 1):
        params = (("pageNo", str(page_no)), ("numOfRows", str(page_size)))
        page = client.call(KFS_COURSE_LIST, OPERATION, params, decode_page)
        if page.total_count is None:
            raise CallFailed(OPERATION, "no totalCount", retryable=False)
        rows.extend(page.items)
        if len(rows) >= page.total_count:
            return rows
        if not page.items:
            raise CallFailed(OPERATION, f"incomplete pages ({len(rows)} of {page.total_count})", retryable=False)
    raise CallFailed(OPERATION, "too many pages", retryable=False)


# --- rows -> courses ---------------------------------------------------------


def parse_duration_min(text: Any) -> Optional[int]:
    """Hours as text -> minutes: "5" -> 300, "2~3" -> 180 (the larger
    value); anything else -> None."""
    match = _HOURS.match(text.strip()) if isinstance(text, str) else None
    if not match:
        return None
    hours = max(float(value) for value in match.groups() if value is not None)
    return int(round(hours * 60)) if hours > 0 else None


def parse_distance_km(text: Any) -> Optional[float]:
    """"13.4" -> 13.4; empty or anything else -> None (kept as given)."""
    if not isinstance(text, str) or not _DISTANCE.match(text.strip()):
        return None
    value = float(text)
    return value if math.isfinite(value) and value > 0 else None


def parse_region(intro: str) -> Optional[str]:
    """"경상남도 산청군 …" in the first sentence -> "경남 산청군" (the
    Durunubi `sigun` style); None when the first sentence names no
    province with a city or county."""
    first = _SENTENCE_END.split(intro or "", maxsplit=1)[0]
    match = _REGION.search(first)
    return f"{PROVINCES[match.group(1)]} {match.group(2)}" if match else None


# --- regions the first sentence does not give --------------------------------

_TOWN = re.compile(r"\s*([가-힣]{1,4}?[읍면])")


def _texts(course: Course) -> Tuple[str, str]:
    return course.summary, course.description


def _counties(courses: Sequence[Course]) -> Dict[str, str]:
    """County name -> "경남 산청군", from every "○○도 ○○군" the list writes;
    a county written under two provinces takes the one written most (a tie
    is unknown: dulle_14 once says "전라북도 구례군", the rest 전라남도)."""
    votes: Dict[str, Counter] = {}
    for course in courses:
        for text in _texts(course):
            for match in _REGION.finditer(text):
                votes.setdefault(match.group(2), Counter())[PROVINCES[match.group(1)]] += 1
    counties: Dict[str, str] = {}
    for county, provinces in votes.items():
        ranked = provinces.most_common(2)
        if len(ranked) == 1 or ranked[0][1] > ranked[1][1]:
            counties[county] = f"{ranked[0][0]} {county}"
    return counties


def _towns(courses: Sequence[Course], counties: Mapping[str, str]) -> Dict[str, str]:
    """읍/면 -> region, from "산청군 시천면" written right after a known
    county; a town found under two counties is unknown."""
    seen: Dict[str, set] = {}
    for course in courses:
        for text in _texts(course):
            for county, region in counties.items():
                for found in re.finditer(re.escape(county), text):
                    town = _TOWN.match(text, found.end())
                    if town:
                        seen.setdefault(town.group(1), set()).add(region)
    towns = {town: next(iter(regions)) for town, regions in seen.items() if len(regions) == 1}
    # A county seat has the county's name: 하동읍 is in 하동군.
    for county, region in counties.items():
        if county.endswith("군"):
            towns.setdefault(county[:-1] + "읍", region)
    return towns


def _first_place(text: str, places: Mapping[str, str]) -> Optional[str]:
    """The region of the place written first in `text` (not inside a longer
    word: the letter before it is not Hangul)."""
    best: Optional[Tuple[int, int, str]] = None
    for place, region in places.items():
        start = 0
        while (index := text.find(place, start)) >= 0:
            if index == 0 or not "가" <= text[index - 1] <= "힣":
                key = (index, -len(place), region)
                best = key if best is None or key < best else best
                break
            start = index + 1
    return best[2] if best else None


def fill_regions(courses: Sequence[Course]) -> List[Course]:
    """Courses whose first intro sentence gave no region get one from their
    own intro (then detail): the first county or 읍/면 it names that the
    other rows of the list place ("구례군 토지면" -> 전남 구례군 · "시천면"
    -> 경남 산청군 · "하동읍" -> 경남 하동군). Nothing else is guessed: a row
    naming no known place keeps None. Returns new records."""
    counties = _counties(courses)
    places = {**_towns(courses, counties), **counties}
    filled: List[Course] = []
    for course in courses:
        region = course.region
        if region is None:
            region = next((found for text in _texts(course) if (found := _first_place(text, places))), None)
        filled.append(course if region == course.region else dataclasses.replace(course, region=region))
    return filled


def check_gpx_url(url: Any) -> Optional[str]:
    """The https form of a forest.go.kr GPX zip link, else None. The value
    comes from the API, so it is checked like user input."""
    if not isinstance(url, str) or not url or any(ch <= " " or ch == "\x7f" for ch in url):
        return None
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.query or parts.fragment:
        return None
    if ("https", parts.netloc) not in KFS_GPX_ORIGINS or not _ZIP_PATH.match(parts.path):
        return None
    return urllib.parse.urlunsplit(("https", parts.netloc, parts.path, "", ""))


def _text(raw: Row, field: str) -> str:
    return clean_text(raw.get(field))


def parse_course(raw: Any) -> Course:
    if not isinstance(raw, dict):
        raise RecordInvalid("row is not an object")
    trail_id = str(raw.get("dullegilid") or "").strip()
    if not _SAFE_ID.match(trail_id):
        raise RecordInvalid("bad dullegilid")
    start, end = _text(raw, "dullegilsections"), _text(raw, "dullegilsectione")
    if not start or not end:
        raise RecordInvalid("empty dullegilsections/dullegilsectione")
    intro = _text(raw, "dullegilintro")
    return Course(
        id=f"{SOURCE}-{trail_id}",
        source=SOURCE,
        name=f"{KFS_ROUTE_NAME} {start}–{end}",
        route_id=KFS_ROUTE_ID,
        seq=None,
        region=parse_region(intro),
        distance_km=parse_distance_km(raw.get("dullegildistance")),
        duration_min=parse_duration_min(raw.get("dullegiltime")),
        level=None,
        loop=False,  # no loop field in the source; never derived from the line (D25)
        reservation=False,
        modified="",
        updated=None,
        gpx_url=check_gpx_url(str(raw.get("dullegilgpx") or "").strip()),
        summary=intro,
        description=_text(raw, "dullegildetailintro"),
        tour_info="",
        traveler_info="",
        via=_text(raw, "dullegilvia"),
        source_url=KFS_SOURCE_URL,
    )


_SENTENCES = re.compile(r"(?<=[.!?])\s+|\n")
_CLOSED_VERB = re.compile(KFS_CLOSED_MARK + r"(?:되었|됐|됨)")
_CLOSED_SUBJECTS = ("구간", "길", "코스")
# Seasonal or partial closures ("봄철 산불조심기간 일부 탐방로 폐쇄") are not
# a closed course.
_NOT_CLOSED_WORDS = ("일부", "기간", "임시", "한시", "철에")


def is_closed(course: Course) -> bool:
    """Closed when the via list mentions 폐쇄 (dulle_26: "목아재~당재구간
    (2019년에 폐쇄)"), or when a sentence of the intro/detail says the
    구간/길/코스 was closed (폐쇄되었·폐쇄됐·폐쇄됨) without a seasonal or
    partial word (일부·기간·임시·한시·철에)."""
    if KFS_CLOSED_MARK in course.via:
        return True
    for text in (course.summary, course.description):
        for sentence in _SENTENCES.split(text):
            if (_CLOSED_VERB.search(sentence) and any(word in sentence for word in _CLOSED_SUBJECTS)
                    and not any(word in sentence for word in _NOT_CLOSED_WORDS)):
                return True
    return False


# --- GPX ---------------------------------------------------------------------


def read_line(data: bytes) -> LineRead:
    """Zip -> its one GPX -> the longest chain of touching tracks (a route
    when there is no usable track) -> the simplified line."""
    gpx = gpx_from_zip(data)
    tracks = parse_gpx_tracks(gpx)
    try:
        points, used = join_tracks(tracks, KFS_TRACK_JOIN_M)
    except GpxError:
        points, used = parse_gpx(gpx), 0
    return LineRead(build_line(points), len(tracks), used)
