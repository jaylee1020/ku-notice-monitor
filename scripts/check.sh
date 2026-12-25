#!/bin/sh
# CI와 같은 검사(ruff, mypy, 전체 시험과 커버리지)를 .venv의 파이썬 하나로 한다. 실패만 자세히 보여 준다.
# 시험 파일을 주면 그 시험만 돌린다: scripts/check.sh tests/test_preflight.py
set -u
cd "$(dirname "$0")/.."
[ -x .venv/bin/pytest ] || scripts/setup.sh || exit 1
bin=.venv/bin
log=$(mktemp -d "${TMPDIR:-/tmp}/check.XXXXXX")
trap 'rm -rf "$log"' EXIT

run() { # 이름, 명령...
    name=$1; shift
    if "$@" >"$log/$name" 2>&1; then
        echo "통과 $name: $(grep -E 'passed|no issues|All checks|^[0-9]+$' "$log/$name" | tail -1)"
    else
        echo "실패 $name"; tail -60 "$log/$name"; touch "$log/bad"
    fi
}

run ruff $bin/ruff check . &
run mypy $bin/mypy src scripts &
if [ $# -gt 0 ]; then
    run pytest $bin/pytest -q --tb=short --disable-warnings "$@"
else
    # 전체 시험은 셋으로 나눠 함께 돌리고 커버리지를 합친다.
    for part in 0 1 2; do
        files=$(ls tests/test_*.py | awk "NR % 3 == $part")
        COVERAGE_FILE="$log/.coverage.$part" run "pytest-$part" \
            $bin/pytest -q --tb=short --disable-warnings --cov=ku_notice_monitor --cov-branch --cov-report= --cov-fail-under=0 $files &
    done
fi
wait
if [ $# -eq 0 ] && [ ! -e "$log/bad" ]; then
    if $bin/coverage combine -q --data-file="$log/.coverage" "$log"; then
        run coverage $bin/coverage report --data-file="$log/.coverage" --skip-covered --format=total
    else
        echo "실패 coverage combine"; touch "$log/bad"
    fi
fi
[ ! -e "$log/bad" ] && echo "검사 통과 ($($bin/python -V). CI의 다른 파이썬 버전은 push하면 CI가 확인하므로 여기서 받아 돌리지 않는다)" && exit 0
echo "검사 실패"
exit 1
