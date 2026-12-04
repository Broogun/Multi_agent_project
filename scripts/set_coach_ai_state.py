"""운영자가 시작할 때 지정한 AI 제어 파일을 변경한다. 실제 데이터/HTTP/API 키를 읽지 않는다."""
import argparse
import json
from pathlib import Path

from spending_agent.coach import control

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--control-file", type=Path, required=True)
parser.add_argument("--state", choices=("on", "off"), required=True)
args = parser.parse_args()
try:
    changed = control.write(args.control_file, args.state == "on")
except (ValueError, OSError):
    parser.exit(1, "제어 파일을 안전하게 변경하지 못했어요. 경로와 기존 형식을 확인해 주세요.\n")
print(json.dumps(changed))
