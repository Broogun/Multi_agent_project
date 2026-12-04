"""공유 가능한 회귀 집계와 기술 검증 상태. 배포 승인 도구가 아니다."""
from __future__ import annotations

import argparse
import json
import tomllib
from pathlib import Path

from spending_agent.coach import checks, provenance


def report(junit, manifest, rehearsal, policy):
    summary = checks.summarize(junit)
    try:
        build = json.loads(Path(manifest).read_text(encoding="utf-8"))
        replay = json.loads(Path(rehearsal).read_text(encoding="utf-8"))
        owners = tomllib.loads(Path(policy).read_text(encoding="utf-8"))["owners"]
        if not all(isinstance(x, dict) for x in (build, replay, owners)):
            raise ValueError
        if not isinstance(replay.get("build"), dict) or not isinstance(replay.get("cases"), dict):
            raise TypeError
        same = (build["code"] == provenance.build()["code"] == replay["build"]["code"]
                and build["components"] == replay["build"]["components"])
        replay_ok = (replay.get("mode") == "offline_fake" and replay.get("status") == "passed"
                     and set(replay.get("cases", {})) == set(checks.CASES)
                     and all(isinstance(x, dict) and x.get("status") == "passed" and checks.passed(x) for x in replay["cases"].values()))
        owners_ok = (owners.get("status") == "confirmed" and bool(owners.get("confirmed_by"))
                     and bool(owners.get("confirmed_at")) and bool(owners.get("release_reviewers"))
                     and bool(owners.get("stop_owner")) and bool(owners.get("delete_owner")))
    except (OSError, ValueError, KeyError, TypeError):
        build, same, replay_ok, owners_ok = None, False, False, False
    ready = checks.passed(summary) and same and replay_ok
    return {"schema": "coach-readiness-v1", "status": "technical_pass" if ready else "failed",
            "regression": summary, "same_code": same, "rehearsal_passed": replay_ok,
            "build_id": build.get("build_id") if isinstance(build, dict) else None,
            "owners_confirmed": owners_ok, "handover_ready": ready and owners_ok,
            "release_authorized": False, "actual_llm_evaluation": "not_run", "public_readiness": "not_assessed"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junit", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--rehearsal", type=Path, required=True)
    parser.add_argument("--policy", type=Path, default=Path("docs/operations/coach-release-policy.toml"))
    parser.add_argument("--output", type=Path, default=Path("out/coach-check-summary.json"))
    parser.add_argument("--require-owners", action="store_true")
    args = parser.parse_args()
    outcome = report(args.junit, args.manifest, args.rehearsal, args.policy)
    checks.write_json(args.output, outcome)
    print(json.dumps(outcome, ensure_ascii=False))
    raise SystemExit(0 if outcome["status"] == "technical_pass" and (not args.require_owners or outcome["handover_ready"]) else 1)
