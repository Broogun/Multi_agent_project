"""M4: 입력 변경·정정·삭제 후의 재사용/쓰기 차단. 실제 API·실제 개인 자료 없음."""
from __future__ import annotations

import datetime as dt
import json

import pytest
from test_coach_app import _drive, _file_session
from test_coach_brains import ADOPT, D0, SUN, Fixed, history, live_week, row, start
from test_coach_service import Brain, adopt, live

from spending_agent.baseline.llm import ScriptedLLM, Step
from spending_agent.coach import lifecycle, ops
from spending_agent.coach.brains import Draft
from spending_agent.coach.brains.single import SingleBrain
from spending_agent.coach.engine.flows import month_flow
from spending_agent.coach.engine.rules import RuleEngine
from spending_agent.coach.service import FlowError
from spending_agent.coach.sim.llms import Recorder
from spending_agent.coach.store import Store


def offered():
    proposal = {"issue_id": "I1", "target": "배달", "action": "줄이기", "strength": {"per_week": 1}, "text": "확인해 볼까요?"}
    brain = Brain(onboarding=Draft(message="확인했어요", adopt=[{**adopt(), "type": "새 결제"}]),
                  reviews=[Draft(message="확인했어요", confirm=["I1"], proposals=[proposal])])
    service = live(brain)
    report = service.weekly(SUN)
    return service, report, report["proposals"][0]["proposal_id"]


def test_new_transaction_changes_forecast_and_old_report_cannot_be_reused():
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    report = sv.weekly(SUN)
    at = "2026-12-07T21:00:00"
    before = sv.current_forecast(at)
    sv.add_day([row("extra", "2026-12-07", amount=-12_345)], at)
    after = sv.current_forecast(at)
    assert after["expected"] == before["expected"] - 12_345
    assert not sv.report_status(report)["current"]
    with pytest.raises(lifecycle.DataChanged):
        sv.weekly(SUN)
    assert sv.store.reports()[-1] == report
    assert sv.weekly(dt.date(2026, 12, 13))["feedback_at"].startswith("2026-12-13")


@pytest.mark.parametrize("mutation", ["transaction", "goal", "protect", "consent"])
def test_changed_financial_or_permission_basis_blocks_new_acceptance(mutation):
    sv, report, pid = offered()
    at = "2026-12-06T21:01:00"
    if mutation == "transaction":
        sv.add_day([row("new", "2026-12-06", time="20:00")], at)
    elif mutation == "goal":
        sv.set_goal("다른 목표", 3_000_000, "2027-12-31", 0, at)
    elif mutation == "protect":
        q = next(q for q in sv.store.questions() if q["target"] == "지키고 싶은 지출")
        sv.answer(q["question_id"], at, text="배달은 지키고 싶어요")
    else:
        sv.set_ai_consent(False, [], at)
    assert not sv.proposal_current(pid) and not sv.report_status(report)["current"]
    with pytest.raises(FlowError, match="다음 점검"):
        sv.react(pid, "수락", "2026-12-06T21:02:00")
    assert sv.react(pid, "거절", "2026-12-06T21:02:00")["decision"] == "거절"


def test_reactions_do_not_invalidate_the_rest_of_the_same_offer_batch():
    sv, report, pid = offered()
    sv.react(pid, "보류", "2026-12-06T21:01:00")
    assert sv.report_status(report)["current"] and sv.proposal_current(pid)
    first = sv.react(pid, "수락", "2026-12-06T21:02:00")
    sv.add_day([row("new", "2026-12-07")], "2026-12-07T21:00:00")
    assert sv.react(pid, "수락", "2026-12-07T21:01:00") == first


def test_changed_input_during_judgment_discards_the_draft_and_can_retry():
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    before = sv.store.reports()
    def mutate(_):
        sv.add_day([row("late", "2026-12-06", amount=-2222)], "2026-12-06T20:00:00")
        return Draft(message="확인했어요")
    sv.brain = Fixed(mutate)
    with pytest.raises(lifecycle.DataChanged):
        sv.weekly(SUN)
    assert sv.store.reports() == before and ops.records(sv.store)[-1]["state"] == "blocked"
    sv.brain = Fixed()
    result = sv.weekly(SUN)
    assert result["meta"]["input_basis"]["advice_revision"] == sv.store.source_version()["advice"]


def test_rebuilt_baseline_facts_are_also_an_input_version():
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    def rebuild(_):
        sv.store.add_facts({"period": None}, "2026-12-06T20:00:00")
        return Draft(message="확인했어요")
    sv.brain = Fixed(rebuild)
    with pytest.raises(lifecycle.DataChanged):
        sv.weekly(SUN)
    assert len(sv.store.reports()) == 1


def test_transaction_revision_is_append_only_observed_and_idempotent():
    store = Store()
    user = store.user("u")
    original = row("T1", "2026-12-02", amount=-5000)
    user.add_rows([original], "2026-12-02T21:00:00")
    user.add_comment("T1", "옛 이유", "2026-12-02T21:01:00")
    replacement = {**original, "금액": -7000}
    assert user.change_transaction("e1", "T1", replacement, "2026-12-03T21:00:00")
    version = user.source_version()
    assert not user.change_transaction("e1", "T1", replacement, "2026-12-03T21:00:00")
    assert user.source_version() == version
    assert user.view("2026-12-02T22:00:00").rows[0]["금액"] == -5000
    current = user.view("2026-12-03T22:00:00")
    assert current.rows[0]["금액"] == -7000 and current.rows[0]["메모"] == "" and not current.comments
    assert json.loads(user._all("SELECT body FROM transactions WHERE user_id = ?")[0]["body"])["금액"] == -5000
    with pytest.raises(ValueError):
        user.change_transaction("e1", "T1", None, "2026-12-03T21:00:00")
    assert user.change_transaction("e2", "T1", None, "2026-12-04T21:00:00")
    assert not user.view("2026-12-04T22:00:00").rows
    with pytest.raises(ValueError, match="무효화"):
        user.add_comment("T1", "나중 글", "2026-12-05T00:00:00")


def test_refund_transfer_card_payment_and_duplicates_use_one_net_spend_rule():
    user = Store().user("u")
    purchase = row("purchase", "2026-12-02", amount=-20_000)
    refund = row("refund", "2026-12-03", amount=5000)
    card_payment = {**row("card", "2026-12-04", amount=-20_000), "타입": "이체", "대분류": "카드대금"}
    own_out = {**row("out", "2026-12-04", amount=-10_000), "타입": "이체", "대분류": "내부이체"}
    own_in = {**own_out, "거래ID": "in", "금액": 10_000}
    rows = [purchase, refund, card_payment, own_out, own_in]
    assert user.add_rows(rows, "2026-12-04T21:00:00") == 5
    version = user.source_version()
    assert user.add_rows(rows, "2026-12-05T21:00:00") == 0 and user.source_version() == version
    assert month_flow(user.view("2026-12-06").rows, "2026-12")["spend"] == 15_000


def test_amendment_refreshes_baseline_facts_without_rewriting_the_past():
    sv = start(Fixed(onboarding=ADOPT))
    before = sv.store.view(D0).facts
    original = history()[0]
    new = {**original, "금액": original["금액"] - 30_000}
    at = "2026-12-02T21:00:00"
    assert sv.amend_transaction("correct-history", original["거래ID"], new, at)
    assert sv.store.view(D0).facts == before
    assert sv.store.view(at).facts["cashflow"]["monthly_leftover"] == before["cashflow"]["monthly_leftover"] - 10_000


def test_failed_import_rolls_back_data_and_versions_together():
    sv = start(Fixed(onboarding=ADOPT))
    version = sv.store.source_version()
    with pytest.raises(ValueError):
        sv.add_day([row("fresh", "2026-12-02"), {**history()[0], "금액": -1}], "2026-12-02T21:00:00")
    assert sv.store.source_version() == version
    assert "fresh" not in {r["거래ID"] for r in sv.store.view("2026-12-03").rows}


def test_amended_purchase_does_not_reintroduce_old_comment_into_judgment():
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    view = sv.store.view("2026-12-06T20:00:00")
    removed = view.comments[0]
    sv.amend_transaction("cancel-current", removed["tx_id"], None, "2026-12-06T20:00:00")
    sv.weekly(SUN)
    assert removed["comment_id"] not in {c["comment_id"] for c in sv.brain.boards[-1].new_comments}


def test_deleted_generation_cannot_write_or_read_a_reconnected_generation():
    store = Store()
    old = store.user("u")
    old.add_rows([row("old", "2026-12-02")], "2026-12-02T21:00:00")
    old.erase()
    with pytest.raises(lifecycle.DataChanged):
        old.save_app_state({"private": "DO_NOT_RECREATE"})
    fresh = store.user("u")
    fresh.add_rows([row("fresh", "2026-12-03")], "2026-12-03T21:00:00")
    with pytest.raises(lifecycle.DataChanged):
        old.view("2026-12-04")
    with pytest.raises(lifecycle.DataChanged):
        old.add_rows([row("late", "2026-12-03")], "2026-12-03T21:01:00")
    assert [r["거래ID"] for r in fresh.view("2026-12-04").rows] == ["fresh"]


def test_erasure_during_work_does_not_recreate_reports_or_audit_rows():
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    def erase(_):
        sv.store.erase()
        return Draft(message="확인했어요")
    sv.brain = Fixed(erase)
    with pytest.raises(lifecycle.DataChanged):
        sv.weekly(SUN)
    assert not sv.store.reports() and not ops.records(sv.store) and sv.store.source_version() is None


def test_changed_inputs_do_not_write_an_evaluation_response_file(tmp_path):
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    def change(*_):
        sv.add_day([row("late", "2026-12-06")], "2026-12-06T20:00:00")
        return Step(text="DO_NOT_SAVE")
    path = tmp_path / "response.jsonl"
    sv.brain = SingleBrain(Recorder(ScriptedLLM(change), path), RuleEngine())
    with pytest.raises(lifecycle.DataChanged):
        sv.weekly(SUN)
    assert not path.exists()


def test_other_users_inputs_do_not_invalidate_my_operation():
    sv = start(Fixed(onboarding=ADOPT))
    live_week(sv)
    other = sv.store._s.user("other")
    sv.brain = Fixed(lambda _: (other.add_rows([row("other", "2026-12-02")], D0), Draft(message="확인했어요"))[1])
    assert sv.weekly(SUN)["kind"] == "weekly"


def test_model_or_code_policy_change_prevents_reusing_an_old_report(monkeypatch):
    sv, report, _ = offered()
    monkeypatch.setattr(lifecycle, "VERSION", "changed-policy")
    assert not sv.report_status(report)["current"]
    with pytest.raises(lifecycle.DataChanged):
        sv.weekly(SUN)


def test_home_forecast_uses_current_data_and_stale_actions_are_marked(tmp_path):
    session = _file_session(tmp_path / "screen.db")
    _drive(session, 6)
    before = session.snapshot()
    assert session.reports
    session.clock += dt.timedelta(minutes=1)
    at = session.clock.isoformat()
    session.service.add_day([row("extra", session.day.isoformat(), amount=-7777)], at)
    after = session.snapshot()
    assert after["home"]["forecast"]["expected"] == before["home"]["forecast"]["expected"] - 7777
    assert after["reports"][0]["stale"] and all(p["available"] is False for p in after["reports"][0]["proposals"])


def test_versions_survive_restart_and_legacy_report_is_only_an_archive(tmp_path):
    path = tmp_path / "restart.db"
    session = _file_session(path)
    _drive(session, 6)
    version = session.service.store.source_version()
    report = session.reports[-1]
    session.service.store.close()
    fresh = _file_session(path)
    assert fresh.service.store.source_version() == version and fresh.service.report_status(report)["current"]
    legacy = {**report, "meta": {k: v for k, v in report["meta"].items() if k != "input_basis"}}
    assert not fresh.service.report_status(legacy)["current"]


@pytest.mark.parametrize("old_basis", [True, "old", {}, {"advice_revision": True}, {"advice_revision": 0}])
def test_malformed_legacy_basis_is_held_instead_of_reused(old_basis):
    sv, report, _ = offered()
    old = {**report, "meta": {**report["meta"], "input_basis": old_basis}}
    assert not sv.report_status(old)["current"]
    assert not lifecycle.proposal_current(sv, old)
