#!/bin/sh
# 새 작업 폴더에 개발 환경(.venv)을 만든다. uv가 없으면 이 폴더의 .venv-tools에만 받는다.
set -eu
cd "$(dirname "$0")/.."
want=$(sed -n 's/^required-version = "==\(.*\)"$/\1/p' pyproject.toml)
right() { [ "$("$1" self version --short 2>/dev/null | cut -d' ' -f1)" = "$want" ]; }
uv=$(command -v uv || true)
if [ -z "$uv" ] || ! right "$uv"; then
    uv=.venv-tools/bin/uv
    if ! right "$uv"; then
        python3 -m venv .venv-tools
        .venv-tools/bin/python -m pip install --quiet --disable-pip-version-check "uv==$want"
    fi
fi
"$uv" sync --locked --extra dev --quiet
echo "준비 끝: .venv/bin/python"
