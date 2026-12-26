#!/bin/sh
# 새 작업 폴더에 개발 환경(.venv)을 만든다. 맞는 uv가 없으면 이 폴더의 .venv-tools에만 받는다.
set -eu
cd "$(dirname "$0")/.."
want=$(sed -n 's/^required-version = "==\(.*\)"$/\1/p' pyproject.toml)
right() { [ "$("$1" self version --short 2>/dev/null | cut -d' ' -f1)" = "$want" ]; }
# 원래 폴더에 받아 둔 것이 있으면 빌린다. uv는 실행 파일 하나라 .venv와 달리 이 폴더의 의존성에 영향이 없다.
main=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)
uv=
for found in "$(command -v uv || true)" .venv-tools/bin/uv "${main%/.git}/.venv-tools/bin/uv"; do
    if [ -x "$found" ] && right "$found"; then uv=$found; break; fi
done
if [ -z "$uv" ]; then
    uv=.venv-tools/bin/uv
    python3 -m venv .venv-tools
    .venv-tools/bin/python -m pip install --quiet --disable-pip-version-check "uv==$want"
fi
"$uv" sync --locked --extra dev --quiet
echo "준비 끝: .venv/bin/python"
