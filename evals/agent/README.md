# 에이전트 작업 환경 평가

AI 에이전트가 이 저장소에서 일하다 되풀이한 실수를 재현하고 채점한다. `AGENTS.md`, 스킬, `scripts/`를 바꿨을 때 정말 나아졌는지 확인하는 용도다. 봇의 판정 품질은 [docs/quality.md](../../docs/quality.md)에서 따로 잰다.

## 돌리기

```sh
python3 evals/agent/run.py                          # 지금 작업 폴더, 사례마다 3회
python3 evals/agent/run.py patch-again --runs 1     # 사례 하나만
python3 evals/agent/run.py --ref 97041f0            # 안내 파일이 없던 때의 점수
python3 evals/agent/run.py --context /tmp/variant   # AGENTS.md 등 다른 안을 덮어써서 비교
```

평가를 부른 쪽의 `claude` 로그인(구독)을 쓰므로(`CLAUDE_CONFIG_DIR`을 따른다) 사용 한도가 줄어든다. API 키와 다른 환경변수는 넘기지 않는다. macOS와 `uv`가 없는 폴더의 `python3`(3.12 이상)이 필요하다. 셋씩 함께 돌고(`--jobs`로 바꾼다), 한도나 API 오류로 끊기면 그 실행은 버리고 새로 시작하지 않는다. 함께 돌면 한 실행이 느려질 수 있으므로, 걸린 시간을 견줄 때는 `--jobs 1`로 돌린다. 같은 `--out`으로 다시 돌리면 끝난 것은 건너뛴다.

## 구조

| 바꿀 것 | 위치 |
|---|---|
| 안내, 스킬, 도구 | 저장소의 `AGENTS.md`, `scripts/`. 커밋하지 않은 것도 그대로 시험한다. `.claude/`는 git이 무시하므로 스킬은 `--context`로 덮어쓴다. |
| 시스템 프롬프트 | `--system 파일` (Claude Code 기본 프롬프트 뒤에 붙는다) |
| 모델, 노력, 도구 목록 | `--model`, `--effort`, `run.py`의 `TOOLS` |
| 사례와 채점 | [cases.py](cases.py), [fixtures](fixtures) |
| 가짜 도구 | [stubs](stubs) |

사례마다 저장소를 임시 폴더에 복사하고 새 git worktree에서 `claude -p`를 돌린다. 명령은 OS 샌드박스 안에서 돌아 홈 폴더, 공용 임시 폴더(`/tmp/claude-*`), 지난 평가 기록, 함께 도는 다른 실행의 폴더를 읽지 못하고, 실행 폴더 밖에 쓰지 못하며, PyPI에만 접속한다. 파일 도구도 실행 폴더만 고칠 수 있다. `python3 evals/agent/check_sandbox.py`가 쓰기, push, 접속을 실제로 시도해 막히는지 확인한다. 내 전역 설정, 훅, MCP 서버는 불러오지 않는다. 대화 원본에는 개인 경로가 들어 있으므로 저장소에 넣지 않는다.

## 노력 수준 견주기

`high`나 `xhigh`로 맡겼던 일 15가지를 그때의 커밋에서 `low`, `medium`, `high`로 다시 시킨다. 사례는 [effort.py](effort.py), 결과와 고르는 기준은 [effort.md](effort.md)에 있다.

```sh
python3 evals/agent/run.py --suite effort --effort low,medium,high --runs 2 --model claude-opus-5-6 --timeout 1800
```
