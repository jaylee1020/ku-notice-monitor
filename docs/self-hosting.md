# 셀프 호스팅 및 운영 가이드

건대봇 v2는 특정 호스팅 업체나 유료 서비스에 의존하지 않는다. 항상 켜진 Linux/Unix 머신 또는 영속 볼륨이 연결된 단일 컨테이너에 Python 프로세스 1개와 SQLite 파일 1개만 두면 된다. 별도의 DB 서버나 메시지 큐는 필요하지 않다.

## 1. 사전 요구사항

- **운영 환경**: 항상 켜진 Linux/Unix 머신(또는 영속 볼륨이 있는 단일 컨테이너)
- **런타임**: Python 3.12 또는 3.13, `uv 0.11.29` (`pyproject.toml` 고정 버전)
- **저장소**: SQLite 파일(`ku-v2.sqlite3`), `-wal`/`-shm` 사이드카, heartbeat JSON, 백업 파일을 둘 영속 디스크
- **네트워크**: 아웃바운드 HTTPS(`api.telegram.org`, `*.konkuk.ac.kr`, Gemini 사용 시 `generativelanguage.googleapis.com`). 인바운드 포트 개방은 필요 없다(long polling 방식).
- **프로세스 수**: 봇 토큰 하나당 **정확히 1개**의 long polling 프로세스만 실행한다. 기존에 설정된 웹훅이 있다면 전환 전에 Telegram Bot API로 먼저 제거한다.

## 2. 설치와 환경변수 설정

기존 v1 DB가 있으면 설치한 뒤 켜기 전에 [8장](#8-무손실-마이그레이션-체크리스트)대로 옮긴다.

### 봇 만들기

1. 텔레그램에서 [@BotFather](https://t.me/BotFather)에게 `/newbot`을 보내고 이름과 아이디(`…bot`)를 정한다. 답으로 온 토큰은 비밀번호처럼 다룬다.
2. `/setjoingroups`에서 `Disable`을 고른다. 건대봇은 개인 대화에서만 동작한다.
3. 명령 메뉴와 소개 글은 봇이 켜질 때 스스로 등록한다. 프로필 사진만 `/setuserpic`으로 넣는다.

학생에게는 `https://t.me/<봇 아이디>` 링크를 알려 준다.

### 서버에 설치하기

전용 계정에는 집 폴더가 있어야 한다. `uv`가 캐시와 Python을 그곳에 두기 때문이다. DB와 백업도 같은 폴더에 둔다.

```sh
sudo useradd --system --create-home --home-dir /var/lib/ku-notice-monitor --shell /usr/sbin/nologin kubot
sudo chmod 700 /var/lib/ku-notice-monitor
sudo git clone https://github.com/jaylee1020/ku-notice-monitor.git /opt/ku-notice-monitor
sudo chown -R kubot:kubot /opt/ku-notice-monitor
cd /opt/ku-notice-monitor
sudo -u kubot -H /usr/local/bin/uv sync --locked
sudo install -o kubot -g kubot -m 600 .env.example /etc/ku-notice-monitor.env
```

`/etc/ku-notice-monitor.env`를 열어 두 값을 채운다. `DATABASE_PATH`는 절대 경로로 적는다. 상대 경로면 실행한 폴더마다 다른 DB를 쓴다.

```sh
TELEGRAM_BOT_TOKEN=<BotFather가 준 토큰>
DATABASE_PATH=/var/lib/ku-notice-monitor/ku-v2.sqlite3
```

아래 문서의 관리 명령은 모두 전용 계정과 이 환경변수로 실행한다. 다른 계정으로 만들거나 복구한 DB는 봇이 열지 못한다. 짧게 쓰도록 셸에 함수를 만들어 둔다(다시 접속하면 다시 만든다). 전용 계정을 쓰지 않는 환경이면 `kubot` 대신 `uv run python`을 쓴다.

```sh
cd /opt/ku-notice-monitor
kubot() { sudo -u kubot -H /usr/local/bin/uv run --no-sync --env-file /etc/ku-notice-monitor.env python "$@"; }
```

켜기 전에 점검한다. 메시지는 보내지 않는다.

```sh
kubot scripts/preflight.py --new --all-boards
```

환경변수 템플릿은 [`.env.example`](../.env.example)에 정리되어 있다. 봇은 `.env` 파일을 **자동으로 읽지 않으므로**, `uv run --env-file`, `systemd`의 `EnvironmentFile`, 컨테이너 env 등으로 직접 주입해야 한다. DB에는 사용자 프로필·관심사·발송 이력이 평문으로 저장되므로 환경변수 파일, DB, 백업은 전용 계정만 읽게 둔다.

### 지원 환경변수

| 변수명 | 기본값 | 설명 |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | (필수) | BotFather 봇 토큰 |
| `DATABASE_PATH` | `ku-v2.sqlite3` | SQLite DB 경로 |
| `CRAWL_INTERVAL_SEC` | `900` | 전체 게시판 1회 순회 후 대기 시간(초, 최소 60초) |
| `LOG_LEVEL` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `LOG_FORMAT` | `text` | `text` 또는 구조화 `json` |
| `HEARTBEAT_PATH` | `<DATABASE_PATH>.heartbeat.json` | 원자적 상태 기록 JSON 경로 |
| `OPERATOR_CHAT_ID` | (비어 있음) | `ops.py health --notify`가 문제를 알릴 텔레그램 대화 번호 |
| `GEMINI_API_KEY` | (비어 있음) | 비워 두면 API 호출 0회(로컬 규칙 모드) |
| `GEMINI_MODEL` | `gemini-helium` | 공지당 1회 공유 요약 모델 |
| `GEMINI_DECISION_MODEL` | `gemini-decision-2` | 후보별 개인화 판정 모델 |
| `GEMINI_PERSONALIZE` | `1` | `1` 사용, `0` 요약만 사용 |
| `GEMINI_DAILY_LIMIT` | `50` | 일일(PT) 공유 요약 호출 상한 |
| `GEMINI_SUMMARY_RPM` | `15` | 공유 요약 분당(60초 창) 요청 상한 |
| `GEMINI_DECISION_DAILY_LIMIT` | `9000` | 일일(PT) 개인화 묶음 호출 상한 |
| `DECISION_USER_DAILY_LIMIT` | `10` | 사용자당 하루(KST) 개인화 후보 상한 |
| `DECISION_GROUP_SIZE` | `10` | 개인화 묶음당 익명 프로필 최대 수(1~10) |
| `DECISION_THRESHOLD` | `0.65` | 개인화 판정 발송 임계값(0.0~1.0) |
| `GEMINI_MONTHLY_USD` | `10` | 월간 보수적 유료 환산 상한(USD). `0`이면 호출 차단 |

## 3. 비용 모드 선택: 0원 규칙 전용 vs Gemini 무료 등급

| 모드 | 설정 | 동작 |
| --- | --- | --- |
| **완전 무료 규칙 전용** | `GEMINI_API_KEY` 미설정(또는 `GEMINI_MONTHLY_USD=0`) | 외부 API 호출 0회. 1차 규칙 필터(학과·학년·학적·제외어·관심/주제군)와 본문 발췌·마감 정규식만 사용 |
| **요약만 Gemini** | `GEMINI_API_KEY` 설정 + `GEMINI_PERSONALIZE=0` | 공지당 1회 공유 요약만 호출, 개인화 매칭은 로컬 규칙 |
| **요약 + 개인화 판정** | `GEMINI_API_KEY` 설정 + `GEMINI_PERSONALIZE=1` | 1차 규칙 필터 통과 후보만 익명 프로필 해시 묶음으로 판정·캐시(`judgments`) |

무료 등급으로 운영할 때는 결제 수단이 연결되지 않은 전용 프로젝트를 사용한다. Gemini가 `429`(속도 제한) 또는 `401`/`403`(인증·권한 오류)을 반환하면 인메모리 서킷 브레이커가 쿨다운에 들어가 후속 공지를 즉시 로컬 규칙으로 처리한다. DB의 `reservations` 기반 상한은 보수적 추정치이며 외부 청구 한도를 대체하지 않는다.

## 4. 상시 실행 예시 (`systemd`)

전용 비특권 사용자(`kubot`)로 실행하는 범용 `systemd` 유닛 예시다. 경로는 환경에 맞게 조정한다.

```ini
# /etc/systemd/system/ku-notice-monitor.service
[Unit]
Description=Konkuk Univ Notice Monitor Telegram Bot (v2)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=kubot
Group=kubot
WorkingDirectory=/opt/ku-notice-monitor
EnvironmentFile=/etc/ku-notice-monitor.env
ExecStart=/usr/local/bin/uv run --no-sync ku-notice-monitor
Restart=on-failure
RestartSec=15
KillSignal=SIGTERM
TimeoutStopSec=30
UMask=0077
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

등록 및 관리:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now ku-notice-monitor
sudo systemctl status ku-notice-monitor
sudo journalctl -u ku-notice-monitor -f
```

켜진 뒤 첫 수집에서는 게시판마다 기준만 잡고 알림을 보내지 않는다. 그다음에 올라온 공지부터 보낸다. 봇에게 `/start`를 보내 답이 오면 정상이다.

새 버전으로 올릴 때는 백업하고, 코드를 받아 다시 시작한다.

```sh
kubot scripts/ops.py backup --keep 14
sudo -u kubot -H git pull --ff-only
sudo -u kubot -H /usr/local/bin/uv sync --locked
sudo systemctl restart ku-notice-monitor
```

`SIGTERM` 또는 `SIGINT`를 받으면 진행 중인 발송을 최대 22초 기다려 기록하고 나머지 작업을 정리한 뒤 heartbeat 종료 상태를 기록하고 DB를 안전하게 닫는다. `TimeoutStopSec`는 30초보다 줄이지 않는다.

## 5. 운영 CLI (`scripts/ops.py`)

`kubot`은 [2장](#서버에-설치하기)에서 만든 함수다. 기본 `--db`는 `DATABASE_PATH` 환경변수, 미지정 시 `ku-v2.sqlite3`이다.

```sh
# 1) 상태 점검 (정상이면 exit 0, 이상 시 exit 1)
kubot scripts/ops.py health [--db PATH] [--heartbeat PATH] [--max-stale SEC] [--json] [--notify]

# 2) 온라인 백업 (WAL 안전, integrity_check 검증, 권한 0600, 오래된 정기 백업 자동 정리, 복구 전 안전 백업은 유지)
kubot scripts/ops.py backup [--db PATH] [--out PATH | --dir DIR] [--keep N]

# 3) 검증된 복구 (기본으로 기존 DB 안전 백업 생성 후 복구)
kubot scripts/ops.py restore BACKUP [--db PATH] [--no-safety-backup]

# 4) 읽기 전용 통계 조회
kubot scripts/ops.py stats [--db PATH] [--json]

# 5) 만료된 캐시 행 정리 (people/posts/mail/receipts/reservations는 절대 삭제하지 않음)
kubot scripts/ops.py prune [--db PATH] [--judgment-days N] [--quota-days N]
```

## 6. 로그와 헬스체크 모니터링

- `LOG_FORMAT=json`으로 설정하면 로그 수집기·스크립트가 파싱하기 쉬운 JSON 한 줄 형식으로 출력된다.
- 로깅 필터가 `bot<숫자>:<토큰>`, `TELEGRAM_BOT_TOKEN`, `GEMINI_API_KEY`, `x-goog-api-key` 값을 자동 마스킹하며, 채팅 ID·사용자 프로필 본문은 기록하지 않는다.
- 봇은 시작 직후와 각 수집 주기 완료 시 `HEARTBEAT_PATH`(기본 `<DATABASE_PATH>.heartbeat.json`)를 원자적으로 갱신(`0600`)한다. 기록 항목에는 시각(`ts`, `kst`), `boards_ok`, `boards_failed`, `crawl_duration_sec`, `pending_mail`, `active_users` 등이 포함된다.
- `ops.py health`는 DB를 읽기 전용으로 열어 `PRAGMA quick_check`, 통계, heartbeat 경과 시간을 확인한다. 봇이 종료된 상태이거나, 게시판 절반 이상을 읽지 못했거나, 한 게시판을 24시간 넘게 읽지 못했거나, 학생이 보낸 메시지를 받아 오지 못했을 때도 이상으로 본다. 읽지 못한 게시판 이름은 `failing_boards`에 남는다. 기본 `--max-stale`는 `2400`초(40분)다.

봇이 멈추면 학생은 공지가 없는 줄 안다. 운영자가 먼저 알 수 있게 점검 결과를 운영자의 텔레그램으로 받는다. 봇에게 `/id`를 보내 나온 번호를 `/etc/ku-notice-monitor.env`의 `OPERATOR_CHAT_ID`에 넣고, 아래 `cron`을 등록한다(`sudo crontab -u kubot -e`).

```cron
# 매일 새벽 04:10 온라인 백업 (최근 14개 보관)
10 4 * * * cd /opt/ku-notice-monitor && /usr/local/bin/uv run --no-sync --env-file /etc/ku-notice-monitor.env python scripts/ops.py backup --keep 14

# 30분마다 점검하고, 문제가 생기거나 풀리면 운영자에게 알림
*/30 * * * * cd /opt/ku-notice-monitor && /usr/local/bin/uv run --no-sync --env-file /etc/ku-notice-monitor.env python scripts/ops.py health --notify > /var/lib/ku-notice-monitor/health.log 2>&1
```

`--notify`는 봇 프로세스를 거치지 않고 직접 보내므로 봇이 멈춰도 알림이 온다. 같은 문제는 하루에 한 번만 다시 알린다. 디스크가 가득 차 알린 내용을 적지 못하면 점검할 때마다 알린다. 서버 자체가 꺼지거나 인터넷이 끊기면 알림도 오지 않는다. 알린 내용은 `<DATABASE_PATH>.alert.json`에 남는다.

`prune`은 봇 실행 중 24시간마다 자동으로 수행되지만, 보관 기간을 달리 조정하려면 `scripts/ops.py prune`을 수동 실행할 수 있다.

## 7. 온라인 백업 및 복구 런북

### 온라인 백업

WAL 모드 실행 중에도 안전하게 백업할 수 있다.

```sh
kubot scripts/ops.py backup --keep 14
```

백업은 DB 옆의 `backups/`에 쌓이고, `--keep`보다 오래된 것은 지운다. 기본은 7개이므로 직접 백업할 때도 `cron`과 같은 수를 적는다. 백업 과정은 임시 파일(`0600`)에 SQLite 온라인 `backup()` API로 복제한 뒤 `PRAGMA integrity_check == 'ok'`를 통과해야만 원자적으로 교체한다. 가능하면 백업 파일을 주기적으로 다른 저장소(오프사이트)에도 복사해 둔다.

### 검증된 복구

1. 실행 중인 봇을 먼저 중지한다(`sudo systemctl stop ku-notice-monitor`).
2. 백업 파일로 복구한다(기본으로 기존 DB의 안전 백업이 먼저 생성된다). 봇이 실행 중이면 복구를 거부한다. 기존 DB가 손상돼 백업할 수 없으면 원본 바이트를 `backups/*-pre-restore-*.damaged`로 보관한다.
   ```sh
   kubot scripts/ops.py restore /var/lib/ku-notice-monitor/backups/ku-v2-YYYYMMDD-HHMMSS.sqlite3
   ```
   `restore`는 백업의 `integrity_check`, `user_version >= 200`, 필수 테이블(`people`, `posts`, `mail`, `receipts`, `cursor_state`)을 먼저 검증하므로 손상되거나 잘못된 파일로는 대상 DB를 덮어쓰지 않는다.
3. 복구한 DB의 사용자 수와 공지 수를 확인한다.
   ```sh
   kubot scripts/ops.py stats
   ```
4. 봇을 다시 시작하고(`sudo systemctl start ku-notice-monitor`) 첫 수집이 끝난 뒤 상태를 점검한다. 봇이 멈춘 동안에는 `health`가 이상으로 표시된다.
   ```sh
   kubot scripts/ops.py health
   ```

## 8. 무손실 마이그레이션 체크리스트

### v1 → v2 (`user_version` 1~5 → 201)

기존 봇과 DB 쓰기를 멈춘 뒤 실행한다. 리허설과 최종 이관의 대상 경로는 다르게 잡는다.
기존 웹훅이 있다면 전환 전에 해제한다. 원본은 전용 계정이 읽을 수 있는 폴더에 복사해서 쓴다. `-wal` 파일이 있으면 함께 복사해야 마지막 기록이 빠지지 않는다.

```sh
sudo install -d -o kubot -g kubot -m 700 /var/lib/ku-notice-monitor/v1
sudo sh -c 'install -o kubot -g kubot -m 600 /path/service.sqlite3* /var/lib/ku-notice-monitor/v1/'
V1=/var/lib/ku-notice-monitor/v1/service.sqlite3
V2=/var/lib/ku-notice-monitor/ku-v2.sqlite3
kubot scripts/migrate.py "$V1" "$V2" &&
kubot scripts/verify_migration.py "$V1" "$V2" &&
kubot scripts/preflight.py --all-boards
```

- 이관 전 출력되는 자동 백업(기본 대상 폴더의 `backups/`, 권한 0600)과 원본을 보관한다.
- 차이 표와 경고를 확인하고 실패 시 재가동을 보류한다. 점검은 44개 피드와 Telegram `getMe`·`getWebhookInfo`만 조회하고, 예전 웹훅이 남아 있으면 실패로 알린다. Gemini 키는 선택이다.
- 수집 시각이 없거나 24시간 이상 지났으면 최근 24시간만 개별 처리한다(`CATCHUP_WINDOW_HOURS`). 날짜만 있으면 한국 자정 기준이다. 이전 공지와 시각 미상 공지는 사용자별 요약으로 묶고 마감이 가까운 것부터 보여 준다. 한 통에 담기지 않으면 다섯 통까지 나눈다. 컴퓨터가 24시간 넘게 절전했다 깨어난 때도 같다. 실패한 게시판은 재시도 때도 보호한다.
- 재가동 후 `ops.py health`를 확인한다. 전환 뒤 원본으로 돌아가면 중복 발송될 수 있다.

### v200 → v201 (자동 무손실 전환)

- [ ] 전환 전 `scripts/ops.py backup`으로 백업 확보
- [ ] 새 버전 코드로 재시작하면 DB 연결 시 `_migrate_v2()`가 누락 컬럼(`mode`, `digest_hour`, `digest_day`, `search_state`, `fingerprint`, `body`, `topic`, `audience`, `payload`)과 테이블(`judgments`, `user_quota`), 인덱스를 무손실로 추가하고 `user_version=201`로 올린다.
- [ ] `scripts/ops.py stats`로 사용자·공지·수신 이력 건수가 유지됐는지 확인

## 9. 수동 피드 점검

게시판 주소 변경이나 파싱 오류를 확인할 때 실행한다.

```sh
# 전체 활성 게시판 점검
kubot scripts/check_feeds.py

# 특정 게시판 ID만 점검 (반복 지정 가능)
kubot scripts/check_feeds.py --board 234 --board 235

# www.konkuk.ac.kr 게시판 ID 범위 스캔
kubot scripts/check_feeds.py --scan-konkuk 230-260

# 추가 URL 및 JSON 리포트
kubot scripts/check_feeds.py --json https://www.konkuk.ac.kr/bbs/konkuk/234/rssList.do
```

모든 점검 대상이 정상이면 종료 코드 `0`, 실패가 있으면 `1`을 반환한다. 수동 실행용 워크플로인 [`.github/workflows/feed-check.yml`](../.github/workflows/feed-check.yml)에서도 같은 CLI를 호출한다.

## 10. `monitor.yml` 비활성 상태 유지

[`.github/workflows/monitor.yml`](../.github/workflows/monitor.yml)은 폐기된 v1 예약 실행 워크플로이며 `if: ${{ false }}`와 `permissions: {}`로 의도적으로 비활성화되어 있다. 재활성화하면 중복 polling(`409 Conflict`)과 상태 분리가 발생하므로 비활성 상태를 유지한다.

## 11. 문제 해결

| 증상 | 점검 및 조치 |
| --- | --- |
| `401` 오류 후 종료 | `TELEGRAM_BOT_TOKEN` 오타·폐기 여부 확인. `.env`는 자동 로드되지 않으므로 환경변수 주입 여부 확인 |
| `409 Conflict`, `health`의 "학생이 보낸 메시지를 받지 못하고 있습니다" | 동일 토큰으로 다른 long polling 프로세스가 실행 중이거나 웹훅이 남아 있음. 중복 프로세스를 종료하고, 웹훅은 `curl -s "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/deleteWebhook"`으로 해제한다. 밀린 메시지는 해제한 뒤 그대로 들어온다 |
| 특정 사용자 `blocked` 전환 | 사용자가 봇을 차단해 Telegram `403`을 수신한 정상 처리 결과. 사용자가 다시 `/start`로 대화를 열면 복구 가능 |
| `health`에서 heartbeat 지연 | 프로세스 중단 여부, `CRAWL_INTERVAL_SEC` 대비 `--max-stale` 값, 디스크 여유 공간 및 네트워크 지연 확인 |
| `health`의 "공지 N건의 본문을 이어서 읽지 못해" | 목록은 열리지만 공지 페이지에서 본문을 찾지 못하는 상태. 알림에 마감과 대상이 빠진다. 공지 하나를 브라우저로 열어 정상이면 학교가 페이지 모양을 바꾼 것이므로 `crawl.py`의 `_DETAIL_SELECTORS`를 새 모양에 맞춘다 |
| `health`의 "학교 웹 방화벽이 봇을 막고 있습니다" | 학교 방화벽이 봇의 서버 주소를 막아 게시판 대신 차단 안내 페이지를 준 상태. 봇은 같은 주소에서 세 번 이어 막히면 30분부터 최대 6시간까지 쉬었다가 한 번씩만 다시 시도하고, 풀리면 밀린 공지를 보낸다(오래 막혔으면 요약으로). **User-Agent나 IP를 바꿔 우회하지 않는다.** 하루가 지나도 풀리지 않으면 정보인프라팀(02-450-3973, infra@konkuk.ac.kr)에 서버 IP와 봇의 용도를 알리고 해제를 요청한다 |
| 특정 게시판 수집 실패 지속 | `scripts/check_feeds.py --board <ID>`로 목록·형식 변경·robots 정책 여부 확인. 학교가 게시판을 옮겼으면 `boards.yaml`의 주소를 고치고, 없앴으면 `enabled: false`로 끈다. 공지 상세 페이지가 안 열리면 다음 두 번의 방문까지 기다렸다가 목록에 있는 내용만으로 보낸다 |
| Gemini 응답 중단 | `ops.py stats`로 일일·월간 예약량 확인. `GEMINI_MONTHLY_USD=0` 여부, `429`/`401`/`403` 쿨다운 진입 여부 확인(쿨다운 중에도 로컬 규칙으로 정상 발송됨) |
| DB 손상 또는 잠김 | 실행 중인 중복 프로세스 확인 후 `ops.py health` 실행. 손상 시 최신 정상 백업으로 `ops.py restore` 진행 |
