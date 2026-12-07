"""Address -> [lat, lon] with 행정안전부 도로명주소 API (juso) and a cache
(plan A8, D27; research §16-4 ①).

Per address (road-name first, then lot number): 검색 API
(`addrLinkApi.do`, `keyword`, 5 rows, the first in the same 시도/시군구)
-> its admCd / rnMgtSn / udrtYn / buldMnnm / buldSlno -> 좌표제공 API (`addrCoordApi.do`) -> `entX`/`entY`
in UTM-K -> WGS84 (collector/utmk.py), 5 decimals. Endpoints, parameters
and fields as in the business.juso.go.kr developer docs (checked
2026-12-07). The two APIs have separate keys.

`state/geocode.json` keeps every answer by normalised address:
`{lat, lon, method, date}` (method "road"/"jibun"; "none" with null lat/lon
for a definite "no such address", asked again after 30 days). A point is
asked again after 365 days and kept when that fails. Only a definite answer
is cached (search code 0 without rows, a keyword error, no row in the
query's 시도/시군구): network failures, system errors, unknown codes
(incl. E0010), hits or points that do not look as documented, refused keys
(E0001/E0014), "too many requests" (E0007), missing keys and the run's call
cap or time budget never are — so a juso outage never removes a course that
was located before. `state/geocode_overrides.json` (by hand) wins over all.
"""

from __future__ import annotations

import dataclasses
import json
import math
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Set, Tuple

from .config import (
    BACKOFF_BASE_SECONDS,
    COORD_DECIMALS,
    GEOCODE_REFRESH_DAYS,
    GEOCODE_BUDGET_SECONDS,
    GEOCODE_INTERVAL_SECONDS,
    GEOCODE_MAX_CALLS,
    GEOCODE_MAX_CONSECUTIVE_FAILURES,
    GEOCODE_RETRY_DAYS,
    JUSO_COORD_URL,
    JUSO_KEY_PARAM,
    JUSO_ORIGINS,
    JUSO_RETRIES,
    JUSO_SEARCH_URL,
    JUSO_SUCCESS_CODE,
    KOREA_BOX,
    TIMEOUT_SECONDS,
    UTMK_X_RANGE,
    UTMK_Y_RANGE,
)
from .errors import CallFailed
from .http_client import ApiClient, Transport
from .records import Address, Point
from .regions import short_province
from .textclean import clean_text
from .utmk import utmk_to_wgs84

SEARCH_OPERATION = "jusoSearch"
COORD_OPERATION = "jusoCoord"
METHODS = ("road", "jibun")
NO_RESULT_METHOD = "none"
# juso E0010: a keyword may have 40 Hangul or 80 Latin/digit characters
# (Hangul counted as 2 here, everything else as 1).
MAX_KEYWORD_WEIGHT = 80
# A house or lot number ("99", "1035-59", "산136") ends the searchable part.
_DISTRICT = re.compile(r"^[가-힣]{1,6}[시군구]$")
# Search rows asked for; the first one in the query's 시/군/구 is used.
SEARCH_ROWS = 5
_HOUSE_NUMBER = re.compile(r"^산?\d{1,5}(?:-\d{1,5})?$")
# Answers that stop all calls for the run: key refused or expired, too many
# requests. Other E-codes of the search API are about the keyword itself.
_STOP_CODES = frozenset({"E0001", "E0007", "E0014"})
# Search answers about the keyword itself (docs): a definite "no result".
# Every other code (including all coordinate-API codes and codes the docs do
# not list) is a failure that is never cached.
# E0010 (keyword too long) is not one of them: it is about our cleaning, so
# it is a failure and never cached.
_KEYWORD_CODES = frozenset({"E0005", "E0006", "E0008", "E0009", "E0011", "E0012", "E0013", "E0015"})
_SAFE_CODE = re.compile(r"^-?[0-9A-Z]{1,8}$")
_FIELDS = {
    "adm_cd": ("admCd", re.compile(r"^\d{10}$")),
    "rn_mgt_sn": ("rnMgtSn", re.compile(r"^\d{12}$")),
    "udrt_yn": ("udrtYn", re.compile(r"^[01]$")),
    "buld_mnnm": ("buldMnnm", re.compile(r"^\d{1,5}$")),
    "buld_slno": ("buldSlno", re.compile(r"^\d{1,5}$")),
}
_BRACKETS = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
_REFUSED_CHARS = re.compile(r"[%=<>\[\]()]")
_LOT_SUFFIX = re.compile(r"(\d)\s*번지")
_TRAILING = re.compile(r"[\s,.·/\-]+$")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

Log = Callable[[str], None]


class JusoRefused(CallFailed):
    """Juso refused the key or asked to slow down: no more calls this run."""

    def __init__(self, operation: str, code: str) -> None:
        super().__init__(operation, "refused", result_code=code, retryable=False)


@dataclass(frozen=True)
class CacheEntry:
    lat: Optional[float]
    lon: Optional[float]
    method: str
    date: str

    @property
    def point(self) -> Optional[Point]:
        return None if self.lat is None or self.lon is None else (self.lat, self.lon)


@dataclass(frozen=True)
class SearchHit:
    adm_cd: str
    rn_mgt_sn: str
    udrt_yn: str
    buld_mnnm: str
    buld_slno: str


# --- addresses -------------------------------------------------------------


def keyword_weight(text: str) -> int:
    return sum(2 if ord(ch) > 127 else 1 for ch in text)


def _cut_after_house_number(words: List[str]) -> List[str]:
    for index, word in enumerate(words):
        if index >= 2 and _HOUSE_NUMBER.match(word):
            return words[: index + 1]
    return words


def normalize_address(text: object) -> str:
    """The cache key and search keyword: whitespace collapsed, only the part
    before a "/" (a second address or a note such as "임의부락"), bracketed
    notes, "번지" and anything after the house/lot number dropped, a
    repeated word kept once. "" when the address does not start with a
    province or is still too long for juso (E0010)."""
    value = clean_text(text).replace("\n", " ")
    value = value.split("/", 1)[0]
    value = _BRACKETS.sub(" ", value)
    value = _REFUSED_CHARS.sub(" ", value)
    value = _LOT_SUFFIX.sub(r"\1", value)
    words = []
    for word in value.split():
        if not words or words[-1] != word:
            words.append(word)
    words = _cut_after_house_number(words)
    value = _TRAILING.sub("", " ".join(words))
    if len(words) < 2 or short_province(words[0]) is None or keyword_weight(value) > MAX_KEYWORD_WEIGHT:
        return ""
    return value


def province_of(address: str) -> Optional[str]:
    words = address.split()
    return short_province(words[0]) if words else None


def district_of(address: str) -> str:
    """The 시/군/구 part after the province ("수원시 권선구", "양천구"), ""
    when there is none (세종, or a short query)."""
    words = address.split()[1:3]
    parts = []
    for word in words:
        if not _DISTRICT.match(word):
            break
        parts.append(word)
    return " ".join(parts)


def _same_district(query: str, result: str) -> bool:
    if not query:
        return True
    if not result:
        return False
    return result == query or result.startswith(query + " ") or query.startswith(result + " ")


def _same_place(row: dict, province: Optional[str], district: str) -> bool:
    if province is not None and short_province(str(row.get("siNm", "")).strip()) != province:
        return False
    return _same_district(district, " ".join(str(row.get("sggNm", "")).split()))


# --- responses ----------------------------------------------------------------


def _unexpected(operation: str, reason: str) -> CallFailed:
    return CallFailed(operation, reason, retryable=False)


def _results(operation: str, body: bytes, no_result_codes: frozenset = frozenset()) -> Optional[list]:
    """The `juso` rows; None for a definite "no result" (code 0 without
    rows, or one of `no_result_codes`). Raises CallFailed — never cached —
    for anything else: broken bodies, system errors, unknown codes."""
    if body.startswith(b"\xef\xbb\xbf"):
        body = body[3:]
    try:
        document = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise CallFailed(operation, "not JSON") from None
    results = document.get("results") if isinstance(document, dict) else None
    common = results.get("common") if isinstance(results, dict) else None
    if not isinstance(common, dict):
        raise CallFailed(operation, "unexpected document")
    code = str(common.get("errorCode", "")).strip()
    safe = code if _SAFE_CODE.match(code) else "?"
    if code in _STOP_CODES:
        raise JusoRefused(operation, code)
    if code in no_result_codes:
        return None
    if code != JUSO_SUCCESS_CODE:
        # -999 (system error) may pass; anything else will not change on retry.
        raise CallFailed(operation, "result code", result_code=safe, retryable=code == "-999")
    rows = results.get("juso")
    if rows is None or rows == []:
        return None
    if not isinstance(rows, list) or not isinstance(rows[0], dict):
        raise _unexpected(operation, "unexpected rows")
    return rows


def _field(row: dict, name: str, pattern: re.Pattern) -> Optional[str]:
    value = row.get(name)
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value).strip()
    return text if pattern.match(text) else None


def decode_search(body: bytes, query: str) -> Optional[SearchHit]:
    """The first hit in the query's province and 시/군/구, or None when no
    hit is (a definite "not found"). A chosen hit whose codes are not what
    the docs promise is a failure (not cached)."""
    rows = _results(SEARCH_OPERATION, body, _KEYWORD_CODES)
    if rows is None:
        return None
    province, district = province_of(query), district_of(query)
    row = next((r for r in rows if isinstance(r, dict) and _same_place(r, province, district)), None)
    if row is None:
        return None
    values = {key: _field(row, name, pattern) for key, (name, pattern) in _FIELDS.items()}
    if any(value is None for value in values.values()):
        raise _unexpected(SEARCH_OPERATION, "unexpected hit")
    return SearchHit(**values)  # type: ignore[arg-type]


def decode_coord(body: bytes) -> Tuple[float, float]:
    """(entX, entY) in UTM-K metres. The codes come from a search hit, so a
    missing or unreadable point is a failure (not cached)."""
    rows = _results(COORD_OPERATION, body)
    if rows is None:
        raise _unexpected(COORD_OPERATION, "no coordinates")
    try:
        x, y = float(str(rows[0].get("entX")).strip()), float(str(rows[0].get("entY")).strip())
    except ValueError:
        raise _unexpected(COORD_OPERATION, "bad coordinates") from None
    (west, east), (south, north) = UTMK_X_RANGE, UTMK_Y_RANGE
    if not (math.isfinite(x) and math.isfinite(y) and west <= x <= east and south <= y <= north):
        raise _unexpected(COORD_OPERATION, "coordinates out of range")
    return x, y


def to_point(x: float, y: float) -> Optional[Point]:
    lat, lon = utmk_to_wgs84(x, y)
    south, west, north, east = KOREA_BOX
    if not (south <= lat <= north and west <= lon <= east):
        return None
    return (round(lat, COORD_DECIMALS), round(lon, COORD_DECIMALS))


# --- cache file -------------------------------------------------------------------


def _entry(value: object) -> Optional[CacheEntry]:
    if not isinstance(value, dict) or not isinstance(value.get("date"), str) or not _DAY.match(value["date"]):
        return None
    method, lat, lon = value.get("method"), value.get("lat"), value.get("lon")
    if method == NO_RESULT_METHOD and lat is None and lon is None:
        return CacheEntry(None, None, method, value["date"])
    if method not in METHODS or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (lat, lon)):
        return None
    south, west, north, east = KOREA_BOX
    if not (south <= lat <= north and west <= lon <= east):  # type: ignore[operator]
        return None
    return CacheEntry(float(lat), float(lon), method, value["date"])  # type: ignore[arg-type]


def load_cache(path: Path) -> Tuple[Dict[str, CacheEntry], Optional[str]]:
    """Entries and a warning. A missing file is empty; a broken one is
    ignored; a bad entry is skipped (that address is asked again)."""
    if not path.exists():
        return {}, None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        return {}, "state/geocode.json unreadable; addresses are geocoded again"
    entries: Dict[str, CacheEntry] = {}
    for address, value in raw.items():
        entry = _entry(value)
        if entry is not None:
            entries[str(address)] = entry
    skipped = len(raw) - len(entries)
    return entries, (f"state/geocode.json: {skipped} bad entries skipped" if skipped else None)


def _korea_point(lat: object, lon: object) -> Optional[Point]:
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (lat, lon)):
        return None
    south, west, north, east = KOREA_BOX
    if not (south <= lat <= north and west <= lon <= east):  # type: ignore[operator]
        return None
    return (round(float(lat), COORD_DECIMALS), round(float(lon), COORD_DECIMALS))  # type: ignore[arg-type]


def load_overrides(path: Path) -> Tuple[Dict[str, Point], Optional[str]]:
    """`state/geocode_overrides.json`: {address: {"lat", "lon"}} kept by
    hand for addresses juso gets wrong; wins over the cache and juso. Keys
    are normalised like any address; the collector never writes this file."""
    if not path.exists():
        return {}, None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        return {}, "state/geocode_overrides.json unreadable; no overrides used"
    overrides: Dict[str, Point] = {}
    for address, value in raw.items():
        key = normalize_address(address)
        point = _korea_point(value.get("lat"), value.get("lon")) if isinstance(value, dict) else None
        if key and point is not None:
            overrides[key] = point
    skipped = len(raw) - len(overrides)
    return overrides, (f"state/geocode_overrides.json: {skipped} bad entries skipped" if skipped else None)


def dumps_cache(entries: Mapping[str, CacheEntry]) -> str:
    data = {
        address: {"lat": entry.lat, "lon": entry.lon, "method": entry.method, "date": entry.date}
        for address, entry in sorted(entries.items())
    }
    return json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n"


# --- geocoder -----------------------------------------------------------------------


_FAILED = object()  # a call that did not get a definite answer


@dataclass(frozen=True)
class Limits:
    interval: float = GEOCODE_INTERVAL_SECONDS
    max_calls: int = GEOCODE_MAX_CALLS
    budget_seconds: float = GEOCODE_BUDGET_SECONDS
    max_failures: int = GEOCODE_MAX_CONSECUTIVE_FAILURES
    retry_days: int = GEOCODE_RETRY_DAYS
    refresh_days: int = GEOCODE_REFRESH_DAYS
    # The longest one juso call can take (every try timing out, plus the
    # backoff between tries): no call starts without this much budget left.
    worst_call_seconds: float = TIMEOUT_SECONDS * (JUSO_RETRIES + 1) + sum(
        BACKOFF_BASE_SECONDS * 2**attempt for attempt in range(JUSO_RETRIES))


class Geocoder:
    """Looks addresses up in the cache, and asks juso for the rest while it
    may (keys present, under the call cap and time budget, not stopped).
    `cache` is this run's working copy; the object lives for one run."""

    def __init__(
        self,
        search: Optional[ApiClient],
        coord: Optional[ApiClient],
        cache: Dict[str, CacheEntry],
        today: str,
        sleep: Callable[[float], None],
        monotonic: Callable[[], float],
        log: Log,
        limits: Limits = Limits(),
        overrides: Optional[Mapping[str, Point]] = None,
    ) -> None:
        self._search, self._coord = search, coord
        self.cache = cache
        self._today = today
        self._sleep, self._monotonic, self._log = sleep, monotonic, log
        self._limits = limits
        self._overrides: Dict[str, Point] = dict(overrides or {})
        self._started: Optional[float] = None
        self._last_call: Optional[float] = None
        self._failures = 0
        self._failed_now: Set[str] = set()
        self.calls = 0
        self.found = 0
        self.not_found = 0
        self.dirty = False
        self.stopped: Optional[str] = None if search and coord else "no keys"

    # -- public --------------------------------------------------------------

    def locate(self, address: Optional[Address]) -> Optional[Point]:
        """Road-name address first, then the lot-number address."""
        if address is None:
            return None
        for method, text in zip(METHODS, (address.road, address.jibun)):
            key = normalize_address(text)
            try:
                point = self._one(method, key)
            except Exception as error:  # noqa: BLE001 — one bad answer never drops the whole source
                self._failed_now.add(key)
                self._failed(f"unexpected error ({type(error).__name__})")
                continue
            if point is not None:
                return point
        return None

    def notice(self) -> str:
        line = f"주소 변환 호출 {self.calls} · 새 좌표 {self.found} · 못 찾음 {self.not_found}"
        if self.stopped == "no keys":
            return line + " · 키 없음, 저장된 좌표만 사용"
        if self.stopped is None:
            return line
        if self.stopped.startswith(("call cap", "time budget")):
            return f"{line} · {self.stopped} — 나머지는 다음 회차"
        return f"⚠️ {line} · 멈춤: {self.stopped} — 저장된 좌표만 사용"

    def summary(self) -> str:
        return (f"geocode: calls={self.calls} found={self.found} notFound={self.not_found} "
                f"cache={len(self.cache)} stopped={self.stopped or '-'}")

    def dumps(self) -> str:
        return dumps_cache(self.cache)

    # -- one address -----------------------------------------------------------

    def _fresh(self, entry: CacheEntry) -> bool:
        """A point younger than `refresh_days`, or a "not found" younger
        than `retry_days`, is not asked again."""
        try:
            age = (date.fromisoformat(self._today) - date.fromisoformat(entry.date)).days
        except ValueError:
            return False
        return age < (self._limits.refresh_days if entry.point is not None else self._limits.retry_days)

    def _one(self, method: str, address: str) -> Optional[Point]:
        if not address or address in self._failed_now:
            return None
        if address in self._overrides:
            return self._overrides[address]
        entry = self.cache.get(address)
        old_point = entry.point if entry is not None else None
        if entry is not None and self._fresh(entry):
            return old_point
        if self.stopped is not None:
            return old_point
        answer = self._ask(address)
        if answer is _FAILED:
            self._failed_now.add(address)
            return old_point
        point = answer  # type: ignore[assignment]
        if point is None and old_point is not None:
            # An address found before and "not found" now keeps its point
            # (asked again after `refresh_days`).
            self.cache[address] = CacheEntry(old_point[0], old_point[1], entry.method, self._today)  # type: ignore[union-attr]
            self.dirty = True
            self._failures = 0
            return old_point
        self.cache[address] = CacheEntry(point[0] if point else None, point[1] if point else None,
                                         method if point else NO_RESULT_METHOD, self._today)
        self.dirty = True
        self._failures = 0  # a definite answer for a whole address
        if point is None:
            self.not_found += 1
        else:
            self.found += 1
        return point  # type: ignore[return-value]

    def _ask(self, address: str) -> object:
        """A point, None (definitely no such address) or _FAILED."""
        assert self._search is not None and self._coord is not None
        params = (("currentPage", "1"), ("countPerPage", str(SEARCH_ROWS)), ("keyword", address),
                  ("resultType", "json"))
        hit = self._call(lambda: self._search.call(  # type: ignore[union-attr]
            JUSO_SEARCH_URL, SEARCH_OPERATION, params, lambda body: decode_search(body, address)))
        if hit is _FAILED or hit is None:
            return hit
        assert isinstance(hit, SearchHit)
        coord_params = (("admCd", hit.adm_cd), ("rnMgtSn", hit.rn_mgt_sn), ("udrtYn", hit.udrt_yn),
                        ("buldMnnm", hit.buld_mnnm), ("buldSlno", hit.buld_slno), ("resultType", "json"))
        xy = self._call(lambda: self._coord.call(  # type: ignore[union-attr]
            JUSO_COORD_URL, COORD_OPERATION, coord_params, decode_coord))
        if xy is _FAILED:
            return xy
        point = to_point(*xy)  # type: ignore[misc]
        if point is None:  # wrong axis order or coordinate system: never cached
            self._failed("point outside Korea")
            return _FAILED
        return point

    def _call(self, request: Callable[[], object]) -> object:
        if not self._may_call():
            return _FAILED
        self._wait_turn()
        try:
            # One counted call; the client may retry it once inside.
            self.calls += 1
            answer = request()
        except JusoRefused as error:
            self._stop(f"juso refused ({error.result_code})")
            return _FAILED
        except CallFailed as error:
            self._failed(error.describe())
            return _FAILED
        return answer

    def _failed(self, reason: str) -> None:
        self._failures += 1
        self._log(f"warning: geocode: {reason}")
        if self._failures >= self._limits.max_failures:
            self._stop("juso unavailable")

    def _may_call(self) -> bool:
        if self.stopped is not None:
            return False
        now = self._monotonic()
        if self._started is None:
            self._started = now
        if self.calls >= self._limits.max_calls:
            self._stop(f"call cap {self._limits.max_calls}")
        elif now - self._started + self._limits.worst_call_seconds > self._limits.budget_seconds:
            self._stop(f"time budget {self._limits.budget_seconds:g}s")
        return self.stopped is None

    def _wait_turn(self) -> None:
        if self._last_call is not None:
            wait = self._limits.interval - (self._monotonic() - self._last_call)
            if wait > 0:
                self._sleep(wait)
        self._last_call = self._monotonic()

    def _stop(self, reason: str) -> None:
        if self.stopped is None:
            self.stopped = reason
            self._log(f"warning: geocode stopped: {reason}; cache only for the rest of the run")


def make_geocoder(
    transport: Transport,
    keys: Optional[Tuple[str, str]],
    cache: Dict[str, CacheEntry],
    today: str,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
    log: Log,
    *,
    max_calls: int = GEOCODE_MAX_CALLS,
    budget_seconds: float = GEOCODE_BUDGET_SECONDS,
    worst_call_seconds: Optional[float] = None,
    overrides: Optional[Mapping[str, Point]] = None,
) -> Geocoder:
    """`keys` = (search key, coordinate key), or None for cache only."""
    search = coord = None
    if keys is not None:
        search = ApiClient(transport, keys[0], sleep, retries=JUSO_RETRIES, origins=JUSO_ORIGINS, key_param=JUSO_KEY_PARAM)
        coord = ApiClient(transport, keys[1], sleep, retries=JUSO_RETRIES, origins=JUSO_ORIGINS, key_param=JUSO_KEY_PARAM)
    limits = Limits(max_calls=max_calls, budget_seconds=budget_seconds)
    if worst_call_seconds is not None:
        limits = dataclasses.replace(limits, worst_call_seconds=worst_call_seconds)
    return Geocoder(search, coord, cache, today, sleep, monotonic, log, limits, overrides)
