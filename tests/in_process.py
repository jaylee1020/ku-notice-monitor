"""운영 스크립트를 시험 프로세스 안에서 부른다. 파이썬을 새로 띄우면 불러오기에만 CPU가 든다.

실제 명령처럼 따로 띄우는 확인은 스크립트마다 하나씩 남긴다: migrate와 verify_migration은 test_scenarios,
ops는 test_operator_setup, preflight는 test_preflight.
"""

import contextlib
import importlib
import io
import subprocess
from pathlib import Path


def run_in_process(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    out, err = io.StringIO(), io.StringIO()
    main = importlib.import_module(f"scripts.{script.stem}").main
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(args))
    return subprocess.CompletedProcess([str(script), *args], code, out.getvalue(), err.getvalue())
