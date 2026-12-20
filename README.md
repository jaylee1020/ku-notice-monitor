# 건대봇 v2

건국대학교 새 공지를 개인 텔레그램 대화로 보내는 경량 모니터링 봇이다. 외부 DB·큐 서버 없이 Python 프로세스 1개와 SQLite 파일 1개로 동작하며, `GEMINI_API_KEY` 없이도 로컬 규칙 기반으로 API 비용 0원으로 운영할 수 있다.

상세 셀프 호스팅, `systemd`/`cron` 예시, 백업·복구 런북, 헬스체크 및 트러블슈팅은 [docs/self-hosting.md](docs/self-hosting.md)를 참고한다.

## 텔레그램 명령어

| 명령어 | 설명 |
| --- | --- |
| `/start` | 최초 5단계 온보딩(`학과`·`학년`·`학적`·`관심사`·`한 줄 소개`). `[1/5]`~`[5/5]` 진행 표시, `이전`/`취소` 버튼, 단과대·학과 별칭 자동 인식을 지원한다. |
| `/profile` | 현재 프로필·구독 범위·제외 키워드·알림/방해 금지 요약 확인 및 수정. 기존 프로필 수정 시 현재 값을 보여주고 `유지` 버튼으로 건너뛸 수 있다. |
| `/search` | 저장된 공지 검색. 키워드, `게시판:`, `기간:`(예: `30일`, `2026-12-01~2026-12-19`) 필터와 페이지네이션을 지원한다. |
| `/digest` | 발송 방식 선택(즉시 알림 · 하루 요약 · 주간 요약). 예: `/digest weekly 월 9`는 매주 월요일 09시(KST)에 묶어 보낸다. |
| `/exclude` | 제외 키워드 관리. `/exclude`(목록·인라인 버튼), `/exclude 키워드1, 키워드2`(추가), `/exclude 삭제 <키워드>`, `/exclude 초기화`를 지원한다. |
| `/settings` | 일시정지/재개 및 방해 금지 시간대(KST) 설정. 예: `/settings 23-7`은 23시부터 익일 07시 직전까지 발송을 미룬다. |
| `/preview` | 현재 설정 기준 알림 카드 예시 보기. |
| `/stop` | 구독을 즉시 해지하고 운영 DB의 구버전 복사 테이블까지 해당 사용자 데이터를 삭제한다. 별도 백업과 원본은 변경하지 않는다. |
| `/help` | 명령어와 검색·설정 사용 방법 안내. |

일시정지 중 새 알림은 쌓이지 않으며, 기존 대기 건은 재개 시 발송한다. 알림 카드의 👍·👎는 본인 발송 건에만 기록하며 자동 학습하지 않는다.

## 실행과 검증

Python 3.12 또는 3.13, `uv 0.11.29`, Unix 환경에서 저장소 루트를 작업 디렉터리로 사용한다.

```sh
uv sync --locked --extra dev
uv run ruff check .
uv run mypy src scripts
uv run pytest --cov=ku_notice_monitor --cov-branch
uv run python scripts/load_test.py
```

부하 테스트 출력은 사용자 수, 모의 발송 건수, 매칭·저장 시간(초), 모의 전송까지 총 시간(초)이다. 인메모리 SQLite와 가상 시계를 사용하므로 실서비스의 디스크·네트워크 지연은 포함하지 않는다.

실행 시 환경변수로 `TELEGRAM_BOT_TOKEN`을 주입하고 `uv run ku-notice-monitor`를 실행한다. `.env` 파일은 자동으로 읽지 않는다([.env.example](.env.example) 참고). `DATABASE_PATH` 기본값은 `ku-v2.sqlite3`이며 프로필·발송 기록이 평문이므로 파일 권한 제한(`600`)과 정기 백업이 필요하다. 봇 토큰 하나에 long polling 프로세스 1개만 실행하며, 기존 웹훅이 있다면 전환 전에 별도로 제거한다.

## 기존 DB 이관

1. 구 프로세스를 멈추고 원본 DB와 별도 백업을 보관한다.
2. `uv run python scripts/migrate.py /path/service.sqlite3 /path/ku-v2.sqlite3`를 실행한다. SQLite `user_version` 1~5 원본과 WAL을 임시 복사한 뒤 SQLite 백업 API로 백업하고 그 경로를 출력한다. 동일 스냅샷 재시도에만 같은 대상을 쓰며, 리허설 이후 최종 이관은 새 파일로 진행한다. 탈퇴 처리된 대상은 개인정보 복원을 막기 위해 재이관을 거부한다.
3. [재가동 절차](docs/self-hosting.md#8-무손실-마이그레이션-체크리스트)에 따라 `verify_migration.py`로 원본과 대상을 대조하고 새 경로를 `DATABASE_PATH`로 지정한 뒤 `preflight.py --all-boards`를 실행한다.

전체 구 테이블을 복사하고 `people`에 사용자 상태·명시 프로필·구독 게시판·방해 금지를 옮긴다. 프로필을 다시 작성하면 새 학과 기반 범위를 사용한다. `receipts`는 개인별 발송 이력을 보존해 재발송을 막고, 구 outbox 대기 건(답장 제외)과 수집 기준선도 함께 이관한다. 기존 v200 DB는 연결 시 스키마 v201로 자동 무손실 마이그레이션된다.

## 처리 흐름과 운영 도구

- `crawl.py`: [boards.yaml](boards.yaml)의 활성 게시판 44개(`k2web_rss` 17, `k2web_list` 26, `itsp_list` 1)를 순회한 뒤 `CRAWL_INTERVAL_SEC`(기본 `900`초)만큼 대기한다. RFC-2822·점(`.`)·슬래시(`/`) 날짜 정규화, UTF-8/CP949 디코딩, 본문 보강 시 상세 페이지 오류 격리, 호스트별 robots 정책, 1초 이상 간격, 지수 백오프, 조건부 요청, 2MB 제한(리다이렉트 미추적)을 적용한다.
  - 수동 점검: `uv run python scripts/check_feeds.py [--board ID ...] [--scan-konkuk START-END] [--json] [URLS ...]`
- `select.py`: 게시판·글 번호당 최초 1회 분석하며, 제목이나 RSS 본문 지문이 바뀐 수정 공지는 `[수정]` 알림으로 별도 판정·통지한다. 1차 규칙 필터(학과·학년·학적·제외어·관심/주제군)를 통과한 후보만 선택적으로 Gemini Decision 2로 익명 프로필과 대조한다. 자유문장과 복잡한 지원 자격은 오판할 수 있으므로 마감·자격은 원문에서 확인한다.
- `search.py`: 저장된 공지(`posts`)를 키워드·게시판·기간 조건과 페이지네이션으로 검색한다.
- `store.py`: SQLite(스키마 v201, WAL 모드)에 공지·수신자별 발송 대기 건·판단 캐시·할당량을 커밋한다.
- `dialog.py`: 개인 대화만 처리한다(온보딩·프로필·제외 키워드·검색·요약·설정·해지).
- `ops.py` / `__main__.py`: 수집·대화·발송(즉시 카드 및 하루/주간 요약 묶음)을 동시에 실행한다. 토큰/API 키를 마스킹하는 구조화 로깅(`LOG_LEVEL`, `LOG_FORMAT=text|json`), `SIGTERM`/`SIGINT` 정상 종료, 원자적 JSON heartbeat(`HEARTBEAT_PATH`), 주기적 만료 캐시 정리를 지원한다. 전송 오류는 최대 8회 재시도하며 403은 차단 처리한다. Telegram 수락 후 응답 유실 또는 DB 기록 전 중단 시 중복 발송될 수 있다.
- `scripts/ops.py`: 운영 CLI
  - `uv run python scripts/ops.py health [--db PATH] [--heartbeat PATH] [--max-stale SEC] [--json]`
  - `uv run python scripts/ops.py backup [--db PATH] [--out PATH | --dir DIR] [--keep N]`
  - `uv run python scripts/ops.py restore BACKUP [--db PATH] [--no-safety-backup]`
  - `uv run python scripts/ops.py stats [--db PATH] [--json]`
  - `uv run python scripts/ops.py prune [--db PATH] [--judgment-days N] [--quota-days N]`
- `legacy/`는 이관 검토용 v1 원본으로 v2 빌드·CI 대상에서 분리했다. 첨부파일 분석, OpenAI, 웹훅, 관리자 방송, 카카오 발송은 v2 실행 경로에서 제외했다.

## Gemini와 비용

`GEMINI_API_KEY`가 없으면 외부 API 호출 0회로 로컬 규칙과 본문 발췌만 사용한다. 키는 환경변수로만 주입하며, 무료 운영은 결제가 연결되지 않은 전용 프로젝트를 전제로 한다. 무료 등급 입력은 제품 개선에 사용될 수 있다.

1. **공지당 1회 공유 요약 (`GEMINI_MODEL`, 기본 `gemini-helium`)**: 공개 제목과 본문 일부만 보내 요약·주제·대상·마감을 한 번에 요청한다.
2. **후보별 개인화 판정 (`GEMINI_DECISION_MODEL`, 기본 `gemini-decision-2`)**: 1차 규칙 필터 통과 후보만 익명 프로필 해시(`chat_id` 제외) 단위로 묶어 최대 `DECISION_GROUP_SIZE`(기본 `10`)개씩 대조한다. 결과는 `judgments(post_key, profile_hash)`에 캐시하며 `GEMINI_PERSONALIZE=0`으로 끌 수 있다.

기본 상한은 `GEMINI_DAILY_LIMIT=50`, `GEMINI_SUMMARY_RPM=15`, `GEMINI_DECISION_DAILY_LIMIT=9000`, `DECISION_USER_DAILY_LIMIT=10`, `DECISION_GROUP_SIZE=10`, `DECISION_THRESHOLD=0.65`, `GEMINI_MONTHLY_USD=10`(`0`이면 전체 호출 차단)이다. 미국 태평양 날짜 기준으로 요청 전 유료 환산액을 보수적으로 예약하며 실패해도 환급하지 않는다. 429·401·403 응답 시 자동 쿨다운 서킷 브레이커가 동작해 로컬 규칙으로 즉시 대체한다. 이 상한은 해당 DB의 추정치이며 외부 청구 한도가 아니다.

실제 무료 한도와 단가는 [AI Studio 속도 제한 문서](https://aistudio.google.com/docs/rate-limits) 및 [Google 공개 가격표](https://aistudio.google.com/docs/pricing)에서 확인한다. Helium($1.50/$7.50/M)과 Decision 2($0.10/M 입력, 무료 200 RPM·50,000 TPM·10,000 RPD) 기준, 하루 공지 20건·후보율 10~20%·10명 묶음이면 무료 할당량 내 API 비용은 0달러다. 호스팅과 백업 비용은 제외했다.

## 운영 선택지

항상 켜진 Linux/Unix 머신 또는 영속 볼륨이 있는 단일 컨테이너에서 프로세스 1개로 운영한다([docs/self-hosting.md](docs/self-hosting.md)). 특정 호스팅 업체나 유료 서비스에 의존하지 않는다. [.github/workflows/monitor.yml](.github/workflows/monitor.yml)은 v1 예약 실행 폐기 이후 의도적으로 비활성 상태로 유지한다.
