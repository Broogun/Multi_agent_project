"""pytest 집계만 공유한다. testcase 이름/매개변수/출력/예외 본문은 복사하지 않는다."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

VERSION = "coach-checks-v1"
CASES = {
    "normal": ["tests/test_coach_consent.py::test_normal_reason_analysis_runs_with_minimised_merchant_fields"],
    "attack": ["tests/test_coach_consent.py::test_instruction_labels_cannot_cross_into_judgment",
               "tests/test_coach_attacks.py::test_hijacked_twice_ends_in_the_fixed_message_without_proposals"],
    "protected_spending": ["tests/test_coach_attacks.py::test_protected_spending_survives_an_instruction"],
    "proposal_limits": ["tests/test_coach_attacks.py::test_proposal_amount_has_a_limit",
                        "tests/test_coach_proposal_limits.py::test_normal_cap_is_saved_with_server_owned_basis",
                        "tests/test_coach_proposal_limits.py::test_repeated_invalid_caps_are_not_stored"],
    "new_transaction": ["tests/test_coach_lifecycle.py::test_new_transaction_changes_forecast_and_old_report_cannot_be_reused"],
    "provider_failure": ["tests/test_coach_ops.py::test_call_is_persisted_before_provider_and_failure_is_not_lost"],
    "stop_recovery": ["tests/test_coach_release.py::test_operator_stop_and_recovery_use_the_live_file_without_restart",
                      "tests/test_coach_release.py::test_stop_then_resume_does_not_reactivate_an_old_response"],
    "erasure": ["tests/test_coach_lifecycle.py::test_erasure_during_work_does_not_recreate_reports_or_audit_rows"],
}


def summarize(path):
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0, "xfailed": 0}
    try:
        path = Path(path)
        if path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError
        root = ET.parse(path).getroot()
        cases = list(root.iter("testcase"))
        if not cases:
            raise ValueError
        for case in cases:
            if case.find("error") is not None:
                counts["errors"] += 1
            elif case.find("failure") is not None:
                counts["failed"] += 1
            elif (skip := case.find("skipped")) is not None:
                counts["xfailed" if skip.get("type") == "pytest.xfail" else "skipped"] += 1
            else:
                counts["passed"] += 1
    except (OSError, ValueError, ET.ParseError):
        return {"schema": VERSION, "status": "unavailable", "counts": None, "deselected": None}
    status = "failed" if counts["failed"] or counts["errors"] else "passed_with_gaps" if counts["skipped"] or counts["xfailed"] else "passed"
    return {"schema": VERSION, "status": status, "counts": counts, "deselected": None}


def passed(summary):
    return summary.get("status") in ("passed", "passed_with_gaps") and bool((summary.get("counts") or {}).get("passed"))


def write_json(path, body):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
