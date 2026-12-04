"""선택한 정상·공격·장애 검사를 가짜 제공자로 재현한다. 실제 DB/API를 지정하는 옵션은 없다."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from spending_agent.coach import checks, provenance


def rehearse():
    root = Path(__file__).resolve().parents[1]
    manifest = provenance.build()
    result = {"schema": "coach-rehearsal-v1", "mode": "offline_fake", "build": manifest, "cases": {}}
    environment = {**os.environ, "PYTHONPATH": str(root / "src"), "PYTHONIOENCODING": "utf-8"}
    # 운영자가 설정한 중단 파일/비밀값과 무관한 가짜 검증. 실제 클라이언트는 만들지 않는다.
    environment.pop("COACH_LLM_CONTROL_FILE", None)
    environment["COACH_LLM_ENABLED"] = "1"
    environment["OPENAI_API_KEY"] = environment["ANTHROPIC_API_KEY"] = ""
    with tempfile.TemporaryDirectory(prefix="coach-rehearsal-") as folder:
        for name, nodes in checks.CASES.items():
            junit = Path(folder) / (name + ".xml")
            try:
                run = subprocess.run([sys.executable, "-m", "pytest", *nodes, "-q", "-m", "not live", f"--junitxml={junit}",
                                      "-o", f"cache_dir={Path(folder) / 'cache'}"], cwd=root, env=environment,
                                     capture_output=True, timeout=120, check=False)
                summary = checks.summarize(junit)
                if run.returncode != 0:
                    summary["status"] = "failed"
            except (OSError, subprocess.TimeoutExpired):
                summary = {"status": "unavailable", "counts": None}
            result["cases"][name] = summary
            print(f"{name}: {summary['status']}", flush=True)
    result["status"] = "passed" if all(x["status"] == "passed" for x in result["cases"].values()) else "failed"
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("out/coach-rehearsal.json"))
    args = parser.parse_args()
    outcome = rehearse()
    checks.write_json(args.output, outcome)
    raise SystemExit(0 if outcome["status"] == "passed" else 1)
