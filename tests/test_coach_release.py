"""M5: 원문 없는 변경 근거, 운영 중단 세대, 오프라인 증거 집계. 실제 API 없음."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from test_coach_app import AppSessionN1
from test_coach_brains import ADOPT, SUN, Fixed, live_week, start
from test_coach_ops import Worker, invoke

from spending_agent.baseline.llm import ScriptedLLM, Step
from spending_agent.coach import checks, consent, control, ops, provenance
from spending_agent.coach.brains.single import SingleBrain
from spending_agent.coach.engine.rules import RuleEngine
from spending_agent.coach.sim import stub


@pytest.fixture(autouse=True)
def isolated_control(monkeypatch):
    monkeypatch.setenv("COACH_LLM_ENABLED", "1")
    monkeypatch.delenv("COACH_LLM_CONTROL_FILE", raising=False)


def configured_control(tmp_path, monkeypatch):
    path = tmp_path / "control.json"
    initial = control.write(path, True)
    monkeypatch.setenv("COACH_LLM_CONTROL_FILE", str(path))
    return path, initial


def test_operator_stop_and_recovery_use_the_live_file_without_restart(tmp_path, monkeypatch):
    path, _ = configured_control(tmp_path, monkeypatch)
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    llm = stub.stub_llm()
    sv.brain = SingleBrain(llm, RuleEngine())
    reports = sv.store.reports()
    control.write(path, False)
    with pytest.raises(consent.RequestBlocked):
        sv.weekly(SUN)
    assert not llm.inputs and sv.store.reports() == reports
    assert ops.records(sv.store)[-1]["state"] == "blocked"
    control.write(path, True)
    report = sv.weekly(SUN)
    assert report["kind"] == "weekly" and llm.inputs
    assert ops.records(sv.store)[-1]["state"] == "completed"


def test_stop_then_resume_does_not_reactivate_an_old_response(tmp_path, monkeypatch):
    path, initial = configured_control(tmp_path, monkeypatch)
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    reports = sv.store.reports()
    def interrupted(*_):
        control.write(path, False)
        control.write(path, True)
        return Step(text="{}", usage={"input_tokens": 2, "output_tokens": 3})
    llm = ScriptedLLM(interrupted)
    sv.brain = SingleBrain(llm, RuleEngine())
    with pytest.raises(consent.RequestBlocked):
        sv.weekly(SUN)
    assert len(llm.inputs) == 1 and sv.store.reports() == reports
    assert control.state()["enabled"] and control.state()["revision"] != initial["revision"]
    assert ops.records(sv.store)[-1]["state"] == "blocked"
    assert ops.records(sv.store, "provider_calls")[-1]["usage"]["output_tokens"] == 3


def test_stop_before_first_call_rejects_the_old_operation(tmp_path, monkeypatch):
    path, _ = configured_control(tmp_path, monkeypatch)
    llm = ScriptedLLM(lambda *_: Step(text="{}"))
    def work():
        control.write(path, False)
        control.write(path, True)
        return invoke(llm)
    worker = Worker(work)
    with pytest.raises(consent.RequestBlocked):
        worker.run()
    assert not llm.inputs and not ops.records(worker.store, "provider_calls")


@pytest.mark.parametrize("raw", ["{}", "null", "not-json", "x" * 1025,
                                  '{"enabled":1,"revision":"' + "a" * 32 + '"}',
                                  '{"enabled":true,"revision":"bad"}'])
def test_unreadable_control_fails_closed_without_clobbering_files(tmp_path, monkeypatch, raw):
    path = tmp_path / "other-file.json"
    path.write_text(raw, encoding="utf-8")
    monkeypatch.setenv("COACH_LLM_CONTROL_FILE", str(path))
    with pytest.raises(consent.RequestBlocked):
        control.require()
    with pytest.raises(ValueError):
        control.write(path, True)
    assert path.read_text(encoding="utf-8") == raw


def test_missing_control_file_and_environment_stop_override_enable(tmp_path, monkeypatch):
    path, _ = configured_control(tmp_path, monkeypatch)
    monkeypatch.setenv("COACH_LLM_ENABLED", "0")
    with pytest.raises(consent.RequestBlocked):
        control.require()
    monkeypatch.setenv("COACH_LLM_ENABLED", "1")
    path.unlink()
    with pytest.raises(consent.RequestBlocked):
        control.require()


def test_local_calculation_continues_when_external_ai_is_paused(tmp_path, monkeypatch):
    path, _ = configured_control(tmp_path, monkeypatch)
    control.write(path, False)
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    assert sv.weekly(SUN)["kind"] == "weekly"
    assert not ops.records(sv.store, "provider_calls")


def test_report_and_call_use_server_owned_release_metadata(monkeypatch):
    from spending_agent.coach.brains import Draft
    monkeypatch.setenv("PRIVATE_API_SECRET", "PRIVATE_MARKER")
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    sv.brain = Fixed(Draft(message="확인했어요", meta={"release": {"build_id": "FORGED"}}))
    report = sv.weekly(SUN)
    run = ops.records(sv.store)[-1]
    assert report["meta"]["release"] == run["release"] == provenance.manifest(sv)
    assert report["meta"]["release"]["build_id"] != "FORGED"
    assert "PRIVATE_MARKER" not in json.dumps(run)
    sv.brain = SingleBrain(stub.stub_llm(), RuleEngine())
    worker = Worker(lambda: invoke(ScriptedLLM(lambda *_: Step(text="{}"))))
    worker.run()
    call = ops.records(worker.store, "provider_calls")[-1]
    assert call["build_id"] == provenance.build()["build_id"]
    assert call["versions"] == provenance.build()["components"]
    assert call["model"] and "PRIVATE_MARKER" not in json.dumps(call)


def test_mutating_manifest_does_not_change_the_process_build():
    original = provenance.build()
    changed = provenance.build()
    changed["policies"].clear()
    changed["components"]["prompts"] = "FORGED"
    assert provenance.build() == original


def test_junit_counts_gaps_without_copying_test_or_error_content(tmp_path):
    path = tmp_path / "results.xml"
    path.write_text('<testsuite><testcase name="PRIVATE_MARKER"/><testcase><failure>PRIVATE_MARKER</failure></testcase>'
                    '<testcase><error>PRIVATE_MARKER</error></testcase><testcase><skipped/></testcase>'
                    '<testcase><skipped type="pytest.xfail">PRIVATE_MARKER</skipped></testcase></testsuite>', encoding="utf-8")
    summary = checks.summarize(path)
    assert summary["counts"] == {"passed": 1, "failed": 1, "errors": 1, "skipped": 1, "xfailed": 1}
    assert summary["status"] == "failed" and summary["deselected"] is None
    assert "PRIVATE_MARKER" not in json.dumps(summary)


@pytest.mark.parametrize("raw", [None, "<broken", "<testsuite/>"])
def test_missing_or_empty_test_evidence_cannot_pass(tmp_path, raw):
    path = tmp_path / "result.xml"
    if raw is not None:
        path.write_text(raw, encoding="utf-8")
    summary = checks.summarize(path)
    assert summary["status"] == "unavailable" and not checks.passed(summary)


def readiness(tmp_path):
    spec = importlib.util.spec_from_file_location("coach_readiness_script", Path(__file__).parents[1] / "scripts/report_coach_checks.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    junit, manifest, rehearsal, policy = [tmp_path / name for name in ("junit.xml", "build.json", "rehearsal.json", "policy.toml")]
    junit.write_text('<testsuite><testcase/><testcase><skipped type="pytest.xfail"/></testcase></testsuite>', encoding="utf-8")
    build = provenance.build()
    checks.write_json(manifest, build)
    replay = {"build": build, "mode": "offline_fake", "status": "passed",
              "cases": {name: {"status": "passed", "counts": {"passed": 1}} for name in checks.CASES}}
    checks.write_json(rehearsal, replay)
    policy.write_text('[owners]\nstatus="proposed"\n', encoding="utf-8")
    return module, (junit, manifest, rehearsal, policy), replay


def test_technical_checks_do_not_authorize_release_or_confirm_owners(tmp_path):
    module, paths, _ = readiness(tmp_path)
    result = module.report(*paths)
    assert result["status"] == "technical_pass" and result["regression"]["counts"]["xfailed"] == 1
    assert not result["owners_confirmed"] and not result["handover_ready"] and not result["release_authorized"]
    assert result["actual_llm_evaluation"] == "not_run" and result["public_readiness"] == "not_assessed"


@pytest.mark.parametrize("fault", ["code", "missing_case", "skipped", "malformed"])
def test_incomplete_or_changed_rehearsal_evidence_blocks_readiness(tmp_path, fault):
    module, paths, replay = readiness(tmp_path)
    if fault == "code":
        replay["build"]["code"] = "WRONG"
    elif fault == "missing_case":
        replay["cases"].pop("attack")
    elif fault == "skipped":
        replay["cases"]["attack"]["status"] = "passed_with_gaps"
    else:
        replay["cases"] = []
    checks.write_json(paths[2], replay)
    result = module.report(*paths)
    assert result["status"] == "failed" and not result["handover_ready"]


def test_user_can_see_unspecified_local_consent_and_operator_modes(tmp_path, monkeypatch):
    session = AppSessionN1()
    assert "미지정" in session.snapshot()["analysis_status"]
    session.mode = {"id": "oracle", "real": False}
    assert "로컬" in session.snapshot()["analysis_status"]
    session.mode = {"id": "gpt", "real": True}
    assert "꺼짐" in session.snapshot()["analysis_status"]
    assert session.connect(["거래"], ai_consent=True)
    assert "필요한 정보만" in session.snapshot()["analysis_status"]
    path, _ = configured_control(tmp_path, monkeypatch)
    control.write(path, False)
    assert "운영 중지" in session.snapshot()["analysis_status"]
