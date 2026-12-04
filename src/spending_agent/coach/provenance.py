"""원문 없는 배포/구성 근거. 입력·실제 시스템 프롬프트/도구 인자를 해시하지 않는다."""
from __future__ import annotations

import copy
import functools
import hashlib
import importlib.metadata
import json
import platform
import re
import sqlite3
import subprocess
from pathlib import Path

from . import lifecycle

VERSION = "coach-provenance-v1"


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]


def _sources(paths):
    root = Path(__file__).parent
    return digest([(p.relative_to(root).as_posix(), p.read_text(encoding="utf-8")) for p in sorted(paths)])


@functools.lru_cache(maxsize=1)
def _build():
    from . import claims, consent, control, money, ops, proposal_limits, security
    root = Path(__file__).parent
    repo = root.parents[2]
    commit, dirty = None, None
    try:
        got = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, timeout=2, check=True).stdout.strip()
        if re.fullmatch(r"[a-f0-9]{40,64}", got):
            commit = got
        dirty = bool(subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=repo,
                                    capture_output=True, text=True, timeout=2, check=True).stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    libraries = {}
    for name in ("langgraph", "openai", "anthropic"):
        try:
            libraries[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            libraries[name] = None
    result = {"schema": VERSION, "code": lifecycle.code_version(), "commit": commit, "tracked_dirty": dirty,
              "python": platform.python_version(), "sqlite": sqlite3.sqlite_version, "libraries": libraries,
              "components": {"prompts": _sources([root / "brains/prompts.py"]),
                             "tools": _sources([root / f"brains/{name}.py" for name in ("loop", "toolbox", "search_tools", "single", "multi", "duo", "dynamic")]),
                             "calculation": _sources(root.joinpath("engine").glob("*.py"))},
              "policies": {"claims": claims.POLICY, "money": money.POLICY, "consent": consent.VERSION,
                           "egress": security.POLICY_VERSION, "execution": ops.VERSION,
                           "lifecycle": lifecycle.VERSION, "control": control.VERSION,
                           "proposal_limits": proposal_limits.VERSION}}
    return {**result, "build_id": digest(result)}


def build():
    return copy.deepcopy(_build())


def manifest(service):
    config = lifecycle.configuration(service)
    return {**build(), "configuration": config}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(build(), ensure_ascii=False, indent=2), encoding="utf-8")
