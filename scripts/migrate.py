import argparse
from pathlib import Path

from ku_notice_monitor.store import migrate

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    users, sent = migrate(args.source, args.target)
    print(f"사용자 {users}명, 중복 제거한 수신 키 {sent}건 복사 완료")
