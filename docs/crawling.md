# 예의 있는 수집(Polite Crawling) 설계 및 요청 패턴

## 핵심 원칙

1. **요청 수는 사용자 수($N$)와 무관해야 한다.**
   - 공지 수집은 사용자별로 반복하지 않고, **실행당 게시판 1회**만 수행한 뒤 수집된 공지를 모든 사용자에게 공유한다.
   - 사용자가 1명이든 1,000명이든 건국대학교 서버에 도달하는 요청 수는 게시판 수($B$)와 신규·수정 공지 수에만 비례한다($O(B)$).
2. **현재 이하의 서버 부담만 준다.**
   - 같은 호스트 동시 요청 수와 최소 요청 간격을 제한해 순간 버스트를 없앤다.
   - `robots.txt`를 준수하고 결과를 캐시한다.
   - RSS는 `ETag` / `Last-Modified` 조건부 요청(`304 Not Modified`)으로 변경 없는 피드의 본문 전송을 생략한다.
   - 상세 본문과 첨부파일은 SHA-256 해시 기반 캐시로 이미 내려받은 자원을 다시 받지 않는다.
3. **부분 장애와 사이트 구조 변경에 튼튼하게 대응한다.**
   - 5xx·타임아웃만 지수 백오프+지터로 재시도하고, 4xx는 재시도하지 않는다.
   - 게시판별 서킷 브레이커로 연속 실패 게시판을 일정 시간 건너뛴다.
   - 한 게시판의 실패가 다른 게시판 수집을 막지 않는다.
   - RSS 파싱 실패·빈 피드·HTML/RSS 구조 변경 시 운영자에게 알릴 수 있는 구조화 이벤트(`CrawlerEvent`)를 반환한다.

---

## 현재 요청 패턴 집계

`config.yaml` 기준 전체 게시판은 11개이며 **활성 게시판은 8개**다(비활성 3개: 취창업공지 236, 입찰공고공지 239, 채용공지 243).

### 호스트별 활성 게시판 분포

| 호스트 | 활성 게시판 수 | 게시판 |
| --- | ---: | --- |
| `www.konkuk.ac.kr` | 6 | 학사공지(234), 장학공지(235), 국제교류(237), 학생생활(238), 일반공지(240), 학사서식공지(247) |
| `kuinc.konkuk.ac.kr` | 1 | 대학일자리플러스(4083) |
| `cse.konkuk.ac.kr` | 1 | 컴퓨터공학부(775) |
| **합계** | **8** | **호스트 3개, 활성 게시판 8개** |

### 단계별 요청 수 (매시간 1회, 일 24회 실행 기준)

| 수집 단계 | 기존 동작 | 기존 요청 수 (실행당 / 일간) | 개선 후 동작 | 개선 후 요청 수 (실행당 / 일간) |
| --- | --- | --- | --- | --- |
| **게시판 RSS** (`fetch_all_feeds_detailed`) | 활성 8개 무제한 병렬 GET (`www.konkuk.ac.kr` 동시 6회 버스트), 매번 전체 200 수신, 429·비RSS도 최대 3회 재시도 | 8회 / **192회** (장애 재시도 시 추가) | 호스트당 동시 2개·최소 0.5초 간격, `If-None-Match`/`If-Modified-Since`로 304 처리, 연속 실패 시 서킷 브레이커로 건너뜀, 5xx·타임아웃만 재시도 | ≤ 8회 / **≤ 192회** (대부분 304 본문 0B, 서킷 열림 시 0회) |
| **신규 공지 상세 본문** (`enrich_articles_with_body`) | 신규·재시도 공지마다 GET (`MAX_CONCURRENT_BODY_FETCHES=8`), 캐시 없음 | 보통 0~5회 / **약 10~30회** | 호스트당 동시 2개·최소 0.5초 간격, 실행 내 동일 URL 중복 제거, `ContentCache` 적중 시 0회 | 신규 미캐시 공지당 1회 / **캐시 적중 시 0회** |
| **6시간 주기 수정 감지** (`detail_refresh_*`) | 6시간마다 최근 14일·고정 공지 최대 30건 무조건 GET (`detail_refresh_max_articles=30`) | 주기당 최대 30회 / **일 최대 120회** | `refresh_keys` 대상에 `If-None-Match`/`If-Modified-Since` 조건부 요청 적용(304 시 본문 재전송 없음), 호스트당 동시 2개·간격 제어로 버스트 완화 | 주기당 ≤ 30회 (304 시 본문 0B, 버스트 제거) |
| **첨부·이미지** (`download_attachment` / `download_bytes`) | 1차 AI가 `attachment_need=required`로 판정한 공지만 다운로드(이미지 최대 6개 + 첨부), 캐시 없음 | 필요 공지당 1~6+회 / 재분석 시 중복 다운로드 | SHA-256 해시 기반 `ContentCache`로 이미 받은 첨부·이미지 재사용, 호스트당 동시 2개·간격 제어 | 최초 1회만 다운로드 / **재사용 시 0회** |
| **`robots.txt` 확인** (`RobotsChecker`) | 미확인 | 0회 | 호스트별 24시간 메모리 캐시 (3개 호스트) | 실행당 0~3회 / **일 3회** |
| **SSL 점검** (`check_ssl_health`) | `ssl_verify: false`일 때만 `base_url` 1회 GET | 기본(`true`) **0회** | 동일 (기본 `true` 시 0회) | 기본 **0회** |
| **수동 점검 도구** (`scripts/check_feeds.py`) | `urllib.request`로 11개 피드 + 최신글 상세 무제한 연속 요청, `--scan-konkuk` 범위 상한·간격 없음 | 수동 실행 시 22회+ / 스캔 시 무제한 | `net.py` 경유(SSRF·`robots.txt`·속도 제한·재시도 적용), `--scan-konkuk` 최대 50개 상한 | 수동 실행 시 동일하되 속도·범위 안전 상한 보장 |

> **일일 합계 요약 (사용자 수 $N$과 무관)**
> - 평시 기준: RSS ≤ 192회(변경 없는 시간대는 `304 Not Modified`), 신규 상세 10~30회, 6시간 수정 감지 ≤ 120회(조건부 요청 적용), `robots.txt` 3회, 첨부는 최초 1회 다운로드 후 캐시 재사용.
> - 다중 사용자 확장 시: 수집 계층이 저장소에 적재한 결과를 사용자별 필터·알림이 읽으므로, 사용자 수가 늘어도 학교 서버 요청 수는 증가하지 않는다.

---

## 예의 있는 수집 제어 (`net.py`, `feeds.py`)

### 1. 명확한 User-Agent

브라우저 위장(`Mozilla/5.0`)을 제거하고 봇 이름과 저장소 주소만 명시한다(개인 연락처 미포함).

```text
User-Agent: ku-notice-monitor/1.0 (+https://github.com/jaylee1020/ku-notice-monitor)
```

### 2. 호스트별 동시 요청 제한 및 최소 간격 (`HostRateLimiter`)

- 기본 동시성: 같은 호스트 최대 **2개** (`DEFAULT_MAX_CONCURRENT_PER_HOST = 2`)
- 기본 최소 간격: 같은 호스트 요청 시작 간 **0.5초** (`DEFAULT_MIN_REQUEST_INTERVAL_SECONDS = 0.5`)
- 서로 다른 호스트(`www.konkuk.ac.kr`, `kuinc.konkuk.ac.kr`, `cse.konkuk.ac.kr`)는 독립적으로 제어되어 한 호스트 대기가 다른 호스트를 막지 않는다.

### 3. `robots.txt` 준수 및 캐시 (`RobotsChecker`)

- 요청 전 해당 origin의 `/robots.txt`를 확인하고 `urllib.robotparser.RobotFileParser`로 `DEFAULT_USER_AGENT` 허용 여부를 검사한다.
- 조회 결과는 호스트별 24시간(`DEFAULT_ROBOTS_CACHE_TTL_SECONDS`) 캐시하며, 동시 요청이 겹쳐도 호스트별 락으로 `/robots.txt`를 1회만 요청한다.
- 허용되지 않는 경로는 요청하지 않고 `RobotsDisallowedError` 또는 `robots_disallowed` 이벤트를 반환한다.
- 4xx(`404` 등)는 RFC 9309에 따라 허용으로 캐시하고, 5xx·일시 오류는 짧은 TTL(5분)로 캐시한다.

### 4. RSS 조건부 요청 (ETag / Last-Modified · 304)

- `FeedStateStore`에 게시판별 `etag`, `last_modified`, 직전 성공 시 수집한 `cached_articles`를 저장한다.
- 다음 수집 시 `If-None-Match` / `If-Modified-Since` 헤더를 전송하고, 서버가 `304 Not Modified`를 응답하면 본문을 내려받지 않고 캐시된 공지 목록과 `FeedStatus(not_modified=True)`를 반환한다.

### 5. 해시 기반 상세 본문·첨부 캐시 인터페이스 (`ContentCache`)

- `ContentCache` 프로토콜은 URL 인덱스와 SHA-256 내용 해시 블롭을 분리한다(`get`, `get_by_hash`, `put`).
- 기본 구현체:
  - `MemoryContentCache`: 테스트·단일 실행 내 중복 제거
  - `FileContentCache(cache_dir)`: `blobs/<sha256>` + `index.json` 원자적 파일 저장(무결성 검증 포함)
- `download_bytes(..., cache=...)`, `download_attachment(..., cache=...)`, `enrich_articles_with_body(..., content_cache=...)`, `enrich_articles_with_body_detailed(..., content_cache=...)` 모두 저장 위치(`str | Path`) 또는 `ContentCache` 구현체를 함수 인자로 받는다.
- 일반 보강 요청은 캐시 적중 시 HTTP 요청을 생략하고, 6시간 수정 감지(`refresh_keys`)는 캐시된 `ETag`/`Last-Modified`로 조건부 요청해 `304`이면 캐시 HTML을 재사용한다.

---

## 장애 및 구조 변경 대응

### 1. 재시도 정책 (`is_retryable_http_error`, `compute_backoff_delay`)

- **재시도 대상**: HTTP **5xx** (`500..599`) 및 **타임아웃**(`TimeoutError`, `asyncio.TimeoutError`, `aiohttp.ServerTimeoutError`)만 최대 3회 재시도한다.
- **재시도 금지**: HTTP **4xx** (`400`, `401`, `403`, `404`, `429` 포함), `UnsafeUrlError`, `RobotsDisallowedError`, `FeedParseError`(비RSS·XML 파싱 실패), 크기 초과.
- **대기 전략**: 지수 백오프 + 지터 (`feeds.py`는 `tenacity.wait_exponential_jitter`, `net.py`는 equal jitter).

### 2. 게시판별 서킷 브레이커 (`BoardCircuitBreaker`)

- 게시판별로 연속 실패 횟수를 추적하며, 기본 **3회 연속 실패** 시 **30분**(`DEFAULT_CIRCUIT_COOLDOWN_SECONDS = 1800`) 동안 해당 게시판 요청을 건너뛴다.
- 쿨다운이 끝나면 다음 실행에서 1회 프로브(half-open)를 허용해 성공 시 즉시 복구하고, 실패 시 다시 쿨다운에 들어간다.
- 서킷 상태는 `FeedStateStore`에 직렬화되므로 단발성 CLI/스케줄 실행 간에도 유지된다.

### 3. 게시판 격리 및 운영자 알림 이벤트 (`CrawlerEvent`)

- 각 게시판은 독립적으로 수집되어 한 게시판의 타임아웃·파싱 실패·`robots.txt` 차단·서킷 열림이 다른 게시판을 막지 않는다.
- `FeedBatch.events`와 `EnrichmentResult.events`로 운영자 알림용 `CrawlerEvent`를 반환한다.

| 이벤트 `kind` | 발생 조건 |
| --- | --- |
| `rss_parse_error` | 비RSS HTML 응답, XML 구문 오류(`bozo`) |
| `empty_feed` | 유효한 RSS지만 게시물이 0건(센티널 제외). 직전 수집 건수가 1건 이상이었으면 `severity="error"` |
| `structure_changed` | RSS 항목의 링크 패턴(`/bbs/.../artclView`)이나 제목이 전면 불일치, 상세 페이지에서 본문·첨부 모두 미탐지, RSS 첨부 수 > 0인데 상세 첨부 0건 |
| `robots_disallowed` | `robots.txt` 정책으로 RSS 또는 상세 페이지 요청이 차단됨 |
| `circuit_open` | 연속 실패로 서킷 브레이커가 열렸거나 열린 상태라 게시판을 건너뜀 |

---

## SSRF 방어 불변 조건

모든 외부 HTTP 요청(RSS, 상세 페이지, 이미지, 첨부파일, `robots.txt`, `scripts/check_feeds.py`)은 `net.py`의 방어를 그대로 유지한다.

- **HTTPS 전용** 및 URL 사용자 정보(`user:pass@`) 금지
- **`konkuk.ac.kr` 화이트리스트**: 정확 일치 또는 하위 도메인(`*.konkuk.ac.kr`)만 허용 (`konkuk.ac.kr.evil.example` 차단)
- **공인 IP 검증**: IP 리터럴 및 DNS 해석 결과의 모든 주소가 공인 IP(`is_global`, IPv4-mapped IPv6 포함)여야 함
- **리디렉션 검증**: `allow_redirects=False`로 최대 3홉까지 홉마다 URL·호스트·IP·`robots.txt` 재검증
- **크기 제한**: 선언된 `Content-Length`와 실제 스트리밍 바이트 모두 상한(`MAX_FEED_SIZE`, `MAX_ARTICLE_HTML_SIZE`, `MAX_ATTACHMENT_SIZE`, `MAX_ROBOTS_TXT_SIZE`) 초과 시 즉시 중단

---

## 저장소 계층 연동 예시

추후 저장소 계층에서는 `FeedStateStore`와 `ContentCache` 프로토콜을 구현하거나 파일 경로를 넘겨 수집 계층에 바로 연결할 수 있다.

```python
batch = await fetch_all_feeds_detailed(
    config,
    state_store=feed_state_store,  # FeedStateStore 구현체 또는 JSON 파일 경로
    rate_limiter=limiter,
    robots_checker=robots,
)
enrichment = await enrich_articles_with_body_detailed(
    target_articles,
    config,
    content_cache=content_cache,   # ContentCache 구현체 또는 캐시 디렉터리 경로
    refresh_keys=refresh_keys,     # 6시간 주기 재확인 대상 key 집합
    rate_limiter=limiter,
    robots_checker=robots,
)
# 운영자 알림 대상 이상 이벤트
operator_events = [*batch.events, *enrichment.events]
```
