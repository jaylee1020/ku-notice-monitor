from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from ku_notice_monitor.store import backup_readonly, migrate


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="건대봇 v1(스키마 v1~v5) → v2(v201) 안전 이관 도구")
    parser.add_argument("source", type=Path, help="기존 v1 SQLite DB 경로 (읽기 전용, 수정하지 않음)")
    parser.add_argument("target", type=Path, help="새 v2 SQLite DB 출력 경로")
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="실행 전 자동 백업 저장 디렉터리 (기본값: 대상 파일 디렉터리/backups)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    source: Path = args.source
    target: Path = args.target

    try:
        if not source.exists() or not source.is_file():
            raise FileNotFoundError(f"원본 DB 파일이 없습니다: {source}")
        if source.resolve() == target.resolve() or (target.exists() and source.samefile(target)):
            raise ValueError("원본과 대상 파일이 같습니다.")

        backup_dir = args.backup_dir if args.backup_dir is not None else target.parent / "backups"
        backup_path = backup_readonly(source, backup_dir=backup_dir)
        print(f"자동 백업 경로: {backup_path.resolve()}", flush=True)

        users, sent = migrate(backup_path, target)
        print(f"사용자 {users}명, 중복 제거한 수신 키 {sent}건 복사 완료")
        return 0
    except (FileNotFoundError, ValueError, sqlite3.Error, OSError) as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
