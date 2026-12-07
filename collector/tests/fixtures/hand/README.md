Hand-made fixtures for error paths only (timeouts are simulated in code).
Every normal-path test uses the real responses in `../real/`.

- `api_result_code_22.json` — JSON body with a failing resultCode.
- `api_gateway_error.xml` — data.go.kr gateway error body (XML even with `_type=json`).
- `gpx_truncated.gpx` — GPX cut off in the middle of a track.
- `gpx_doctype.gpx` — GPX with a DOCTYPE/ENTITY (must be refused before parsing).
- `gpx_wpt_only.gpx` — waypoints but no track points.

Juso (행정안전부 도로명주소 API, plan A8) — **hand-made, not recorded**: no
juso key existed on 2026-12-07. Shapes follow the public developer docs on
business.juso.go.kr (`results.common.errorCode` "0" = success, rows in
`results.juso[]`, all values strings). Codes and coordinates are plausible
but invented. Re-record real responses once the keys exist and replace these.

- `juso_search_hit.json` — 도로명주소 검색 API (`addrLinkApi.do`), one row.
- `juso_search_empty.json` — search with no result (`totalCount` "0").
- `juso_coord_hit.json` — 좌표제공 API (`addrCoordApi.do`), `entX`/`entY` in UTM-K.
- `juso_error_E0001.json` — key refused.
- `juso_error_E0007.json` — too many requests in a short time.
