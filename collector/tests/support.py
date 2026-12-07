"""Shared test helpers: real fixtures, a fake Durunubi server and a runner."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Union

from collector import collect
from collector.config import KEY_ENV
from collector.errors import CallFailed
from collector.geocode import district_of
from collector.http_client import RawResponse

FIXTURES = Path(__file__).resolve().parent / "fixtures"
REAL = FIXTURES / "real"
HAND = FIXTURES / "hand"

FAKE_KEY = "FAKE+KEY/abc==SECRET123"
FAKE_JUSO_SEARCH_KEY = "JUSO+SEARCH/def==SECRET456"
FAKE_JUSO_COORD_KEY = "JUSO+COORD/ghi==SECRET789"
JUSO_ENV = {"JUSO_SEARCH_KEY": FAKE_JUSO_SEARCH_KEY, "JUSO_COORD_KEY": FAKE_JUSO_COORD_KEY}
STD_LIST_PATH = "/openapi/tn_pubr_public_stret_tursm_info_api"
NO_KEY_FILE = Path("/nonexistent/trail-walk-data/service_key")
GPX_NAMES = ("dnb_gpx_cycle.gpx", "dnb_gpx_dmz.gpx", "dnb_gpx_file2025.gpx", "dnb_gpx_short.gpx")
KFS_ZIP_NUMBERS = ("1070", "1210", "1220")
KFS_LIST_PATH = "/1400000/trailInfoService/getforestservice"
# Real kfs list (2026-12-07): 26 rows, 22 with a GPX zip URL. dulle_26 says
# "2019년에 폐쇄" and is dropped as closed, so a run publishes 25 kfs
# courses, 21 of them with a GPX file to download.
KFS_ROWS, KFS_ROWS_WITH_GPX = 26, 22
KFS_CLOSED = ("kfs-dulle_26",)
KFS_TOTAL, KFS_WITH_GPX = 25, 21
FIRST_RUN_AT = "2026-11-07T04:10:00+09:00"
SECOND_RUN_AT = "2026-11-08T04:10:00+09:00"
# The app template envelope parser accepts UTC "Z" timestamps only.
FIRST_RUN_UTC = "2026-11-06T19:10:00Z"
SECOND_RUN_UTC = "2026-11-07T19:10:00Z"

Outcome = Union[RawResponse, BaseException]


def real_bytes(name: str) -> bytes:
    return (REAL / name).read_bytes()


def hand_bytes(name: str) -> bytes:
    return (HAND / name).read_bytes()


def load_loose(name: str) -> dict:
    return json.loads(real_bytes(name).decode("utf-8"), strict=False)


def real_courses() -> List[dict]:
    items: List[dict] = []
    for page in (1, 2):
        items.extend(load_loose(f"dnb_course_list_p{page}.json")["response"]["body"]["items"]["item"])
    return items


def real_routes() -> List[dict]:
    return list(load_loose("dnb_route_list.json")["response"]["body"]["items"]["item"])


def real_kfs_rows() -> List[Dict[str, str]]:
    """The saved kfs XML page as rows of element name -> text."""
    root = ET.fromstring(real_bytes("kfs_course_list_p1.xml"))
    return [{child.tag: child.text or "" for child in item} for item in root.iter("item")]


def kfs_page_body(rows: Sequence[Dict[str, str]], page: int, size: int, total: int, code: str = "00") -> bytes:
    """A kfs list page shaped like the real one, from (real) rows."""
    root = ET.Element("response")
    header = ET.SubElement(root, "header")
    ET.SubElement(header, "resultCode").text = code
    ET.SubElement(header, "resultMsg").text = "NORMAL SERVICE."
    body = ET.SubElement(root, "body")
    items = ET.SubElement(body, "items")
    for row in rows:
        item = ET.SubElement(items, "item")
        for name, text in row.items():
            ET.SubElement(item, name).text = text
    for name, value in (("numOfRows", size), ("pageNo", page), ("totalCount", total)):
        ET.SubElement(body, name).text = str(value)
    return b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + ET.tostring(root, encoding="utf-8")


def real_std_rows() -> List[dict]:
    return list(json.loads(real_bytes("std_list_p1.json"))["body"]["items"]["item"])


def std_page_body(rows: Sequence[dict], page: int, total: int, code: str = "00") -> bytes:
    """A std list page shaped like the real one (no `response` wrapper)."""
    document = {
        "header": {"resultCode": code, "resultMsg": "NORMAL SERVICE."},
        "body": {"items": {"item": list(rows)}, "numOfRows": 100, "pageNo": page, "totalCount": total},
    }
    return json.dumps(document, ensure_ascii=False).encode("utf-8")


def _digits(text: str, count: int) -> str:
    return str(int(hashlib.sha256(text.encode("utf-8")).hexdigest(), 16))[:count]


@dataclass
class FakeJuso:
    """Answers the juso search and coordinate APIs in the documented JSON
    shape (hand-made, see fixtures/hand/README.md). Every keyword that
    starts with a province is found, at a stable point in Korea derived from
    the keyword; `missing` keywords have no result, `failing` keywords fail
    like a network error, `error` answers every call."""

    missing: set = field(default_factory=set)
    failing: set = field(default_factory=set)
    error: Optional[Outcome] = None
    coord_override: Optional[tuple] = None

    def __call__(self, url: str) -> Outcome:
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        if self.error is not None:
            return self.error
        if parts.path == "/addrlink/addrLinkApi.do":
            return self.search(query["keyword"])
        if parts.path == "/addrlink/addrCoordApi.do":
            return self.coord(query)
        raise AssertionError("unexpected juso path " + parts.path)

    def search(self, keyword: str) -> Outcome:
        if keyword in self.failing:
            return CallFailed("jusoSearch", "request failed (timeout)")
        document = json.loads(hand_bytes("juso_search_hit.json"))
        if keyword in self.missing:
            document = json.loads(hand_bytes("juso_search_empty.json"))
        else:
            row = document["results"]["juso"][0]
            row.update(siNm=keyword.split()[0], sggNm=district_of(keyword), admCd=_digits("a" + keyword, 10).ljust(10, "1"),
                       rnMgtSn=_digits(keyword, 12).ljust(12, "1"), buldMnnm=str(1 + int(_digits("b" + keyword, 3))))
        return RawResponse(200, json.dumps(document, ensure_ascii=False).encode("utf-8"))

    def coord(self, query: Dict[str, str]) -> Outcome:
        document = json.loads(hand_bytes("juso_coord_hit.json"))
        key = query["rnMgtSn"] + query["buldMnnm"]
        x, y = self.coord_override or (900_000 + int(_digits("x" + key, 5)) * 2, 1_700_000 + int(_digits("y" + key, 5)) * 3)
        document["results"]["juso"][0].update(entX=f"{x:.4f}", entY=f"{y:.4f}")
        return RawResponse(200, json.dumps(document).encode("utf-8"))


def default_kfs_zip(url: str) -> bytes:
    """The real zip for its number, else a stable real zip (by URL hash)."""
    for number in KFS_ZIP_NUMBERS:
        if url.endswith(f"/{number}_gpx.zip"):
            return real_bytes(f"kfs_gpx_{number}.zip")
    index = int(hashlib.sha256(url.encode("utf-8")).hexdigest()[:8], 16) % len(KFS_ZIP_NUMBERS)
    return real_bytes(f"kfs_gpx_{KFS_ZIP_NUMBERS[index]}.zip")


def page_body(chunk: Sequence[dict], page: int, total: int) -> bytes:
    body = {
        "items": {"item": list(chunk)} if chunk else "",
        "numOfRows": len(chunk),
        "pageNo": page,
        "totalCount": total,
    }
    document = {"response": {"header": {"resultCode": "0000", "resultMsg": "OK"}, "body": body}}
    return json.dumps(document, ensure_ascii=False).encode("utf-8")


def default_gpx(url: str) -> bytes:
    """A stable real GPX file for any course URL (round robin by URL hash)."""
    index = int(hashlib.sha256(url.encode("utf-8")).hexdigest()[:8], 16) % len(GPX_NAMES)
    return real_bytes(GPX_NAMES[index])


@dataclass
class FakeDurunubi:
    """Answers courseList/routeList pages from item lists and GPX URLs from
    the real GPX fixtures. `gpx` overrides single URLs (bytes or error).

    Also answers the kfs (산림청) list from the real rows and its GPX zips
    from the real zips; `kfs_gpx` overrides single zip URLs; the std list
    from the real std page (100 rows) and the juso geocoder (`FakeJuso`)."""

    courses: List[dict] = field(default_factory=real_courses)
    routes: List[dict] = field(default_factory=real_routes)
    gpx: Dict[str, Outcome] = field(default_factory=dict)
    total: Optional[int] = None
    api_error: Optional[Outcome] = None
    gpx_error: Optional[Outcome] = None
    kfs_rows: List[Dict[str, str]] = field(default_factory=real_kfs_rows)
    kfs_total: Optional[int] = None
    kfs_error: Optional[Outcome] = None
    kfs_gpx: Dict[str, Outcome] = field(default_factory=dict)
    std_rows: List[dict] = field(default_factory=real_std_rows)
    std_total: Optional[int] = None
    std_error: Optional[Outcome] = None
    juso: FakeJuso = field(default_factory=FakeJuso)

    def __call__(self, url: str) -> Outcome:
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        if parts.netloc == "api.data.go.kr" and parts.path == STD_LIST_PATH:
            if self.std_error is not None:
                return self.std_error
            page, size = int(query["pageNo"]), int(query["numOfRows"])
            total = len(self.std_rows) if self.std_total is None else self.std_total
            return RawResponse(200, std_page_body(self.std_rows[(page - 1) * size : page * size], page, total))
        if parts.netloc == "business.juso.go.kr":
            return self.juso(url)
        if parts.netloc == "apis.data.go.kr" and parts.path == KFS_LIST_PATH:
            if self.kfs_error is not None:
                return self.kfs_error
            page, size = int(query["pageNo"]), int(query["numOfRows"])
            total = len(self.kfs_rows) if self.kfs_total is None else self.kfs_total
            return RawResponse(200, kfs_page_body(self.kfs_rows[(page - 1) * size : page * size], page, size, total))
        if parts.netloc == "www.forest.go.kr":
            if url in self.kfs_gpx:
                return self.kfs_gpx[url]
            return RawResponse(200, default_kfs_zip(url))
        if parts.netloc == "apis.data.go.kr":
            if self.api_error is not None:
                return self.api_error
            rows = self.courses if parts.path.endswith("/courseList") else self.routes
            total = self.total if (self.total is not None and rows is self.courses) else len(rows)
            page, size = int(query["pageNo"]), int(query["numOfRows"])
            return RawResponse(200, page_body(rows[(page - 1) * size : page * size], page, total))
        if parts.netloc == "www.durunubi.kr":
            if url in self.gpx:
                return self.gpx[url]
            if self.gpx_error is not None:
                return self.gpx_error
            return RawResponse(200, default_gpx(url))
        raise AssertionError("unexpected host " + parts.netloc)


class FakeTransport:
    def __init__(self, handler: Callable[[str], Outcome]) -> None:
        self.handler = handler
        self.calls: List[str] = []
        self.operations: List[str] = []

    def get(self, url: str, *, operation: str, timeout: float, max_bytes: int) -> RawResponse:
        self.calls.append(url)
        self.operations.append(operation)
        outcome = self.handler(url)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def hosts(self) -> List[str]:
        return [urllib.parse.urlsplit(url).netloc for url in self.calls]


class FakeClock:
    """Monotonic clock that moves only when the code sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: List[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@dataclass
class RunResult:
    code: int
    out: str
    transport: FakeTransport
    commit_message: str
    notice: str

    @property
    def text(self) -> str:
        return "\n".join((self.out, self.commit_message, self.notice))


def run_collect(
    repo: Path,
    server: Optional[Callable[[str], Outcome]] = None,
    *,
    args: Sequence[str] = (),
    env: Optional[Dict[str, str]] = None,
    now: str = FIRST_RUN_AT,
    transport=None,
) -> RunResult:
    fake = transport or FakeTransport(server or FakeDurunubi())
    clock = FakeClock()
    out = io.StringIO()
    message_file = repo.parent / (repo.name + "-commit.txt")
    notice_file = repo.parent / (repo.name + "-notice.txt")
    for path in (message_file, notice_file):
        if path.exists():
            path.unlink()
    code = collect.run(
        ["--repo", str(repo), "--commit-message-file", str(message_file), "--notice-file", str(notice_file), *args],
        env={KEY_ENV: FAKE_KEY} if env is None else env,
        transport=fake,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        now=lambda: datetime.fromisoformat(now),
        out=out,
        key_file=NO_KEY_FILE,
    )
    read = lambda path: path.read_text(encoding="utf-8") if path.exists() else ""  # noqa: E731
    return RunResult(code, out.getvalue(), fake, read(message_file), read(notice_file))


@contextlib.contextmanager
def temp_repo() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp) / "repo"
        repo.mkdir()
        yield repo


def snapshot(root: Path) -> Dict[str, bytes]:
    """Every file under `root` (relative path -> bytes)."""
    if not root.exists():
        return {}
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}
