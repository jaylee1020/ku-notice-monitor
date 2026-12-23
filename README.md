# 건대봇 v2

건국대학교 새 공지를 개인 텔레그램 대화로 보내는 경량 모니터링 봇이다. 외부 DB·큐 서버 없이 Python 프로세스 1개와 SQLite 파일 1개로 동작하며, `GEMINI_API_KEY` 없이도 로컬 규칙 기반으로 API 비용 0원으로 운영할 수 있다.

상세 셀프 호스팅, `systemd`/`cron` 예시, 백업·복구 런북, 헬스체크 및 트러블슈팅은 [docs/self-hosting.md](docs/self-hosting.md)를 참고한다.

## 텔레그램을 처음 쓴다면

1. 운영자가 공유한 건대봇 링크를 열고 개인 채팅방 아래의 **시작**을 누른다. 시작 버튼이 보이지 않으면 채팅창에 `/start`를 보낸다. 그룹 채팅에서는 동작하지 않는다.
2. **알림 예시 보기**와 **최근 공지 둘러보기**로 먼저 살펴볼 수 있다. 예시는 가상의 공지다. 최근 공지는 실제 수집한 전체 게시판의 공지다.
3. 정보 이용 안내를 읽고 **동의하고 시작하기**를 누른다. 학과는 단과대에서 찾거나 직접 입력한다. 학년과 학적을 고르고, 관심 분야는 여러 개를 선택한 뒤 **선택 완료**를 누른다. 한 줄 소개는 생략해도 된다. 학번·전화번호·비밀번호는 입력하지 않는다.
4. **저장 완료** 화면에서 **맞춤 공지 보기**를 누르면 최근 30일 내 최신 공지 300건 중 내 조건에 맞는 공지가 최대 3건 보인다. 이 화면은 로컬 규칙만 사용하며, 지난 공지를 발송하거나 읽음 처리하지 않는다. 새 공지 알림은 저장한 시점부터 적용된다.
5. **알림 확인·테스트 → 지금 테스트 받기**를 누르면 이 대화에 테스트 메시지가 한 번 온다. 테스트는 일시정지와 방해 금지 중에도 직접 요청할 수 있고 기존 설정은 유지된다. 휴대폰에 알림이 뜨는지는 이 채팅방의 음소거와 기기의 텔레그램 알림 권한도 확인한다.

화면이 바뀌면 마지막 질문 아래 버튼을 누르면 된다. 작성 중 다른 메뉴로 이동해도 `/start`로 이어갈 수 있다. 한 항목만 고치려면 **내 정보 → 한 항목 수정**을 이용한다. 검색어와 제외 단어를 버튼으로 입력할 때는 10분 안에 다음 메시지 한 건을 보낸다.

## 텔레그램 명령어

| 명령어 | 설명 |
| --- | --- |
| `/start` | 최초 5단계 온보딩(`학과`·`학년`·`학적`·`관심사`·`한 줄 소개`). `[1/5]`~`[5/5]` 진행 표시, `이전`/`취소` 버튼, 단과대·학과 별칭 자동 인식을 지원한다. |
| `/profile` | 프로필과 알림 상태 확인, 한 항목 또는 전체 수정. 전체 수정 중에는 `유지` 버튼으로 기존 값을 사용할 수 있다. |
| `/cancel` | 현재 입력을 취소한다. 기존에 저장한 프로필은 그대로 유지된다. |
| `/search` | 저장된 공지의 최신본 검색. **검색어 입력** 버튼, 키워드, `게시판:`, `기간:`(예: `30일`, `2026-12-01~2026-12-19`) 필터와 페이지 이동을 지원한다. 가입한 뒤에는 명령 없이 `국가근로`처럼 단어만 보내도 검색한다. |
| `/digest` | 발송 방식 선택(즉시 알림 · 하루 요약 · 주간 요약). 예: `/digest weekly 월 9`는 매주 월요일 09시(KST)에 묶어 보낸다. |
| `/exclude` | 제외 키워드 관리. `/exclude`(목록·인라인 버튼), `/exclude 키워드1, 키워드2`(추가), `/exclude 삭제 <키워드>`, `/exclude 초기화`를 지원한다. 새로 추가한 단어는 아직 보내지 않은 요약 대기 공지에도 적용한다. |
| `/settings` | 일시정지/재개 및 방해 금지 시간대(KST) 설정. 예: `/settings 23-7`은 23시부터 익일 07시 직전까지 발송을 미룬다. |
| `/pause`, `/resume`, `/recent` | 일시정지, 다시 받기, 최근 7일 공지. 화면의 버튼과 같다. |
| `/preview` | 현재 설정 기준 알림 카드 예시 보기. |
| `/check` | 구독과 발송 설정, 현재 방해 금지 여부를 확인하고 테스트 메시지를 요청한다. |
| `/unsubscribe` | 일시정지와 해지 차이를 안내한다. `구독 해지` 버튼을 누르고 한 번 더 확인하면 해지한다. 명령 메뉴에는 이 안내만 표시한다. |
| `/stop` | 구독을 즉시 해지하고 운영 DB의 구버전 복사 테이블까지 해당 사용자 데이터를 삭제한다. 별도 백업과 원본은 변경하지 않는다. |
| `/help` | 명령어와 검색·설정 사용 방법 안내. |

일시정지 중 올라온 공지는 나중에 보내지 않으며, 기존 대기 건은 재개 시 발송한다. 알림 카드의 👍·👎는 본인 발송 건에만 기록하며 자동 학습하지 않는다.

## 실행과 검증

Python 3.12 또는 3.13, `uv 0.11.29`, Unix 환경에서 저장소 루트를 작업 디렉터리로 사용한다.

```sh
uv sync --locked --extra dev
uv run ruff check .
uv run mypy src scripts
uv run pytest --cov=ku_notice_monitor --cov-branch
uv run python scripts/load_test.py
uv run python scripts/evaluate.py
```

`scripts/evaluate.py`는 실제 공지로 만든 고정 자료와 흐름 시나리오로 판정·마감일·중복·가독성·검색을 채점한다. 기준과 라운드별 점수는 [docs/quality.md](docs/quality.md)에 있다.

부하 테스트 출력은 사용자 수, 모의 발송 건수, 매칭·저장 시간(초), 모의 전송까지 총 시간(초)이다. 인메모리 SQLite와 가상 시계를 사용하므로 실서비스의 디스크·네트워크 지연은 포함하지 않는다.

실행 시 환경변수로 `TELEGRAM_BOT_TOKEN`을 주입하고 `uv run ku-notice-monitor`를 실행한다. `.env` 파일은 자동으로 읽지 않는다([.env.example](.env.example) 참고). `DATABASE_PATH` 기본값은 `ku-v2.sqlite3`이며 프로필·발송 기록이 평문이므로 파일 권한 제한(`600`)과 정기 백업이 필요하다. 봇 토큰 하나에 long polling 프로세스 1개만 실행하며, 기존 웹훅이 있다면 전환 전에 별도로 제거한다.

## 기존 DB 이관

1. 구 프로세스를 멈추고 원본 DB와 별도 백업을 보관한다.
2. `uv run python scripts/migrate.py /path/service.sqlite3 /path/ku-v2.sqlite3`를 실행한다. SQLite `user_version` 1~5 원본과 WAL을 임시 복사한 뒤 SQLite 백업 API로 백업하고 그 경로를 출력한다. 동일 스냅샷 재시도에만 같은 대상을 쓰며, 리허설 이후 최종 이관은 새 파일로 진행한다. 탈퇴 처리된 대상은 개인정보 복원을 막기 위해 재이관을 거부한다.
3. [재가동 절차](docs/self-hosting.md#8-무손실-마이그레이션-체크리스트)에 따라 `verify_migration.py`로 원본과 대상을 대조하고 새 경로를 `DATABASE_PATH`로 지정한 뒤 `preflight.py --all-boards`를 실행한다.

전체 구 테이블을 복사하고 `people`에 사용자 상태·명시 프로필·구독 게시판·방해 금지를 옮긴다. 학년·학적·관심 분야·한 줄 소개만 개별 수정하면 이관한 게시판 구독을 유지한다. 학과를 변경하거나 전체 수정을 저장하면 학과 기반 범위로 전환한다. `receipts`는 개인별 발송 이력을 보존해 재발송을 막고, 구 outbox 대기 건(답장 제외)과 수집 기준선도 함께 이관한다. 기존 v200 DB는 연결 시 스키마 v201로 자동 무손실 마이그레이션된다.

## 처리 흐름과 운영 도구

- `crawl.py`: [boards.yaml](boards.yaml)의 활성 게시판 44개(`k2web_rss` 17, `k2web_list` 26, `itsp_list` 1)를 순회한 뒤 `CRAWL_INTERVAL_SEC`(기본 `900`초)만큼 대기한다. RFC-2822·점(`.`)·슬래시(`/`) 날짜 정규화, UTF-8/CP949 디코딩, RSS 본문이 비었거나 300자에서 잘렸을 때 상세 페이지로 보강(실패해도 게시판 수집은 계속), 호스트별 robots 정책, 1초 이상 간격, 지수 백오프, 조건부 요청, 2MB 제한(리다이렉트 미추적)을 적용한다.
  - 목록 첫 쪽의 가장 오래된 글까지 모두 처음 보는 글이면 봇이 멈춘 사이 밀려난 글이 있다고 보고 더 읽는다. RSS는 최근 200건을 한 번에, HTML 목록은 7쪽까지 본다. ITSP 게시판은 첫 쪽만 읽는다.
  - 수동 점검: `uv run python scripts/check_feeds.py [--board ID ...] [--scan-konkuk START-END] [--json] [URLS ...]`
- `select.py`: 게시판·글 번호당 최초 1회 분석하며, 제목이나 RSS 본문이 바뀐 공지는 `[수정]` 알림으로 다시 판정하고 `revise.py`가 무엇이 바뀌었는지 한 줄로 적는다. 띄어쓰기나 인사말만 바뀌면 알리지 않는다. 공지마다 두 번까지 다시 알리되 마감이 바뀌면 그 뒤에도 알린다. 1차 규칙 필터(학과·학년·학적·제외어·관심/주제군)를 통과한 후보만 선택적으로 Gemini Decision 2로 익명 프로필과 대조한다. 학과가 학교 공지를 옮겨 올리면 이미 받은 사람에게는 다시 보내지 않는다. 앞뒤 30일 안에서 꾸밈말을 뺀 제목이 같고 본문도 대부분 같아야 같은 글로 본다. 차수·날짜·마감이 다르면 둘 다 보낸다. 자유문장과 복잡한 지원 자격은 오판할 수 있으므로 마감·자격은 원문에서 확인한다.
- `majors.py`: 학교 홈페이지의 학과 이름·단과대·옛 이름과 게시판의 대응표다. 학과 이름이 바뀌면 이 표만 고친다. `deadline.py`는 제목과 본문에서 신청 마감일을 읽고, `brief.py`는 알림 카드에 담을 대상·혜택·일정·방법을 본문에서 세 줄까지 고른다.
- `search.py`: 저장된 공지(`posts`)를 키워드·게시판·기간 조건과 페이지네이션으로 검색한다.
- `store.py`: SQLite(스키마 v201, WAL 모드)에 공지·수신자별 발송 대기 건·판단 캐시·할당량을 커밋한다.
- `dialog.py`: 개인 대화의 명령과 버튼, 검색·제외어 입력, 요약·설정·해지를 처리한다. `onboarding.py`는 가입과 프로필 수정, `messages.py`는 첫 화면·알림 카드·수신 확인을 담당한다.
- `ops.py` / `__main__.py`: 수집·대화·발송(즉시 카드 및 하루/주간 요약 묶음)을 동시에 실행한다. 토큰/API 키를 마스킹하는 구조화 로깅(`LOG_LEVEL`, `LOG_FORMAT=text|json`), `SIGTERM`/`SIGINT` 정상 종료, 원자적 JSON heartbeat(`HEARTBEAT_PATH`), 주기적 만료 캐시 정리를 지원한다. 연결 실패·429·5xx는 복구될 때까지 간격을 늘려 재시도하고, 전달 여부를 알 수 없는 응답 유실은 최대 8회까지만 재시도한다. 400은 즉시 포기하고 403은 차단 처리한다. 종료 신호를 받으면 진행 중인 발송을 기록한 뒤 멈춘다. Telegram 수락 후 응답이 유실되거나 강제 종료되면 중복 발송될 수 있다.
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
