# trail-walk-data

Android 앱 **둘레길 지도**(`com.mjhlabs.trailwalkguide`)가 읽는 걷기길 데이터 저장소입니다.
GitHub Actions가 하루 1번(04:00 KST 예약, 실제 시작은 보통 몇 시간 늦음) 공공데이터포털 API에서
코스 목록과 GPX 경로를 받아 색인 파일과 코스별 선 파일을 만들어 이 저장소에 커밋합니다.

이 저장소와 앱은 공식 서비스가 아니며 한국관광공사·산림청 등 어떤 기관과도 관계가 없습니다.
현장 안내판과 공식 안내를 우선하세요.

- 출처: 한국관광공사 두루누비 정보 서비스 (공공데이터포털 15101974),
  https://www.data.go.kr/data/15101974/openapi.do
- 출처: 산림청 숲서비스 및 둘레길 정보 (공공데이터포털 15158968, 지리산둘레길 구간),
  https://www.data.go.kr/data/15158968/openapi.do — `data/index_v2.json`에만 들어갑니다.
- 전국길관광정보표준데이터(15017321, `std`)는 자리만 있고 꺼져 있습니다(`config.SOURCES["std"]`, plan A8).

## 앱이 읽는 파일

```
https://raw.githubusercontent.com/jinhom6225/trail-walk-data/main/data/index.json
https://raw.githubusercontent.com/jinhom6225/trail-walk-data/main/data/index_v2.json
https://raw.githubusercontent.com/jinhom6225/trail-walk-data/main/data/courses/<id>.json
```

- `data/index.json` — `schemaVersion` · `generatedAt` · `sources[]` · `routes[]` · `items[]`.
  성공한 회차마다 `generatedAt`이 새로 바뀝니다(앱의 48시간 "기준 자료" 표시 기준).
  **1.0 앱 계약 그대로 두루누비(`dnb`)만** 들어갑니다(다른 출처가 섞이면 1.0 앱이 파일을 버림).
- `data/index_v2.json` — 같은 봉투에 모든 출처(`dnb` + `kfs`). 항목마다 `detailHash`
  (코스 파일에서 `generatedAt`을 뺀 내용의 sha256 앞 12자리, 선 없는 코스의 캐시 키)가 더 붙습니다. 1.1 앱이 읽습니다.
- `data/courses/<id>.json` — 코스 하나의 선(Google encoded polyline, 정밀도 5)과 소개 글.
  내용이 바뀔 때만 다시 씁니다. 두루누비 코스는 `hasLine=false`면 이 파일이 없고,
  산림청 코스는 선이 없어도 파일이 있습니다(`polyline`·`pointCount`·`lineKm` = null, 소개·`via`(경유) 글).
- 데이터 계약(필드 뜻·단위)은 앱 설계 문서 `trail_walk_guide/research.md` §6-2
  "데이터 계약"이 기준입니다. 요약:
  - id `dnb-<crsIdx>`, 길 id `dnb-r-<routeIdx>`, 좌표 `[위도, 경도]` 소수 5자리,
    `bbox` = `[최소 위도, 최소 경도, 최대 위도, 최대 경도]`.
  - `distanceKm`·`durationMin`(분)·`level`(1·2·3)은 원천 값 그대로, `lineKm`은 단순화 전 GPX 길이.
  - `lineHash` = 인코딩된 polyline의 sha256 앞 12자리. 앱은 이 값으로 코스 파일 캐시를 갱신합니다.
  - `reservation` = 이름에 "예약노선"(DMZ 평화의 길 통제 구간).

## 수집 규칙

- 코스 목록·길 목록: 100건씩 빈 쪽이 나올 때까지 받고, 받은 건수가 `totalCount`와 다르면 실패.
- GPX: `state/gpx.json`의 `modifiedtime`·URL과 다른 코스만 다시 받습니다(1초에 1번, 실패 시 2번 재시도).
  원본 GPX는 커밋하지 않습니다. 받기에 실패하면 이전 선을 그대로 두고 다음 회차에 다시 받습니다.
- 두루누비 GPX는 첫 번째 `trk`만 씁니다(일부 파일에 같은 코스가 `trk` 두 개로 들어 있음). `wpt`는 무시합니다.
- 산림청 GPX: API의 `http://www.forest.go.kr/…_gpx.zip`을 `https`로 바꿔 받고(리다이렉트는 계속 거부, 키 안 보냄),
  zip(크기·멤버 수·풀린 크기 제한)에서 `.gpx` 하나만 꺼냅니다. 한 코스가 `trk` 여러 개로 나뉘어 있어,
  앞 트랙 끝과 다음 트랙 시작이 50m 이내면 이어 붙이고 그중 가장 긴 줄을 씁니다.
  원천에 변경 시각이 없어 7일(`KFS_GPX_REFETCH_DAYS`)마다 다시 받아 sha256으로 비교합니다(같으면 이전 선 유지).
  `state/gpx.json`의 산림청 항목에는 `fetched`(받은 날, UTC)·`last`(ok·failed·skipped)가 더 있습니다.
  받는 순서: 지난 회차에 시간 예산으로 건너뛴 코스 → 처음 받는 코스 → 오래전에 받은 코스 → 지난 회차에 실패한 코스.
- 산림청 GPX 받기에는 회차당 시간 예산(`KFS_GPX_BUDGET_SECONDS` = 300초)이 있습니다. 넘으면 남은 코스는
  받지 않고 이전 선(없으면 선 없음)을 그대로 둡니다(알림 ⚠️). 두루누비가 항상 먼저 처리되고 예산이 없습니다.
- 폐쇄 구간 제외(산림청): 경유 글(`dullegilvia`)에 "폐쇄"가 있거나, 소개·상세 소개의 한 문장에
  "폐쇄되었/폐쇄됐/폐쇄됨"과 "구간/길/코스"가 함께 있고 "일부·기간·임시·한시·철에"가 없으면 뺍니다
  (지금은 dulle_26 목아재–당재 "(2019년에 폐쇄)"). 알림·커밋 메시지에 id를 적고, 20% 규칙의 "줄어든 수"에는
  넣지 않습니다. 다만 폐쇄로 빠지는 행이 원천 행의 20%를 넘으면 산림청을 이번 회차에서 건너뜁니다(이전 자료 유지).
- 산림청 쪽에서 어떤 오류가 나도(인코딩·예상 못 한 예외 포함) 산림청만 건너뛰고 두루누비는 기록합니다.
  `index_v2.json`을 읽지 못한 회차에 산림청까지 실패하면 산림청 코스 파일·state를 지우지 않고 그대로 둡니다.
- zip 멤버는 무압축(stored)·deflate만 풉니다.
- 산림청 값: 이름 "지리산둘레길 {시작}–{도착}", `seq`·`level`·`updated` null, `loop`·`reservation` false,
  `region`은 소개 첫 문장의 "○○도 ○○군/시"(→ "경남 산청군"), `durationMin`은 "2~3"(시간) → 큰 값 × 60.
- 선 단순화: Douglas-Peucker 허용 오차 5m, 고도는 버립니다.
- 20% 규칙(출처별): 두루누비 코스 수가 이전보다 20% 넘게 줄거나 검증 탈락이 20%를 넘으면 이번 회차를 버리고
  (아무 파일도 쓰지 않음) 실패로 끝냅니다. 앱은 마지막 정상 자료를 그대로 씁니다.
  산림청 쪽이 API 실패·20% 규칙에 걸리면 산림청만 이전 자료(항목·코스 파일·state)를 그대로 두고
  두루누비는 정상 기록합니다(알림에 ⚠️).
- 바뀐 내용(새 코스·선 바뀜·정보 바뀜·사라짐)은 커밋 메시지와 Telegram 알림에 들어갑니다.

## 워크플로

- `.github/workflows/collect.yml` — 매일 04:00 KST + 수동 실행(`refresh_gpx`: GPX 모두 다시 받기,
  `force_fail`: 실패 알림 확인용). 테스트 → 수집 → `data/`·`state/`가 바뀌었을 때만 커밋 → Telegram.
- `.github/workflows/keepalive.yml` — 매주 월요일, 두 워크플로를 다시 켜서 60일 비활성 정지를 막습니다.

## 필요한 Secret (저장소 Settings → Secrets and variables → Actions)

| 이름 | 용도 |
|---|---|
| `DATA_GO_KR_SERVICE_KEY` | 공공데이터포털 서비스키(디코딩 키). Collect 단계에서만 씁니다. |
| `TELEGRAM_BOT_TOKEN` | 수집 결과 알림 봇 토큰 (없으면 알림만 꺼짐) |
| `TELEGRAM_CHAT_ID` | 알림 받을 채팅 id (없으면 알림만 꺼짐) |

## 로컬에서

저장소 루트에서 실행합니다. Python 3.12, 표준 라이브러리만 씁니다.

```sh
python3.12 -m unittest discover -s collector/tests -t .   # 네트워크 없이 (소켓 차단)
python3.12 -m collector.collect                             # 실제 수집 (API 약 6회 + 바뀐 GPX)
```

- 서비스키는 환경 변수 `DATA_GO_KR_SERVICE_KEY`, 없으면 `~/.secrets/datagokr/service_key`에서 읽습니다.
  키는 출력·파일·커밋 어디에도 남기지 않습니다.
- 종료 코드: 0 성공, 1 20% 규칙으로 중단, 2 설정 오류(키 없음), 3 API 호출 실패, 4 예기치 않은 오류.
  1·2·3이면 아무 파일도 쓰지 않습니다.
- 테스트 입력은 `collector/tests/fixtures/real/`의 실측 응답(서비스키 제거)이고,
  `fixtures/hand/`는 오류 경로용 손 fixture입니다.
