# 운영 점검과 복구

## 설치와 실행 환경

[README 운영 절차](../README.md#운영)에 따라 Python 3.12 또는 3.13과 uv 0.11.29로
`uv sync --locked --extra dev`를 실행한다. 저장소 밖 비공개 영구 디렉터리에 DB를 둔다.
환경변수와 권한 600의 `.env.local` 중 환경변수가 우선한다.

- `TELEGRAM_BOT_TOKEN`은 필수다. `ADMIN_CHAT_IDS`는 쉼표로 구분한 개인 대화 ID다.
  관리자는 먼저 봇과 대화를 시작한다. 미설정 시 관리 명령과 장애 알림을 사용할 수 없다.
- `DATABASE_PATH`는 SQLite 파일 경로다. `OPENAI_API_KEY`가 없으면 규칙 기반으로 동작한다.
- `TELEGRAM_MODE=polling`은 기본값이다. 한 번에 한 프로세스만 실행한다.
  `RUN_BUDGET_SECONDS` 기본값은 120초, `FEED_INTERVAL_SECONDS`는 3600초다.
  웹훅을 선택하면 `TELEGRAM_WEBHOOK_SECRET`, `WEBHOOK_PORT`(기본 8080)와 HTTPS 중계가 필요하다.
  폴링과 동시 실행하지 않는다.
- 호스팅 선택지는 로컬 상시 실행 장비, VM, 영구 볼륨이 있는 컨테이너다.
  현재 구현은 단일 SQLite 파일을 사용한다. 관리형 관계형 DB를 고려한다면 저장소 어댑터,
  트랜잭션과 발송 중복 방지, 이관 검증을 먼저 구현해야 한다.

## 관측과 장애 대응

관리자 개인 대화에서 `/admin_stats`와 `/admin_stats 2`로 활성 구독을 20개 게시판씩 본다.
24시간 실패율은 실행 통계의 실패 건수를 성공과 실패의 합으로 나눈다. 재시도는 별도 시도이며
차단은 제외한다. `/broadcast 문구`는 확인 없이 전체 활성 사용자에게 초당 20건씩 예약한다.
밀린 예약도 공용 발송 제한과 방해금지 시간, 429 대기 시각을 따른다.

표준 출력에서 JSON 줄의 stage, at(Unix 초), status, streak 및 건수를 확인한다.
단계별 failed 또는 partial이 3회 연속이면 관리자별 한 번 장애를 알리고, 이후 ok로 돌아오면
정상화도 순서대로 한 번 알린다. 대기 중인 알림은 전송 제한 중 정상화돼도 지워지지 않고
단계별 최근 10건 한도 내에서 일반 구독자 발송 뒤에 실행당 최대 6건씩 순차 발송된다.
작업이 없는 주기는 집계하지 않는다. 전송 장애 알림은 다음 실행에서 시도한다.
Telegram 자체가 불통이거나 프로세스가 멈추면 알림이 도착하지 않을 수 있으므로
마지막 실행 시각과 로그도 별도로 점검한다.

- crawl 장애는 게시판 응답과 변경된 HTML, 수집 한도, 재시도 시각을 확인한다. 확인 이력을 지우지 않는다.
- ai 장애는 키 설정 여부, 사용 한도, 외부 응답을 확인한다. 누락된 분석은 규칙 판정으로 대체한다.
- delivery 장애는 대기열 증가와 429 대기 시간을 확인한다. 토큰 오류나 중복 실행을 해결한 뒤
  기존 대기열로 재개한다. 같은 공지를 다시 일괄 예약하지 않는다.
- DB 오류는 쓰기 프로세스를 중단하고 디스크 여유, 파일 권한, 아래 무결성 점검 순으로 확인한다.

## SQLite 백업과 복구

저장소 루트에서 실행한다. 경로는 실제 운영 경로로 맞춘다. 이 명령은 .env.local을 읽지 않는다.
백업은 암호화된 별도 저장소에 보관하고 접근 권한과 삭제 기한을 정한다.
변경 전과 정기적으로 백업하고 주기적으로 별도 경로에서 복구를 연습한다.

```sh
umask 077
live="$HOME/.local/share/ku-notice-monitor/service.sqlite3"
mkdir -p "$HOME/private-backups"
backup="$HOME/private-backups/ku-$(date +%Y%m%d-%H%M%S).sqlite3"
uv run --no-sync python scripts/db_ops.py backup "$live" "$backup"
uv run --no-sync python scripts/db_ops.py check "$backup"
```

SQLite 백업 API로 실행 중 커밋된 WAL 내용까지 복사한다. v3·v4의 구조, SQLite 무결성,
외래 키와 구독 배열을 검사한다. 실패하면 종료 코드가 0이 아니다. 원본과 백업을 보존한다.
복구할 때는 모든 실행을 중단하고 검증한 백업과 **사용한 적 없는 새 경로**를 지정한다.

```sh
restored="$HOME/.local/share/ku-notice-monitor/recovered.sqlite3"
uv run --no-sync python scripts/db_ops.py restore "$backup" "$restored"
uv run --no-sync python scripts/db_ops.py check "$restored"
```

기존 파일과 잔여 WAL 등이 있는 대상은 거부한다. 복구본에서 백업 이후 탈퇴·구독 변경과 이미
보낸 대기 메시지를 대조하고 반영하기 전에는 발송을 재개하지 않는다. 대조할 기록이 없다면
발송을 보류한다. 확인 후 DATABASE_PATH를 복구본으로 바꾸고 한 프로세스만 재개한다.
문제가 있으면 다시 중지하고 원본 시점과 복구 이후 변경분을 대조한 뒤 경로를 되돌린다.
