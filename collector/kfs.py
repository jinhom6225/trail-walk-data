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

import math
import re
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional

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
# Province names as written in the intros -> the short form Durunubi uses
# in `sigun` ("경남 거제시").
_PROVINCES = {
    "서울특별시": "서울", "부산광역시": "부산", "대구광역시": "대구", "인천광역시": "인천", "광주광역시": "광주",
    "대전광역시": "대전", "울산광역시": "울산", "세종특별자치시": "세종", "경기도": "경기", "강원도": "강원",
    "강원특별자치도": "강원", "충청북도": "충북", "충청남도": "충남", "전라북도": "전북", "전북특별자치도": "전북",
    "전라남도": "전남", "경상북도": "경북", "경상남도": "경남", "제주특별자치도": "제주",
}
_REGION = re.compile(
    "(" + "|".join(sorted(map(re.escape, _PROVINCES), key=len, reverse=True)) + ")"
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
    return f"{_PROVINCES[match.group(1)]} {match.group(2)}" if match else None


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
