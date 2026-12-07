"""Fixed settings for one collector run. No secrets live here."""

from __future__ import annotations

from datetime import timedelta, timezone
from pathlib import Path
from typing import Final, Mapping

SCHEMA_VERSION: Final = 1
KST: Final = timezone(timedelta(hours=9))

# Sources, in index order. `dnb` is the only source of data/index.json (the
# 1.0 contract) and a dnb failure stops the run; every other source goes only
# to data/index_v2.json and a failure there keeps its previous data.
# `std` (전국길관광정보표준데이터 15017321, plan A8) is a reserved switch: it
# has no collector yet and turning it on is a configuration error.
SOURCES: Final[Mapping[str, bool]] = {"dnb": True, "kfs": True, "std": False}
SOURCE_NAMES: Final[Mapping[str, str]] = {
    "dnb": "한국관광공사 두루누비 정보 서비스",
    "kfs": "산림청 숲서비스 및 둘레길 정보",
}
INDEX_V1_SOURCES: Final = ("dnb",)
DNB_SOURCE_URL: Final = "https://www.data.go.kr/data/15101974/openapi.do"
KFS_SOURCE_URL: Final = "https://www.data.go.kr/data/15158968/openapi.do"

# Durunubi (15101974).
DNB_BASE: Final = "https://apis.data.go.kr/B551011/Durunubi"
DNB_COURSE_LIST: Final = DNB_BASE + "/courseList"
DNB_ROUTE_LIST: Final = DNB_BASE + "/routeList"
DNB_COMMON_PARAMS: Final = (("MobileOS", "AND"), ("MobileApp", "trailwalkguide"), ("_type", "json"))
PAGE_SIZE: Final = 100
MAX_PAGES: Final = 20
SUCCESS_CODE: Final = "0000"

# 산림청 둘레길 (15158968): XML list; GPX comes as a zip on www.forest.go.kr.
KFS_COURSE_LIST: Final = "https://apis.data.go.kr/1400000/trailInfoService/getforestservice"
KFS_SUCCESS_CODE: Final = "00"
KFS_ROUTE_ID: Final = "kfs-r-jirisan"
KFS_ROUTE_NAME: Final = "지리산둘레길"
# Consecutive GPX tracks closer than this (end -> next start) are one line.
KFS_TRACK_JOIN_M: Final = 50.0
# Wall-clock budget for one run's kfs GPX downloads (the workflow job has 30
# minutes): when it is used up, the remaining kfs courses keep their previous
# line (or have none) until the next run. Durunubi has no budget.
KFS_GPX_BUDGET_SECONDS: Final = 300.0
# kfs has no change stamp: its GPX zips are downloaded again after this many
# days and compared by sha256.
KFS_GPX_REFETCH_DAYS: Final = 7
# A section whose intro, detail or via text has this word is closed
# (dulle_26 "2019년에 폐쇄") and is left out; it never counts as a lost row.
KFS_CLOSED_MARK: Final = "폐쇄"

# HTTP. Only these origins are ever requested; the key goes only to the API.
API_ORIGINS: Final = frozenset({("https", "apis.data.go.kr")})
DNB_GPX_ORIGINS: Final = frozenset({("https", "www.durunubi.kr")})
KFS_GPX_ORIGINS: Final = frozenset({("https", "www.forest.go.kr")})
GPX_ORIGINS: Final = DNB_GPX_ORIGINS | KFS_GPX_ORIGINS
GPX_PATH: Final = "/editImgUp.do"
KEY_PARAM: Final = "serviceKey"
TIMEOUT_SECONDS: Final = 30.0
RETRIES: Final = 2
BACKOFF_BASE_SECONDS: Final = 2.0
GPX_INTERVAL_SECONDS: Final = 1.0
MAX_API_BYTES: Final = 4 * 1024 * 1024
MAX_GPX_BYTES: Final = 5 * 1024 * 1024
# Zipped GPX (kfs): download cap, member count and declared unzipped total.
MAX_ZIP_BYTES: Final = MAX_GPX_BYTES
MAX_ZIP_MEMBERS: Final = 8
MAX_UNZIPPED_BYTES: Final = 20 * 1024 * 1024
USER_AGENT: Final = "trail-walk-data-collector/1 (+https://github.com/jinhom6225/trail-walk-data)"

# Geometry.
SIMPLIFY_TOLERANCE_M: Final = 5.0
COORD_DECIMALS: Final = 5
LINE_HASH_LENGTH: Final = 12
DETAIL_HASH_LENGTH: Final = 12
LINE_KM_DECIMALS: Final = 2
# Generous box around South Korea incl. Jeju, Ulleungdo and Dokdo
# (south, west, north, east); catches swapped lat/lon.
KOREA_BOX: Final = (32.0, 123.0, 39.9, 132.0)

# Run guards (템플릿 봉투 규칙): more than this share lost or invalid aborts.
MAX_DROP_RATIO: Final = 0.2
MAX_INVALID_RATIO: Final = 0.2

# Key.
KEY_ENV: Final = "DATA_GO_KR_SERVICE_KEY"
KEY_FILE: Final = Path.home() / ".secrets" / "datagokr" / "service_key"

# Repository layout.
INDEX_PATH: Final = Path("data") / "index.json"
INDEX_V2_PATH: Final = Path("data") / "index_v2.json"
COURSES_DIR: Final = Path("data") / "courses"
STATE_PATH: Final = Path("state") / "gpx.json"
