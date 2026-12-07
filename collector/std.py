"""전국길관광정보표준데이터 (15017321, plan A8 / D26): 지역 걷기길.

Real-response facts (fixture tests/fixtures/real/std_list_p1.json,
2026-12-07):
- `GET api.data.go.kr/openapi/tn_pubr_public_stret_tursm_info_api` with
  `type=json` answers `{header, body:{items:{item:[...]}, totalCount}}`
  without the usual `response` wrapper (read either way); `resultCode`
  "00" is success; 1,344 rows;
- camelCase fields; no id, no coordinates, no line: `start`/`end` come from
  the geocoder (collector/geocode.py) and a course without a start point is
  left out;
- `stretLt` is km as text, `reqreTime` free text ("2시간", "1시간 30분",
  "3~4시간", "40분");
- the D26 id key (기관코드|길명|시작지점명) is not unique: 우포늪생명길 from
  생태관 has four different courses. Ids are kept stable by
  collector/std_ids.py (state/std_ids.json); rows equal in every key field
  are one course, reported as duplicates.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .config import (
    APP_NAME_LIMIT,
    APP_REGION_LIMIT,
    PAGE_SIZE,
    STD_COURSE_LIST,
    STD_MAX_PAGES,
    STD_SOURCE_URL,
    STD_SUCCESS_CODE,
)
from .durunubi import Page, load_json, safe_code
from .errors import CallFailed
from .http_client import ApiClient
from .records import Address, Course, RecordInvalid
from .regions import PROVINCES
from .std_ids import BASE_PARTS, course_id, key_text
from .textclean import clean_text

SOURCE = "std"
OPERATION = "stretTursmInfo"

Row = Dict[str, Any]
Log = Callable[[str], None]

_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PHONE = re.compile(r"^[0-9][0-9\-() ~,]{2,39}$")
_DISTANCE = re.compile(r"^(?:약\s*)?(\d{1,4}(?:\.\d+)?)\s*(?:km|㎞|킬로미터)?$", re.IGNORECASE)
_HM = r"(?:(\d{1,2}(?:\.\d+)?)\s*시간)?\s*(?:(\d{1,3})\s*분)?"
_TIME_PART = re.compile(r"^" + _HM + r"$")
_RANGE = re.compile(r"^(\d{1,2}(?:\.\d+)?)\s*[~\-–]\s*(\d{1,2}(?:\.\d+)?)\s*(시간|분)$")
_TIME_NOISE = re.compile(r"^(?:총|약)\s*|\s*(?:내외|정도|소요)$")
_CITY = re.compile(r"^[가-힣]{1,6}[시군구]$")


# --- list pages -------------------------------------------------------------


def _items(raw: Any) -> Tuple[Row, ...]:
    if raw in ("", None):
        return ()
    rows = raw.get("item") if isinstance(raw, dict) else raw
    rows = [rows] if isinstance(rows, dict) else rows
    if rows in ("", None):
        return ()
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise CallFailed(OPERATION, "unexpected items", retryable=False)
    return tuple(rows)


def decode_page(body: bytes) -> Page:
    """One list page. Never echoes `resultMsg` or any other body text."""
    document = load_json(OPERATION, body)
    if isinstance(document, dict) and isinstance(document.get("response"), dict):
        document = document["response"]
    if not isinstance(document, dict):
        raise CallFailed(OPERATION, "unexpected document", retryable=False)
    header = document.get("header") if isinstance(document.get("header"), dict) else {}
    code = header.get("resultCode")
    if code != STD_SUCCESS_CODE:
        raise CallFailed(OPERATION, "result code", result_code=safe_code(code))
    result = document.get("body")
    if not isinstance(result, dict):
        return Page(items=(), total_count=None)
    total = result.get("totalCount")
    try:
        total_count = None if total is None else int(total)
    except (TypeError, ValueError):
        raise CallFailed(OPERATION, "bad totalCount", retryable=False) from None
    return Page(items=_items(result.get("items")), total_count=total_count)


def fetch_all(client: ApiClient, page_size: int = PAGE_SIZE, max_pages: int = STD_MAX_PAGES) -> List[Row]:
    """Every row, page by page until `totalCount` rows are in; a page that
    comes back empty before that means the list is incomplete."""
    rows: List[Row] = []
    for page_no in range(1, max_pages + 1):
        params = (("pageNo", str(page_no)), ("numOfRows", str(page_size)), ("type", "json"))
        page = client.call(STD_COURSE_LIST, OPERATION, params, decode_page)
        if page.total_count is None:
            raise CallFailed(OPERATION, "no totalCount", retryable=False)
        rows.extend(page.items)
        if len(rows) >= page.total_count:
            return rows
        if not page.items:
            raise CallFailed(OPERATION, f"incomplete pages ({len(rows)} of {page.total_count})", retryable=False)
    raise CallFailed(OPERATION, "too many pages", retryable=False)


# --- values -------------------------------------------------------------------


def _hours_minutes(text: str) -> Optional[float]:
    match = _TIME_PART.match(text.strip())
    if not match or not any(match.groups()):
        return None
    hours, minutes = match.groups()
    return float(hours or 0) * 60 + int(minutes or 0)


def parse_duration_min(text: Any) -> Optional[int]:
    """Free text -> minutes: "1시간 30분" -> 90, "3~4시간" -> 240 (the
    larger end of a range), "40분" -> 40; anything else -> None."""
    if not isinstance(text, str):
        return None
    value = _TIME_NOISE.sub("", text.strip()).strip()
    if not value:
        return None
    match = _RANGE.match(value)
    if match:
        unit = 60 if match.group(3) == "시간" else 1
        minutes: Optional[float] = max(float(match.group(1)), float(match.group(2))) * unit
    elif "~" in value:
        ends = [_hours_minutes(part) for part in value.split("~")]
        minutes = None if len(ends) != 2 or None in ends else max(ends)  # type: ignore[type-var]
    else:
        minutes = _hours_minutes(value)
    return int(round(minutes)) if minutes else None


def parse_distance_km(text: Any) -> Optional[float]:
    """"3.7" / "3.7km" / "약 5 km" -> km; anything else -> None."""
    match = _DISTANCE.match(text.strip()) if isinstance(text, str) else None
    if not match:
        return None
    value = float(match.group(1))
    return value if math.isfinite(value) and value > 0 else None


def region_of(address: str) -> Optional[str]:
    """"서울특별시 양천구 …" -> "서울 양천구", "경기도 수원시 권선구 …" ->
    "경기 수원시" (the Durunubi `sigun` style), "세종특별자치시 …" ->
    "세종"; None when the address does not start with a province."""
    tokens = (address or "").split()
    if not tokens or tokens[0] not in PROVINCES:
        return None
    short = PROVINCES[tokens[0]]
    if len(tokens) > 1 and _CITY.match(tokens[1]):
        return f"{short} {tokens[1]}"
    return short


_FIELDS = ("stretLt", "reqreTime", "endSpotNm", "coursInfo")


def match_key(raw: Row) -> Tuple[str, ...]:
    """Base key (기관코드, 길명, 시작지점명) + the fields that tell rows of
    one base key apart; see collector/std_ids.py."""
    parts = ("insttCode", "stretNm", "beginSpotNm") + _FIELDS
    return tuple(key_text(raw.get(field)) for field in parts)


def _address(raw: Row, road_field: str, jibun_field: str) -> Optional[Address]:
    road, jibun = clean_text(raw.get(road_field)), clean_text(raw.get(jibun_field))
    return Address(road, jibun) if road or jibun else None


# --- rows -> courses ------------------------------------------------------------


def parse_row(raw: Any, course_id_value: str) -> Course:
    """One row (without coordinates yet). Messages name the field only."""
    if not isinstance(raw, dict):
        raise RecordInvalid("row is not an object")
    if not key_text(raw.get("insttCode")):
        raise RecordInvalid("empty insttCode")
    name = clean_text(raw.get("stretNm"))
    if not name or len(name) > APP_NAME_LIMIT or "\n" in name:
        raise RecordInvalid("bad stretNm")
    start = _address(raw, "beginRdnmadr", "beginLnmadr")
    if start is None:
        raise RecordInvalid("no start address")
    region = region_of(start.road) or region_of(start.jibun)
    if region is not None and len(region) > APP_REGION_LIMIT:
        region = None
    day = key_text(raw.get("referenceDate"))
    phone = key_text(raw.get("phoneNumber"))
    return Course(
        id=course_id_value,
        source=SOURCE,
        name=name,
        route_id=None,
        seq=None,
        region=region,
        distance_km=parse_distance_km(raw.get("stretLt")),
        duration_min=parse_duration_min(raw.get("reqreTime")),
        level=None,
        loop=False,  # no loop field in the source (D30)
        reservation=False,
        modified="",
        updated=day if _DAY.match(day) else None,
        gpx_url=None,
        summary=clean_text(raw.get("stretIntrcn")),
        description="",
        tour_info="",
        traveler_info="",
        via=clean_text(raw.get("coursInfo")),
        source_url=STD_SOURCE_URL,
        agency=clean_text(raw.get("institutionNm")),
        phone=phone if _PHONE.match(phone) else "",
        start_address=start,
        end_address=_address(raw, "endRdnmadr", "endLnmadr"),
        match_key=match_key(raw),
    )


@dataclass(frozen=True)
class ParsedRows:
    courses: Tuple[Course, ...]
    invalid: int
    duplicates: Tuple[str, ...]


def parse_rows(rows: Sequence[Any], log: Log) -> ParsedRows:
    """Valid courses in source order, the invalid count and the (base) ids
    of rows that repeat an earlier row in every key field (kept once, not
    invalid). Ids here are provisional — the D26 base id; the stable id
    comes from collector/std_ids.py when the source is located."""
    courses: Dict[Tuple[str, ...], Course] = {}
    duplicates: List[str] = []
    invalid = 0
    for position, raw in enumerate(rows, start=1):
        try:
            base = match_key(raw)[:BASE_PARTS] if isinstance(raw, dict) else ()
            course = parse_row(raw, course_id(*base))
        except RecordInvalid as error:
            invalid += 1
            log(f"warning: invalid std course #{position}: {error}")
            continue
        if course.match_key in courses:
            duplicates.append(course.id)
            log(f"info: std course #{position}: duplicate of an earlier row ({course.id}); kept once")
            continue
        courses[course.match_key] = course
    return ParsedRows(tuple(courses.values()), invalid, tuple(duplicates))
