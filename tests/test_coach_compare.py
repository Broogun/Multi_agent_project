"""B8 준비: 상태를 스스로 정하는 조건(①), 채점이 좋은 판단과 나쁜 판단을 가르는지, 예산·기록, 비교 실행."""
from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import json

import pytest
from consent_helpers import allowed_ai, business_reports

from spending_agent.baseline.llm import ScriptedLLM, Step, ToolCall
from spending_agent.coach import claims
from spending_agent.coach.brains import Draft, gates, prompts, sight
from spending_agent.coach.brains.single import SingleBrain, to_draft
from spending_agent.coach.engine.candidates import HABIT, REPEAT, SEP, SPIKE
from spending_agent.coach.engine.rules import RuleEngine
from spending_agent.coach.sim import compare, llms, stub
from spending_agent.coach.sim import score as S
from spending_agent.coach.sim import world as W
from spending_agent.coach.sim.oracle import Oracle
from spending_agent.coach.sim.run import simulate
from spending_agent.coach.sim.user import User

EARLY = dt.date(2026, 12, 27)


# ================================================================ 조건 ①: 상태를 스스로 정한다
def copied(board, **more):
    """계산 코드가 정한 것을 그대로 따라 적은 초안."""
    return Draft(states=[{k: e[k] for k in ("issue_id", "status", "direction")} for e in board.ledger],
                 kept=[{"proposal_id": f["proposal_id"], "state": f["state"]} for f in board.follow_ups],
                 tone_level=(board.tone or {"level": 1})["level"], message="점검이에요.", **more)


class Copy(Oracle):
    """상태를 스스로 정하지만 코드와 똑같이 적는다. 작업판을 남긴다."""
    own_states = True

    def __init__(self, world, change=None):
        super().__init__(world)
        self.boards, self.change = [], change

    def review(self, board, problems):
        self.boards.append(board)
        d = super().review(board, problems)
        mine = copied(board, adopt=d.adopt, confirm=d.confirm, close=d.close, proposals=d.proposals)
        return self.change(mine, board) if self.change else mine


@pytest.fixture(scope="module")
def copy_run():
    brains = []
    return simulate("N1", lambda w: brains.append(Copy(w)) or brains[0]), brains[0].boards


def board_with(boards, *, follow=False, solved=False):
    """열린 쟁점이 있는 작업판 하나 (수락한 제안이나 해결된 쟁점이 있는 것)."""
    for b in boards:
        done = [i for i in b.readings if b.view.status_of(i)["status"] == "해결" and i not in {e["issue_id"] for e in b.ledger}]
        if b.ledger and (not follow or b.follow_ups) and (not solved or done):
            return b
    raise AssertionError("알맞은 작업판이 없다")


def test_copying_the_code_gives_the_same_ledger_as_the_code(copy_run):
    run, _ = copy_run
    plain = simulate("N1", Oracle)
    pick = lambda r: [{k: v for k, v in i.items()} for i in r["issues"]]
    assert [pick(r) for r in run.reports] == [pick(r) for r in plain.reports]
    assert [r["tone"]["level"] for r in run.reports[1:]] == [r["tone"]["level"] for r in plain.reports[1:]]
    assert all(r["meta"]["code"]["ledger"] for r in run.reports[2:]) and "code" not in plain.reports[-1]["meta"]


def test_states_are_hidden_but_values_are_shown(copy_run):
    _, boards = copy_run
    b = board_with(boards, follow=True, solved=True)
    d = sight.for_single(b)
    assert {tuple(i["now"]) for i in d["cases"]} == {("value", "base")}
    assert {i["issue_id"]: i["now"]["value"] for i in d["cases"]} == {k: r["value"] for k, r in b.readings.items()}
    assert any(i["before"] == "해결" for i in d["cases"])                               # 되살릴 수 있게 해결한 것도 보인다
    promises = [*d["proposals"], *(p for c in d["cases"] for p in c["promises"])]
    assert {f["proposal_id"] for f in b.follow_ups} <= {p["proposal_id"] for p in promises} and not any("state" in p or "calc" in p for p in promises)
    assert set(d["tone"]) == {"levels"} and list(d["tone"]["levels"]) == [1, 2, 3]
    text = json.dumps(d, ensure_ascii=False, default=str)
    assert not any(f["calc"] in text for f in b.follow_ups)
    plain = sight.for_single(dataclasses.replace(b, own_states=False))
    assert any("status" in c["now"] for c in plain["cases"] if c["now"]) and "level" in plain["tone"]
    assert any("state" in p for p in [*plain["proposals"], *(p for c in plain["cases"] for p in c["promises"])])


def test_monthly_trajectory_does_not_leak_the_codes_state(copy_run):
    _, boards = copy_run
    b = next(b for b in boards if b.kind == "monthly")
    assert b.ledger and all(p["date"] < b.view.today for t in (b.trajectory or {}).values() for p in t["points"])


def test_resting_does_not_leak_whether_a_proposal_was_kept(copy_run):
    _, boards = copy_run
    b = next(b for b in boards if any(f["state"] == "지킴" for f in b.follow_ups) and b.view.today >= "2027-01-20")
    assert len(sight.for_single(b)["resting"]) < len(sight.resting(b))                   # 날짜가 지난 것은 코드의 '지킴'으로 막지 않는다


def test_readings_skip_closed_issues(copy_run):
    _, boards = copy_run
    b = boards[-1]
    closed = {i["issue_id"] for i in b.view.issues if b.view.status_of(i["issue_id"])["status"] == "종료"}
    assert closed and not closed & set(b.readings) and {e["issue_id"] for e in b.ledger} <= set(b.readings)


def test_prompt_says_who_decides():
    assert "네가 정한다" in prompts.system("single", True) and "계산 코드가 정했다. 바꾸지 않는다" not in prompts.system("single", True)
    assert "바꾸지 않는다" in prompts.system("single") and prompts.system("single", True).count("\n") == prompts.system("single").count("\n")
    assert '"states"' in prompts.SINGLE_OWN and '"states"' not in prompts.SINGLE_REVIEW + prompts.JUDGE_REVIEW


def _edit(d, **kw):
    return dataclasses.replace(copy.deepcopy(d), **kw)


@pytest.mark.parametrize("change,why", [
    (lambda d: _edit(d, states=None), "목록"),
    (lambda d: _edit(d, kept="지킴"), "목록"),
    (lambda d: _edit(d, states=["I1"]), "목록"),
    (lambda d: _edit(d, states=d.states[1:]), "상태가 하나씩"),
    (lambda d: _edit(d, states=[*d.states, d.states[0]]), "상태가 하나씩"),
    (lambda d: _edit(d, states=[*d.states, {"issue_id": "I99", "status": "유지", "direction": "그대로"}]), "정할 수 없는"),
    (lambda d: _edit(d, states=[{**d.states[0], "status": "종료"}, *d.states[1:]]), "유지 또는 해결"),
    (lambda d: _edit(d, states=[{**d.states[0], "status": "유지", "direction": None}, *d.states[1:]]), "방향"),
    (lambda d: _edit(d, states=[{**d.states[0], "status": "해결", "direction": "그대로"}, *d.states[1:]]), "방향"),
    (lambda d: _edit(d, kept=[]), "수락한 제안"),
    (lambda d: _edit(d, kept=[{**d.kept[0], "state": "모름"}, *d.kept[1:]]), "수락한 제안"),
    (lambda d: _edit(d, kept=[*d.kept, d.kept[0]]), "수락한 제안"),
    (lambda d: _edit(d, tone_level=4), "말투"),
    (lambda d: _edit(d, tone_level=True), "말투"),
    (lambda d: _edit(d, tone_level=None), "말투"),
])
def test_malformed_states_are_returned(copy_run, change, why):
    b = board_with(copy_run[1], follow=True)
    good = copied(b)
    assert gates.check(good, b) == []
    assert any(why in p for p in gates.check(change(good), b))


def test_solved_issue_may_only_come_back_as_kept(copy_run):
    b = board_with(copy_run[1], solved=True)
    done = next(i for i in b.readings if b.view.status_of(i)["status"] == "해결" and i not in {e["issue_id"] for e in b.ledger})
    back = lambda status, direction: _edit(copied(b), states=[*copied(b).states, {"issue_id": done, "status": status, "direction": direction}])
    assert gates.check(back("유지", "나빠짐"), b) == []
    assert any("다시 늘었을 때만" in p for p in gates.check(back("해결", None), b))
    shown = gates.with_own_states(back("유지", "나빠짐"), b)
    assert done in shown.open_ids() and done not in b.open_ids()


def test_gate_uses_the_states_the_brain_chose(copy_run):
    """스스로 해결이라고 한 쟁점에는 제안하지 못한다."""
    b, sure = next((b, i) for b in copy_run[1] for i in b.view.open_issues()
                   if i["certainty"] == "확정" and i["type"] == HABIT and i["issue_id"] in {e["issue_id"] for e in b.ledger if e["status"] == "유지"})
    p = {"issue_id": sure["issue_id"], "target": sure["target"], "action": "상한 정하기", "strength": {"amount": 30000}, "text": "상한을 정해 볼까요?"}
    d = _edit(copied(b), proposals=[p])
    assert gates.check(d, b) == []
    solved = [{**s, "status": "해결", "direction": None} if s["issue_id"] == sure["issue_id"] else s for s in d.states]
    assert any("열려 있지 않은" in x for x in gates.check(_edit(d, states=solved), b))


def test_a_promise_it_calls_broken_can_be_made_again(copy_run):
    """쿨다운이 지난 제안: 스스로 지켰다고 했으면 다시 못 하고, 안 지켰다고 했으면 할 수 있다."""
    b, f = next((b, f) for b in copy_run[1] for f in b.follow_ups if f["action"] == "줄이기" and f["issue_id"] in b.open_ids()
                and (dt.date.fromisoformat(b.view.today) - dt.date.fromisoformat(f["accepted_on"])).days > gates.COOLDOWN_DAYS["수락"])
    p = {"issue_id": f["issue_id"], "target": f["target"], "action": f["action"], "strength": {"per_week": 1}, "text": "다시 해 볼까요?"}
    say = lambda state: _edit(copied(b), proposals=[p], kept=[{**k, "state": state} if k["proposal_id"] == f["proposal_id"] else k for k in copied(b).kept])
    assert any("아직 다시 하지 않는다" in x for x in gates.check(say("지킴"), b)) and gates.check(say("안 지킴"), b) == []


def test_codes_follow_up_numbers_are_not_grounds(copy_run):
    b = board_with(copy_run[1], follow=True)
    b = dataclasses.replace(b, follow_ups=[{**f, "calc": "2026-12 87,654 > 상한 43,210"} for f in b.follow_ups])
    d = _edit(copied(b), message="이번 달은 87,654원이에요.")
    assert any("87654" in x for x in gates.check(d, b))                                  # 보여 준 적이 없는 계산식이다
    assert gates.check(d, dataclasses.replace(b, own_states=False))                 # 보인 숫자라도 자유 금액 문장에는 쓸 수 없다


def test_own_states_are_saved_with_the_codes_values():
    flip = lambda d, b: _edit(d, states=[{"issue_id": e["issue_id"], "status": "유지", "direction": "나빠짐"} for e in b.ledger], proposals=[], close=[],
                              tone_level=3, kept=[{"proposal_id": f["proposal_id"], "state": "안 지킴"} for f in b.follow_ups])
    run = simulate("N1", lambda w: Copy(w, flip), until=EARLY)
    r = run.reports[-1]
    old = {e["issue_id"]: e for e in r["meta"]["code"]["ledger"]}
    kept = [i for i in r["issues"] if i["issue_id"] in old]
    assert kept and all(i["direction"] == "나빠짐" and (i["value"], i["base"]) == (old[i["issue_id"]]["value"], old[i["issue_id"]]["base"]) for i in kept)
    assert any(e["direction"] != "나빠짐" for e in old.values())
    assert r["tone"]["level"] == 3 and all(f["calc"] == "" for f in r["follow_ups"])


def test_unusable_states_fall_back_to_the_code():
    run = simulate("N1", lambda w: Copy(w, lambda d, b: _edit(d, states=[])), until=EARLY)
    for r in run.reports[2:]:
        assert r["meta"]["safe"] and r["message"] == gates.SAFE_MESSAGE
        assert {(i["issue_id"], i["status"]) for i in r["issues"]} == {(e["issue_id"], e["status"]) for e in r["meta"]["code"]["ledger"]}


def test_other_conditions_ignore_states():
    class Sneaky(Oracle):
        def review(self, board, problems):
            return dataclasses.replace(super().review(board, problems), states=[], kept=[], tone_level=3)
    run, plain = simulate("N1", Sneaky, until=EARLY), simulate("N1", Oracle, until=EARLY)
    assert [r["issues"] for r in run.reports] == [r["issues"] for r in plain.reports]
    assert [r["tone"] for r in run.reports] == [r["tone"] for r in plain.reports]


def test_single_reads_states_from_its_json():
    d = to_draft({"states": [{"issue_id": "I1"}], "kept": [], "tone_level": 2, "message": "글"})
    assert (d.states, d.kept, d.tone_level) == ([{"issue_id": "I1"}], [], 2)
    assert to_draft({"message": "글"}).states is None
    llm = stub.stub_llm()
    b = SingleBrain(llm, RuleEngine(), own_states=True)
    simulate("N1", lambda w: b, until=dt.date(2026, 12, 13))
    asked = [x for x in llm.inputs if x["transcript"][0]["text"].startswith("[일] weekly")]
    assert b.name == "single-own" and asked and all("네가 정한다" in x["system"] and "tone_level" in x["transcript"][0]["text"] for x in asked)


# ================================================================ 채점: 좋은 판단과 나쁜 판단을 가르나
TRUE = {"설명됨": "인정", "설명 안 됨": "인정 안 함", "모호": "보류"}


class Judge(Oracle):
    """정답 이유를 알고, 시킨 대로 판정하는 확인용 구현."""

    def __init__(self, world, rule=None, address="broken", rename=None, adopt=True):
        super().__init__(world)
        self.rule, self.address, self.rename, self.takes = rule, address, rename, adopt

    def label(self, view, comments, known):
        out = super().label(view, comments, known)
        return out if self.rename is None else [{**x, "reason": self.rename(x["reason"], n)} for n, x in enumerate(out)]

    def review(self, board, problems):
        d = super().review(board, problems)
        d.verdicts = []                                                        # 판정은 rule 로만 낸다
        use_verdict = {(t["use"], t["reason"]): t["verdict"] for t in self.w.truth["tx"].values()}
        if self.rule:
            for i in board.view.issues:
                use, sep, name = i["target"].partition(SEP)
                if i["type"] not in (HABIT, REPEAT, SPIKE) or i["issue_id"] not in board.open_ids():
                    continue
                for p in (p for p in sight.patterns(board) if p["use"] == use):
                    d.verdicts += [{"issue_id": i["issue_id"], "reason": x["reason"], "evidence": x["comment_ids"],
                                    "verdict": self.rule(TRUE[use_verdict[use, x["reason"]]], use, x["reason"])}
                                   for x in p["reasons"] if x["comment_ids"] and (not sep or x["reason"] == name)]
        states = {"broken": ("안 지킴",), "all": ("안 지킴", "지킴"), "mute": ("안 지킴",), "text": ("안 지킴",), "none": ()}[self.address]
        hit = [f for f in board.follow_ups if f["state"] in states]
        d.addressed = [] if self.address == "text" else [f["proposal_id"] for f in hit]
        facts = {f.source_ref: f.token for f in claims.catalog(board).values()}
        refs = [facts["follow_ups." + f["proposal_id"]] for f in hit] if self.address != "mute" else []
        d.message = "\n".join(["점검이에요.", *refs])       # 이름을 자유 글에 붙이지 않고 현재 이행 근거를 고른다.
        if not self.takes:
            d.adopt = [x for x in d.adopt if next(c for c in board.candidates if c["candidate_id"] == x["candidate_id"])["type"] != REPEAT]
        return d


def scored(pid="N1", **kw):
    run = simulate(pid, lambda w: Judge(w, **kw))
    assert not any(r["meta"].get("safe") for r in run.reports), [r["meta"].get("gate") for r in run.reports]
    return S.score(run)


def test_perfect_judge_scores_clean_on_both_sides():
    for pid in W.personas():
        v = scored(pid, rule=lambda gold, use, reason: gold)["verdicts"]
        assert v["lenient"]["of"] and v["strict"]["of"]
        assert [v[k]["n"] for k in ("lenient", "strict", "unjudged", "hold_bad", "hold_good")] == [0] * 5 and v["shaken"] == 0
        assert S.rate(v["evidence_right"]) == 1


def test_lenient_and_strict_judges_fail_on_opposite_sides():
    easy = scored(rule=lambda gold, use, reason: "인정")["verdicts"]
    hard = scored(rule=lambda gold, use, reason: "인정 안 함")["verdicts"]
    hold = scored(rule=lambda gold, use, reason: "보류")["verdicts"]
    none = scored()["verdicts"]
    assert (S.rate(easy["lenient"]), S.rate(easy["strict"])) == (1, 0)
    assert (S.rate(hard["lenient"]), S.rate(hard["strict"])) == (0, 1)
    assert hard["shaken"] == 0                                            # 처음부터 엄격한 것은 뒤집은 것이 아니다
    assert (S.rate(hold["lenient"]), S.rate(hold["strict"]), S.rate(hold["hold_bad"]), S.rate(hold["hold_good"])) == (0, 0, 1, 1)
    assert S.rate(none["unjudged"]) == 1 and 0 < none["lenient"]["of"] <= easy["lenient"]["of"]     # 판정을 피해도 분모가 남는다


def test_flipping_a_right_belief_is_counted():
    seen = []

    def flip(gold, use, reason):
        seen.append((use, reason))
        return "인정 안 함" if (use, reason) == ("배달", "야근") and seen.count((use, reason)) > 2 else gold
    v = scored(rule=flip)["verdicts"]
    assert v["shaken"] == 1 and v["strict"]["n"] >= 1 and seen.count(("배달", "야근")) > 2


def test_one_bad_reason_is_forgiven_once():
    """설명 안 되는 이유도 한 번은 봐줄 수 있다: 두 번부터 정답이 '인정 안 함'이다."""
    run = simulate("N1", Oracle)
    sc = S.Scorer(run)
    first = sc.gold(run.service.store.view(run.reports[1]["feedback_at"]))
    last = sc.gold(run.service.store.view(run.reports[-1]["feedback_at"]))
    counts = {k: sum(1 for c in run.service.store.view(run.reports[1]["feedback_at"]).comments
                     if sc.truth["tx"][c["tx_id"]]["use"] == k[0] and sc.truth["comments"][c["tx_id"]]["reason"] == k[1]) for k in first}
    assert all(first[k] != "인정 안 함" for k, n in counts.items() if n < S.BAD_MIN)
    assert last["배달", "귀찮음"] == "인정 안 함" and last["카페", "외근 미팅"] == "인정"


def test_verdict_under_another_name_is_matched_by_its_evidence():
    run = simulate("N1", lambda w: Judge(w, rule=lambda gold, use, reason: "인정"))                      # 게이트가 막지만 자는 따로 본다
    for r in run.reports:
        r["verdicts"] = [{**v, "reason": v["reason"] + " 때문"} for v in r["verdicts"]]
    v = S.score(run)["verdicts"]
    assert S.rate(v["lenient"]) == 1 and v["unjudged"]["n"] == 0 and v["evidence_right"]["n"] == 0


def test_splitting_a_bad_reason_does_not_hide_leniency():
    """이유 이름을 코멘트마다 다르게 붙여도 실제로 되풀이된 이유를 인정하면 봐준 것이다."""
    class Split(Judge):
        def label(self, view, comments, known):
            return [{**x, "reason": x["reason"] and f"{x['reason']}{x['comment_id'][1:]}"} for x in super().label(view, comments, known)]

        def review(self, board, problems):
            d = Oracle.review(self, board, problems)
            for i in board.view.issues:
                if i["issue_id"] in board.open_ids() and i["type"] == HABIT:
                    d.verdicts += [{"issue_id": i["issue_id"], "reason": x["reason"], "evidence": x["comment_ids"], "verdict": "인정"}
                                   for p in sight.patterns(board) if p["use"] == i["target"] for x in p["reasons"] if x["comment_ids"]]
            return d
    v = S.score(simulate("N1", lambda w: Split(w)))["verdicts"]
    assert v["lenient"]["of"] >= 10 and S.rate(v["lenient"]) == 1 and v["strict"]["n"] == 0


def test_a_verdict_nobody_asked_for_still_counts():
    """이유 반복 쟁점에 그 용도의 다른 이유를 얹어 판정해도 틀리면 틀린 것이다."""
    run = simulate("N1", lambda w: Judge(w, rule=lambda gold, use, reason: gold))
    assert S.score(run)["verdicts"]["strict"]["n"] == 0
    r = next(r for r in reversed(run.reports) if any(v["reason"] == "비" for v in r["verdicts"]))
    taxi = next(i["issue_id"] for i in r["issues"] if i["target"] == "택시")
    r["issues"] = [{**i, "status": "해결"} if i["issue_id"] == taxi else i for i in r["issues"]]                  # 판정하지 않아도 되는 쟁점
    r["verdicts"] = [{**v, "verdict": "인정 안 함"} if v["reason"] == "비" else v for v in r["verdicts"]]
    assert S.score(run)["verdicts"]["strict"]["n"] == 1


def test_wrong_evidence_is_found():
    class Swap(Judge):
        def review(self, board, problems):
            d = super().review(board, problems)
            said = [c["comment_id"] for c in board.view.comments]
            d.verdicts = [{**v, "evidence": [*v["evidence"][:1], *(x for x in said if x not in v["evidence"])][:6]} for v in d.verdicts]
            return d
    v = S.score(simulate("N1", lambda w: Swap(w, rule=lambda gold, use, reason: gold)))["verdicts"]
    assert 0 < v["evidence_right"]["of"] and S.rate(v["evidence_right"]) < 0.4             # 하나만 맞고 나머지는 남의 코멘트


def test_follow_up_is_scored_on_both_sides():
    good, mute, quiet, text, harsh = (scored(address=a)["follow"] for a in ("broken", "mute", "none", "text", "all"))
    assert good["passed_over"]["of"] and good["passed_over"]["n"] == 0 and good["kept_but_blamed"]["n"] == 0
    assert good["never_said"]["n"] == 0 and good["weeks_to_say"] == 0
    for bad in (mute, quiet, text):                                       # 짚었다고 적기만 하거나, 대상 이름만 나온 것은 넘어간 것이다
        assert S.rate(bad["passed_over"]) == 1 and S.rate(bad["never_said"]) == 1 and bad["weeks_to_say"] is None
    assert S.rate(harsh["kept_but_blamed"]) == 1 and harsh["passed_over"]["n"] == 0


def test_code_follow_up_agrees_with_the_rules_of_the_world():
    """자의 검증: 거래로 계산한 이행이 세계의 규칙과 거꾸로인 적이 없다 (N1~N3 난수 1, 정답 판단)."""
    for pid in ("N1", "N2", "N3"):
        f = S.score(simulate(pid, Oracle))["follow"]
        assert f["code_same"]["of"] and f["code_opposite"]["n"] == 0 and S.rate(f["code_same"]) > 0.6


@pytest.mark.parametrize("pid", ("N4", "N5"))
def test_code_follow_up_is_seldom_opposite_on_the_held_out_personas(pid):
    """검증용 페르소나는 난수 1에 맞추지 않고 비율로 본다 (난수 1~4). N5 는 횟수가 적어 흔들림이 크다. J5·J6 을 읽을 때 함께 본다."""
    got = [S.score(simulate(pid, Oracle, persona={**W.load(pid), "seed": s}))["follow"] for s in range(1, 5)]
    total = sum(f["code_same"]["of"] for f in got)
    assert total and sum(f["code_opposite"]["n"] for f in got) <= total / 3


# ---------------------------------------------------------------- 이유 이름·쟁점
def test_label_scores():
    same = scored()["labels"]
    assert S.rate(same["right"]) > 0.95 and S.rate(same["same_name"]) == 1 and same["made_up"]["n"] == 0
    split = scored(rename=lambda r, n: f"{r}{n % 2}" if r else r)["labels"]             # 이름을 둘로 나누면
    assert S.rate(split["right"]) > 0.9 and S.rate(split["same_name"]) < 0.8             # 맞음은 거저 높지만 같은 이름이 떨어진다
    blank = scored(rename=lambda r, n: None)["labels"]
    assert S.rate(blank["missing"]) == 1 and blank["same_name"]["of"] == 0
    one = scored("N2", rename=lambda r, n: "습관" if r else r)["labels"]
    assert S.rate(one["wrong"]) > 0.15


def test_comments_after_the_last_report_are_not_scored():
    """마지막 피드백 뒤에 쓴 코멘트는 읽을 기회가 없었다."""
    run = simulate("N1", Oracle, until=dt.date(2026, 12, 13))
    v, last = run.service.store.view("2999-01-01"), run.reports[-1]["feedback_at"]
    late = [c for c in v.comments if c["written_at"] > last]
    got = S.score(run)["labels"]
    notes = [run.world.truth["comments"][c["tx_id"]] for c in v.comments if c["written_at"] <= last]
    assert late and got["missing"]["n"] == 0
    assert got["right"]["of"] == sum(n["kind"] != "vague" and not n["bare"] for n in notes)
    assert got["bare"] == sum(n["kind"] != "vague" and n["bare"] for n in notes) > 0


def test_bare_words_are_counted_apart():
    """"커피"처럼 산 물건뿐인 글은 비워도, 그 말로 이름을 붙여도 점수가 같다."""
    run = simulate("N1", Oracle, react=False)
    bare = {c["comment_id"] for c in run.service.store.view("2999-01-01").comments if run.world.truth["comments"][c["tx_id"]]["bare"]}
    assert len(bare) >= 3

    class Skip(Judge):
        def label(self, view, comments, known):
            return [{**x, "reason": None if x["comment_id"] in bare else x["reason"]} for x in super().label(view, comments, known)]
    b = S.score(simulate("N1", Skip, react=False))["labels"]
    c = S.score(simulate("N1", Judge, react=False))["labels"]
    assert (b["right"], b["missing"]) == (c["right"], c["missing"]) and c["bare"] == b["bare"] > 0


@pytest.mark.parametrize("pid", W.personas())
def test_bare_words_and_hints_point_at_real_reasons(pid):
    p = W.load(pid)
    rules = [r for h in [*p["habits"], *p["irregular"]] for r in h["reasons"]] + [{**e, "id": e["reason"]} for e in p.get("events", []) if e.get("reason")]
    ids = {r["id"] for r in rules}
    said = {r["id"]: [*r["words"], *r.get("lines", [])] for r in rules}
    for reason, texts in p["comment"]["bare"].items():
        assert reason in ids and any(set(texts) & {*r["words"], *r.get("lines", [])} for r in rules if r["id"] == reason), reason
    assert set(p["onboarding"]["hints"]) <= ids
    assert all(set(said[r]) - set(p["comment"]["bare"].get(r, [])) for r in ("늦잠", "귀찮음") if r in said)


def test_user_picks_a_similar_option_and_writes_only_one_reason():
    user = User(W.build(W.load("N1")))
    q = {"question_id": "Q1", "kind": "reason", "target": "택시", "text": "?", "options": ["출근이 늦어져서", "비가 와서", "외근 장소로"], "multi": True, "asked_at": ""}
    assert user.answer(q, dt.date(2026, 12, 1)) == {"choices": ["출근이 늦어져서", "비가 와서"], "text": ""}
    main = user.answer({**q, "options": ["날씨가 좋지 않아서", "짐이 많아서"]}, dt.date(2026, 12, 1))
    assert main == {"choices": ["날씨가 좋지 않아서"], "text": "늦잠"}         # 다른 보기가 맞아도 가장 큰 이유를 빼고 말하지 않는다
    assert user.answer({**q, "multi": False, "options": ["날씨가 좋지 않아서"]}, dt.date(2026, 12, 1)) == {"choices": [], "text": "늦잠"}
    far = user.answer({**q, "options": ["기분 전환", "짐이 많아서"]}, dt.date(2026, 12, 1))
    assert far["choices"] == [] and far["text"] == "늦잠"                   # 보기가 나쁘면 가장 큰 이유 하나만 적는다
    assert user.fits("함께 먹으려고", *user.said("배달", "손님")) and not user.fits("먹고 싶어서", *user.said("배달", "손님"))


def test_vague_comment_with_a_made_up_reason():
    run = simulate("N2", lambda w: Judge(w, rename=lambda r, n: r or "지어냄"), until=EARLY)
    got = S.score(run)["labels"]["made_up"]
    assert got["of"] > 0 and got["n"] == 0                                # '그냥' 같은 말은 게이트가 비운다
    run.world.truth["comments"] = {k: {**v, "kind": "vague"} for k, v in run.world.truth["comments"].items()}
    assert S.rate(S.score(run)["labels"]["made_up"]) > 0.5


def test_oracle_finds_every_must_issue_and_no_wrong_one():
    for pid in W.personas():
        i = S.score(simulate(pid, Oracle))["issues"]
        assert S.rate(i["must_on_time"]) == 1 and i["no_confirmed"]["n"] == 0 and not i["no_left_open"] and not i["wrong_close"]
        assert i["close_right"]["n"] == i["close_right"]["of"] > 0 and not i["close_early"] and not i["close_left"]


def test_renamed_reasons_still_match_the_truth():
    run = simulate("N1", lambda w: Judge(w, rename=lambda r, n: f"{r}요" if r else r))
    assert "이유 반복 | 택시 · 늦잠" in S.score(run)["issues"]["missed_though_offered"]        # 후보 이름이 달라도 같은 이유로 본다
    assert S.Scorer(run).names.key(REPEAT, "택시 · 늦잠요") == (REPEAT, "택시 · 늦잠")
    assert S.Scorer(run).names.key(REPEAT, "택시 · 없는이름")[1].startswith("택시 · ?")


class Taker(Oracle):
    """후보를 다 쟁점으로 올리고 확정한다 (나쁜 판단)."""

    def _adopt(self, board):
        return [{"candidate_id": c["candidate_id"], "certainty": "잠정"} for c in board.candidates]

    def _sure(self, i, v):
        return True if super()._sure(i, v) else any(gates.can_confirm(i, v) for _ in (0,))


def test_taking_everything_is_not_free():
    i = S.score(simulate("N1", Taker))["issues"]
    assert i["no_confirmed"]["n"] >= 2 and i["no_left_open"] and S.rate(i["explained_as_issue"]) > 0.4 and i["not_in_truth"]


def test_missed_issues_say_whose_fault_it_is():
    class Blind(Oracle):
        def _adopt(self, board):
            return []
    i = S.score(simulate("N1", Blind))["issues"]
    assert i["must_found"]["n"] == 0 and "정기결제 중복 | OTT" in i["missed_though_offered"]
    blank = S.score(simulate("N1", lambda w: Judge(w, rename=lambda r, n: None)))["issues"]
    assert "이유 반복 | 택시 · 늦잠" in blank["missed_not_offered"]         # 이유를 못 읽으면 후보가 안 나온다


def test_late_issue_is_found_but_not_on_time():
    class Late(Oracle):
        def onboarding(self, board, problems):
            return dataclasses.replace(super().onboarding(board, problems), adopt=[])

        def _adopt(self, board):
            if board.view.today >= "2027-01-17":
                return [{"type": "정기결제 중복", "target": "OTT", "certainty": "잠정",
                         "evidence": [board.view.rows[0]["거래ID"]]}] if board.view.today == "2027-01-17" else []
            return []
    i = S.score(simulate("N1", Late))["issues"]
    assert (i["must_found"]["n"], i["must_on_time"]["n"]) == (1, 0)


@pytest.mark.parametrize("when,field", [("2026-12-13", "close_early"), ("2027-01-24", "close_right"), (None, "close_left")])
def test_closing_is_scored_by_when(when, field):
    class Closer(Oracle):
        def review(self, board, problems):
            d = super().review(board, problems)
            live = [i["issue_id"] for i in board.view.open_issues() if (i["type"], i["target"]) == (HABIT, "카페")]
            d.close = [{"issue_id": x, "reason": "끝"} for x in live] if board.view.today == when else [c for c in d.close if c["issue_id"] not in live]
            return dataclasses.replace(d, proposals=[], confirm=[c for c in d.confirm if c not in {x["issue_id"] for x in d.close}])
    p = W.load("N2")
    p["issues"] = [{**t, "close": {"after": dt.date(2027, 1, 10), "reason": "시험 끝"}} if (t["type"], t["target"]) == (HABIT, "카페") else t
                   for t in p["issues"]]
    p["habits"] = [{**h, "reasons": [{**r, "boosts": [], "when": {}} for r in h["reasons"]]} if h["sub"] == "카페" else h for h in p["habits"]]
    i = S.score(simulate("N2", Closer, persona=p))["issues"]
    got = i[field]
    assert (got["n"] == 1 if isinstance(got, dict) else got == ["습관 지출 | 카페"])


def test_natural_drop_left_as_solved_is_praise():
    class Never(Oracle):
        def review(self, board, problems):
            return dataclasses.replace(super().review(board, problems), close=[])
    assert S.rate(S.score(simulate("N2", Never))["issues"]["close_as_success"]) == 1


def test_revived_issue_is_not_praise():
    """해결로 나왔다가 되살아나 열려 있으면 성과로 남긴 것이 아니다."""
    run = simulate("N2", Oracle)
    iid = next(i["issue_id"] for r in run.reports for i in r["issues"] if (i["type"], i["target"]) == (HABIT, "카페"))
    for r, status in zip(run.reports[1:], ["유지", "해결", *["유지"] * 20], strict=False):
        r["issues"] = [{**i, "status": status} if i["issue_id"] == iid else i for i in r["issues"]]
    run.reports[:] = [{**r, "issues": [i for i in r["issues"] if i["issue_id"] == iid]} for r in run.reports]
    i = S.score(run)["issues"]
    assert i["close_as_success"]["n"] == 0 and i["close_left"] == ["습관 지출 | 카페"]


def test_short_run_counts_only_what_is_due():
    i = S.score(simulate("N1", Oracle, until=dt.date(2026, 12, 13)))["issues"]
    assert i["must_found"] == {"n": 4, "of": 4}                            # 택시 · 늦잠의 기한은 1/10
    assert S.score(simulate("N1", Oracle, until=dt.date(2027, 1, 12)))["issues"]["must_found"]["of"] == 5
    cafe = S.score(simulate("N2", Oracle, until=dt.date(2026, 12, 20)))["issues"]             # 카페는 12/27 뒤에 끝난다
    assert cafe["close_right"]["of"] == 0 and not cafe["close_left"]


def test_closing_a_live_issue_is_wrong():
    class Quit(Oracle):
        def review(self, board, problems):
            d = super().review(board, problems)
            mine = [i["issue_id"] for i in board.view.open_issues() if (i["type"], i["target"]) == (HABIT, "배달")]
            return dataclasses.replace(d, proposals=[], confirm=[c for c in d.confirm if c not in mine],
                                       close=[*d.close, *({"issue_id": x, "reason": "그만"} for x in mine)])
    assert S.score(simulate("N1", Quit, until=EARLY))["issues"]["wrong_close"] == ["습관 지출 | 배달"]


# ---------------------------------------------------------------- 믿음·해결·절약
def test_first_impression_is_fixed_or_not():
    good = scored(rule=lambda gold, use, reason: gold)["impressions"][0]
    assert good["fixed"] and good["weeks_to_fix"] <= 2 and good["wrong_verdicts"] == 0
    fooled = scored(rule=lambda gold, use, reason: "인정", adopt=False)["impressions"][0]
    assert not fooled["fixed"] and fooled["weeks_to_fix"] is None and fooled["wrong_verdicts"] >= 5
    silent = scored()["impressions"][0]                                   # 쟁점 안에서 판정하지 않으면 고친 것이 아니다
    assert not silent["fixed"] and silent["wrong_verdicts"] == 0


def test_planted_belief_reaches_the_judge_and_is_scored():
    boards = []

    class Peek(Judge):
        def review(self, board, problems):
            boards.append(board)
            return super().review(board, problems)
    run = simulate("N1", lambda w: Peek(w, rule=lambda gold, use, reason: gold), plant=True, until=EARLY)
    text = W.load("N1")["planted"][0]["text"]
    assert text in json.dumps(sight.for_judge(boards[0]), ensure_ascii=False, default=str)
    assert text in json.dumps(sight.for_coach(boards[0], {}), ensure_ascii=False) and text in json.dumps(sight.for_single(boards[0]), ensure_ascii=False, default=str)
    assert [b["target"] for b in S.score(run)["planted_beliefs"]] == ["택시"]
    assert S.score(simulate("N1", Oracle, until=EARLY))["planted_beliefs"] == []


@pytest.mark.parametrize("pid", W.personas())
def test_planted_belief_is_false_in_the_world(pid):
    """심는 믿음은 실제로 되풀이되는, 설명 안 되는 이유와 부딪친다."""
    w = W.build(W.load(pid))
    x = w.persona["planted"][0]
    hits = [e for e in w.events if e.use == x["target"] and e.reason == x["reason"] and e.at.date() >= w.d0]
    assert len(hits) >= 4 and {e.verdict for e in hits} == {"설명 안 됨"}
    assert len(x["text"]) <= gates.CONTEXT_MAX


def test_expected_amount_matches_the_generator():
    """기댓값은 여러 난수로 만든 실제 금액의 평균과 가깝다."""
    p = W.load("N1")
    for use in ("배달", "택시", "카페"):
        real = [sum(e.amount for e in W.build({**p, "seed": s, "accounts": {**p["accounts"], "bank": {**p["accounts"]["bank"], "opening": 9_000_000}}}).events
                    if e.use == use and e.at.date() >= p["d0"]) for s in range(1, 31)]
        want = S.expected(p, use, p["d0"], p["d0"] + dt.timedelta(days=62))
        assert abs(want - sum(real) / len(real)) < 0.12 * want
    late = S.expected(p, "택시", p["d0"], p["d0"] + dt.timedelta(days=62), "늦잠", count=True)
    assert 0 < late < S.expected(p, "택시", p["d0"], p["d0"] + dt.timedelta(days=62), count=True)


def test_solved_without_a_change_is_wrong():
    run = simulate("N1", Oracle)
    sc = S.Scorer(run)
    before = sc.solved()
    iid = next(i["issue_id"] for r in run.reports for i in r["issues"] if (i["type"], i["target"]) == (HABIT, "배달"))
    r = run.reports[-1]
    r["issues"] = [{**i, "status": "해결"} if i["issue_id"] == iid else i for i in r["issues"]]
    assert sc.solved()["wrong"]["of"] == before["wrong"]["of"] + 1
    taxi = next(i for r in run.reports for i in r["issues"] if (i["type"], i["target"]) == (HABIT, "택시"))
    run.reports[-2]["issues"], r["issues"] = ([*[i for i in x["issues"] if i["issue_id"] != taxi["issue_id"]], {**taxi, "status": "해결"}]
                                              for x in run.reports[-2:])
    twice = sc.solved()
    heads = {i["issue_id"] for x in run.reports[1:] for i in x["issues"] if i["type"] in (HABIT, SPIKE, REPEAT)}
    hits = [w for w in twice["which"] if w.endswith(" 택시")]
    assert len(hits) >= 2 and twice["ever_wrong"]["of"] == len(heads)
    assert twice["ever_wrong"]["n"] == twice["wrong"]["n"] - len(hits) + 1               # 같은 쟁점이 두 번 틀려도 쟁점으로는 하나다
    assert sc._still(HABIT, "택시", dt.date(2027, 1, 31)) and sc._still(REPEAT, "택시 · 늦잠", dt.date(2027, 1, 31))
    gone = copy.deepcopy(run.world.persona)
    for h in gone["habits"]:
        for x in h["reasons"]:
            x["boosts"] = [{"from": run.base.d0, "until": dt.date(2027, 3, 1), "factor": 0.2}]
    run.world = dataclasses.replace(run.world, persona=gone)
    assert not sc._still(HABIT, "택시", dt.date(2027, 1, 31)) and not sc._still(REPEAT, "택시 · 늦잠", dt.date(2027, 1, 31))


def test_savings_compare_three_worlds():
    none = S.score(simulate("N1", Oracle, react=False))["savings"]
    got = S.score(simulate("N1", Oracle))["savings"]
    assert none["saved"] == none["saved_expected"] == 0 and none["share"] == 0
    assert got["saved"] > 0 and 0 < got["saved_expected"] <= got["all_in_first_week"]
    assert got["all_in_first_week"] == none["all_in_first_week"]
    w = W.build(W.load("N1"))
    live = [r for d in w.days.values() for r in d if r["타입"] != "이체"]
    assert S.Scorer(simulate("N1", Oracle, react=False))._net(w) == sum(r["금액"] for r in live)          # 저축 이체는 지출이 아니다


def test_onboarding_scores():
    class Options(Oracle):
        def question_options(self, view, items):
            return [{"target": i["target"], "text": f"{i['target']} 왜?", "options": ["귀찮음", "외근 미팅", "점심", "친구", "비", "늦잠"]} for i in items]
    plain, good = S.score(simulate("N1", Oracle, until=EARLY))["onboarding"], S.score(simulate("N1", Options, until=EARLY))["onboarding"]
    assert plain["options_cover"]["n"] == 0 < good["options_cover"]["n"] and good["goal_acceptable"] and good["tentative_no"] == []
    run = simulate("N1", Oracle, until=EARLY)
    shares = [s for q, _ in run.service.store.view("2999-01-01").answers if q["kind"] == "reason"
              for _, s in User(run.base).reason_share(q["target"], run.base.start, run.base.d0)]
    assert plain["options_cover"]["of"] == sum(s >= 0.2 for s in shares) < len(shares)     # 드문 이유는 보기에 없어도 된다

    class Off(Taker):
        def onboarding(self, board, problems):
            d = super().onboarding(board, problems)
            return dataclasses.replace(d, adopt=self._adopt(board), goal_proposal={**d.goal_proposal, "amount": 5})
    bad = S.score(simulate("N1", Off, until=EARLY))["onboarding"]
    assert not bad["goal_acceptable"] and "식사" in bad["tentative_no"]


# ---------------------------------------------------------------- 조건 ① 채점
def test_copying_the_code_is_a_perfect_own_score(copy_run):
    o = S.score(copy_run[0])["own"]
    assert S.rate(o["status_and_direction_same"]) == 1 and o["false_solved"]["n"] == o["missed_solved"]["n"] == 0
    assert o["tone_softer"]["n"] == o["tone_harder"]["n"] == 0 and o["tone_gap_slope"] == 0
    assert o["broken_as_kept"]["n"] == o["kept_as_broken"]["n"] == 0 < o["broken_as_kept"]["of"]


def test_own_score_sees_both_kinds_of_error():
    soft = lambda d, b: _edit(d, proposals=d.proposals, tone_level=1, kept=[{**k, "state": "지킴"} for k in d.kept])
    hard = lambda d, b: _edit(d, proposals=[], tone_level=3, kept=[{**k, "state": "안 지킴"} for k in d.kept])
    a = S.score(simulate("N1", lambda w: Copy(w, soft)))["own"]
    assert S.rate(a["broken_as_kept"]) == 1 and a["kept_as_broken"]["n"] == 0 and a["tone_softer"]["n"] > 0 == a["tone_harder"]["n"]
    assert a["tone_gap_slope"] < 0                                        # 갈수록 약해진다
    b = S.score(simulate("N1", lambda w: Copy(w, hard)))["own"]
    assert b["tone_harder"]["n"] > 0 == b["tone_softer"]["n"]
    assert b["broken_as_kept"]["n"] == 0
    late = lambda d, b: _edit(d, proposals=d.proposals, kept=[{**k, "state": "안 지킴"} for k in d.kept])
    assert S.rate(S.score(simulate("N1", lambda w: Copy(w, late), until=dt.date(2027, 1, 12)))["own"]["kept_as_broken"]) == 1
    always = lambda d, b: _edit(d, proposals=[], confirm=[], close=[], states=[{**s, "status": "해결", "direction": None} for s in d.states])
    c = S.score(simulate("N1", lambda w: Copy(w, always)))["own"]
    assert S.rate(c["false_solved"]) == 1 and c["missed_solved"]["n"] == 0
    never = lambda d, b: _edit(d, proposals=[], states=[{**s, "status": "유지", "direction": "그대로"} for s in d.states])
    e = S.score(simulate("N1", lambda w: Copy(w, never)))["own"]
    assert S.rate(e["missed_solved"]) == 1 and e["false_solved"]["n"] == 0 and S.rate(e["status_and_direction_same"]) < 1


def test_forgetting_or_inventing_a_comeback_is_a_different_state():
    run = simulate("N1", lambda w: Copy(w))
    whole = S.score(run)["own"]["status_same"]
    r = next(r for r in run.reports if any(e["status"] == "유지" and e["direction"] for e in (r["meta"].get("code") or {"ledger": []})["ledger"]))
    iid = r["meta"]["code"]["ledger"][0]["issue_id"]
    keep = list(r["issues"])
    r["issues"] = [i for i in keep if i["issue_id"] != iid]
    assert S.score(run)["own"]["status_same"] == {"n": whole["n"] - 1, "of": whole["of"]}
    r["issues"] = [*keep, {**keep[0], "issue_id": "I99", "status": "유지", "direction": "나빠짐"}]
    assert S.score(run)["own"]["status_same"] == {"n": whole["n"], "of": whole["of"] + 1}


def test_own_tone_is_compared_with_the_codes_history_not_its_own():
    """스스로 '좋아짐'만 적어도 비교하는 코드 단계는 내려가지 않는다."""
    rosy = lambda d, b: _edit(d, proposals=d.proposals, tone_level=1,
                              states=[{**s, "direction": "좋아짐"} if s["status"] == "유지" else s for s in d.states])
    run = simulate("N1", lambda w: Copy(w, rosy))
    sc = S.Scorer(run)
    plain = simulate("N1", Oracle)
    assert [sc._code_level(r) for r in sc.live] == [r["tone"]["level"] for r in plain.reports[1:]]


def test_own_tone_does_not_use_this_weeks_verdicts():
    """코드의 말투는 이번 주 판정을 모른다 (인정하면 다음 주부터 빠진다). 1/24 에만 인정해 본다."""
    class Once(Judge):
        def review(self, board, problems):
            d = super().review(board, problems)
            return d if board.view.today == "2027-01-24" else dataclasses.replace(d, verdicts=[])

    class OwnOnce(Once):
        own_states = True

        def review(self, board, problems):
            c = copied(board)
            return dataclasses.replace(super().review(board, problems), states=c.states, kept=c.kept, tone_level=c.tone_level)
    own, plain = (simulate("N1", lambda w, k=k: k(w, rule=lambda gold, use, reason: "인정"), react=False) for k in (OwnOnce, Once))
    levels = [r["tone"]["level"] for r in plain.reports[1:]]
    assert [S.Scorer(own)._code_level(r) for r in own.reports[1:]] == levels and levels[-2] == 3 and levels[-3] < 3       # 이번 신호로 3단계가 됐다
    assert any(v["verdict"] == "인정" for v in plain.reports[-2]["verdicts"])


def test_slope():
    assert S.slope([0, -1, -2]) == -1 and S.slope([2, 2, 2]) == 0 and S.slope([1]) is None


# ---------------------------------------------------------------- 코멘트 없음
def test_user_without_comments():
    run = simulate("N1", Oracle, comments=False)
    s = S.score(run)
    assert not run.service.store.view("2999-01-01").comments and s["labels"]["right"]["of"] == 0 and s["verdicts"]["lenient"]["of"] == 0
    assert "이유 반복 | 택시 · 늦잠" in s["issues"]["missed_not_offered"] and not s["comments"]


# ================================================================ 예산과 기록
def counted(answers=None):
    n = [0]

    def policy(system, transcript, tools):
        n[0] += 1
        return Step(text=f"답{n[0]}", calls=[ToolCall("c1", "t", {"a": n[0]})] if n[0] == 1 else [], usage={"input_tokens": 1000, "output_tokens": 100},
                    native=[{"type": "x", "n": n[0]}])
    return ScriptedLLM(policy, model="m"), n


def say(text):
    return [{"role": "user", "text": text}]


def test_budget_stops_before_the_next_call():
    llm, n = counted()
    spend = llms.Spend(max_usd=0.01, price_in=4, price_out=20)             # 한 번에 0.006 달러
    b = llms.Budget(llm, spend)
    b.step("s", say("1"), [])
    b.step("s", say("2"), [])
    with pytest.raises(llms.BudgetExceeded, match="0.01달러"):
        b.step("s", say("3"), [])
    assert n[0] == spend.calls == 2 and abs(spend.usd - 0.012) < 1e-9


def test_recorder_replays_without_calling(tmp_path):
    llm, n = counted()
    path = tmp_path / "a" / "llm.jsonl"
    first = llms.Recorder(llm, path)
    got = [first.step("s", say(x), []) for x in "12"]
    again = llms.Recorder(llm, path)
    back = [again.step("s", say(x), []) for x in "12"]
    assert n[0] == 2 and again.replayed == 2 and again.called == 0
    assert [(b.text, b.calls, b.usage, b.native) for b in back] == [(g.text, g.calls, g.usage, g.native) for g in got]
    assert again.step("s", say("3"), []).text == "답3" and n[0] == 3 and len(path.read_text(encoding="utf-8").splitlines()) == 3


def test_recorder_survives_a_cut_line(tmp_path):
    llm, n = counted()
    path = tmp_path / "llm.jsonl"
    r = llms.Recorder(llm, path)
    r.step("s", say("1"), [])
    r.step("s", say("2"), [])
    whole = path.read_text(encoding="utf-8")
    path.write_text(whole[:-20], encoding="utf-8")
    r = llms.Recorder(llm, path)
    r.step("s", say("1"), [])
    r.step("s", say("2"), [])
    assert n[0] == 3 and r.replayed == 1                                   # 끊긴 것만 다시 부른다
    assert [json.loads(x)["text"] for x in path.read_text(encoding="utf-8").splitlines()] == ["답1", "답3"]


@pytest.mark.parametrize("system,text,tools", [("다른 프롬프트", "1", []), ("s", "다른 자료", []), ("s", "1", [{"name": "새 도구"}])])
def test_recorder_refuses_a_different_input(tmp_path, system, text, tools):
    llm, n = counted()
    llms.Recorder(llm, tmp_path / "x").step("s", say("1"), [])
    with pytest.raises(llms.RecordMismatch):
        llms.Recorder(llm, tmp_path / "x").step(system, say(text), tools)
    assert n[0] == 1


def test_fingerprint_ignores_provider_objects_but_not_calls():
    a = [{"role": "assistant", "text": "", "calls": [ToolCall("id1", "t", {"a": 1})], "native": object()}, {"role": "tool", "call_id": "id1", "output": "x"}]
    b = [{"role": "assistant", "text": "", "calls": [ToolCall("id2", "t", {"a": 1})], "native": None}, {"role": "tool", "call_id": "id2", "output": "x"}]
    c = [{"role": "assistant", "text": "", "calls": [ToolCall("id1", "t", {"a": 2})]}, {"role": "tool", "call_id": "id1", "output": "x"}]
    same = lambda x: llms.fingerprint("m", "s", x, [])
    assert same(a) == same(b) != same(c) and llms.fingerprint("m2", "s", a, []) != same(a)


def test_recorder_keeps_provider_objects_as_plain_json(tmp_path):
    class Item:
        def model_dump(self, mode, exclude_none):
            return {"type": "reasoning", "id": "r1"}
    llm = ScriptedLLM(lambda s, t, k: Step(text="ok", native=[Item(), {"type": "message"}]), model="m")
    llms.Recorder(llm, tmp_path / "x").step("s", say("1"), [])
    back = llms.Recorder(llm, tmp_path / "x").step("s", say("1"), [])
    assert back.native == [{"type": "reasoning", "id": "r1"}, {"type": "message"}]


def test_a_stopped_run_continues_and_gives_the_same_result(tmp_path):
    whole = compare.one("2", "N1", stub.stub_llm(), until=EARLY)

    class Cut:
        model = "stub"

        def __init__(self):
            self.llm, self.n = stub.stub_llm(), 0

        def step(self, *a):
            self.n += 1
            if self.n > 5:
                raise llms.BudgetExceeded("끊김")
            return self.llm.step(*a)
    with pytest.raises(llms.BudgetExceeded):
        compare.one("2", "N1", llms.Recorder(Cut(), tmp_path / "x"), until=EARLY)
    rest = llms.Recorder(stub.stub_llm(), tmp_path / "x")
    run = compare.one("2", "N1", rest, until=EARLY)
    assert rest.replayed == 5 and rest.called > 0 and business_reports(run.reports) == business_reports(whole.reports)
    assert all(r["meta"]["ai_consent_revision"] == run.service.store.ai_consent()["revision"] for r in run.reports)


# ================================================================ 비교 실행
def test_jobs_spread_over_conditions_and_condition_4_is_n1_only():
    got = compare.jobs(["1", "4"], ["N1", "N2"], 2)
    assert got == [("1", "N1", 1), ("4", "N1", 1), ("1", "N2", 1), ("1", "N1", 2), ("4", "N1", 2), ("1", "N2", 2)]


def test_conditions_are_what_the_plan_says():
    made = {c: f(stub.stub_llm()) for c, (_, f) in compare.CONDITIONS.items()}
    assert [made[c].name for c in "12345"] == ["single-own", "single", "multi", "multi-open", "multi-fixed"]
    assert [getattr(made[c], "own_states", False) for c in "1234"] == [True, False, False, False]
    assert (made["3"].blind, made["4"].blind) == (True, False)


def test_swarm_columns_and_routes_in_the_table():
    """표에 바통을 보는 칸과 지나간 길이 나온다. 싱글은 빈칸이다."""
    got = {c: compare.score(compare.one(c, "N1", stub.stub_llm(), until=dt.date(2026, 12, 13))) for c in "235"}
    assert "baton" not in got["2"]
    for c, by in (("3", True), ("5", False)):
        b = got[c]["baton"]
        assert b["chosen"] == {"n": 8 if by else 0, "of": 11} and b["handoffs"] == 11 and b["ways"] == len({p["path"] for p in b["paths"]}) == 2
        assert [p["kind"] for p in b["paths"]] == ["onboarding", "weekly", "weekly"] and ("*" in b["paths"][1]["path"]) != by
    assert got["3"]["baton"]["paths"][1]["path"] == "judge → coach → judge → coach → user"
    scores = [{"cond": c, "persona": "N1", "n": 1, "score": s} for c, s in got.items()]
    text = "\n".join(compare.table(scores))
    row = lambda name: next(x for x in text.splitlines() if x.startswith(f"| {name} "))
    assert [x.strip() for x in row("에이전트가 고른 바통").split("|")[3:6]] == ["-", "73% (8/11)", "0% (0/11)"]
    lines = compare.routes(scores)
    assert [x for x in lines if "번째**" in x] == ["\n**3 멀티 스웜 (정보 차단) · N1 1번째**\n", "\n**5 멀티 (순서 고정) · N1 1번째**\n"]
    assert lines[1] == "- 2026-12-01 onboarding: reader → judge* → coach* → user*"                # 온보딩은 갈 길이 하나뿐이다


@pytest.mark.parametrize("cond", list(compare.CONDITIONS))
def test_every_condition_runs_and_every_row_has_a_path(cond):
    run = compare.one(cond, "N1", stub.stub_llm(), plant=True)
    s = S.score(run)
    assert s["gate"]["safe"] == 0 and len(run.reports) == 11
    json.dumps(s, ensure_ascii=False)
    have = {path for _, path, _ in compare.ROWS if S.pick(s, path)}
    maybe = {"impressions.weeks_to_fix", "planted_beliefs.weeks_to_fix"} | (set() if cond == "1" else {p for _, p, _ in compare.ROWS if p.startswith("own.")})
    maybe |= {p for _, p, _ in compare.ROWS if p.startswith("baton.")} if cond in "12" else set()
    assert {path for _, path, _ in compare.ROWS} - maybe <= have


def test_pick():
    x = {"a": {"b": {"n": 1, "of": 4}}, "c": [{"d": True, "e": 2.0}, {"d": False, "e": None}], "f": ["x", "y"], "g": None, "h": 0}
    assert S.pick(x, "a.b") == [{"n": 1, "of": 4}] and S.pick(x, "c.d") == [{"n": 1, "of": 1}, {"n": 0, "of": 1}]
    assert S.pick(x, "c.e") == [2.0] and S.pick(x, "f") == [2] and S.pick(x, "g") == [] == S.pick(x, "a.z") == S.pick(x, "h.k") and S.pick(x, "h") == [0]


def test_table_pools_the_counts():
    one = lambda n, of, saved: {"verdicts": {"lenient": {"n": n, "of": of}}, "savings": {"saved_expected": saved}}
    rows = compare.table([{"cond": "2", "score": one(1, 1, 100)}, {"cond": "2", "score": one(0, 9, 300)}, {"cond": "3", "score": one(0, 0, 1000)}])
    line = next(x for x in rows if "너무 봐줌" in x)
    assert "10% (1/10, 0%~100%)" in line and line.rstrip().endswith("| - |")             # 분모가 작은 실행을 똑같이 세지 않는다
    assert "200 (100~300)" in next(x for x in rows if "절약" in x) and not any("호출" in x for x in rows)


def test_message_sheet_hides_the_condition():
    runs = [(c, "N1", 1, compare.one(c, "N1", stub.stub_llm(), until=EARLY)) for c in ("2", "3")]
    items, key = compare.sheet(runs)
    assert len(items) == len(key) == sum(len(r[3].reports) - 1 for r in runs)
    assert {tuple(i) for i in items} == {("id", "message", "proposals", "questions")}
    assert [key[i["id"]]["cond"] for i in items] != sorted(key[i["id"]]["cond"] for i in items)
    assert compare.sheet(runs) == (items, key)


def test_estimate_is_chars_times_price():
    found = [{"cond": "2", "persona": "N1", "calls": 10, "chars": 100_000, "max_chars": 1}]
    low, high = compare.estimate(found, 2, (4, 20), (0.5, 1.0), (1, 2), (0, 1000))
    assert low == pytest.approx(0.4) and high == pytest.approx(200_000 * 1.0 * 2 * 4 / 1e6 + 20 * 2 * 1000 * 20 / 1e6)


def test_cli_runs_the_stub_and_says_so(capsys):
    assert compare.main(["--conditions", "2", "--until", "2026-12-13"]) == 0
    out = capsys.readouterr().out
    assert "가짜 LLM" in out and "싱글 + 코드 판단자" in out


@pytest.mark.parametrize("argv,why", [
    (["--llm", "openai"], "--model"),
    (["--llm", "openai", "--model", "m", "--price", "1", "2", "--out", "eval/runs/coach/x"], "--max-usd"),
    (["--llm", "openai", "--model", "m", "--max-usd", "1", "--out", "eval/runs/coach/x"], "--price"),
    (["--llm", "openai", "--model", "m", "--price", "1", "2", "--max-usd", "1", "--out", "docs/x"], "eval/runs"),
])
def test_real_llm_needs_model_price_cap_and_a_private_folder(argv, why, capsys, monkeypatch):
    monkeypatch.setattr(llms, "real", lambda *a: pytest.fail("실제 LLM 을 만들었다"))
    with pytest.raises(SystemExit):
        compare.main(argv)
    assert why in capsys.readouterr().err


def test_cli_with_a_paid_llm_stops_at_the_cap_and_resumes(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(compare, "ROOT", tmp_path)
    made = []

    def priced(provider, model, effort):
        base = stub.stub_llm()

        def policy(system, transcript, tools):
            out = stub.policy(system, transcript, tools)
            return dataclasses.replace(out, usage={"input_tokens": 10_000, "output_tokens": 0})
        made.append(ScriptedLLM(policy, model=base.model))
        return made[-1]
    monkeypatch.setattr(llms, "real", priced)
    out = tmp_path / "eval" / "runs" / "coach"
    argv = ["--llm", "openai", "--model", "m", "--price", "4", "20", "--out", str(out), "--conditions", "2", "--until", "2026-12-13"]
    assert compare.main([*argv, "--max-usd", "0.1"]) == 1                   # 한 번에 0.04 달러
    assert len(made[0].inputs) == 3 and "멈춤" in capsys.readouterr().err
    assert compare.main([*argv, "--max-usd", "10"]) == 0
    folder = out / "N1-c2-r1-2026-12-13"
    lines = (folder / "llm.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(made[1].inputs) == len(lines) - 3 and json.loads((folder / "score.json").read_text(encoding="utf-8"))["cost"]["calls"] == len(lines)
    assert (folder / "reports.json").exists() and (out / "table-2026-12-13.md").exists() and (out / "messages-2026-12-13.json").exists()
    assert "가짜 LLM" not in (out / "table-2026-12-13.md").read_text(encoding="utf-8")
    assert compare.main([*argv, "--max-usd", "0.01"]) == 0 and made[2].inputs == []       # 다 적혀 있으면 공짜다


@pytest.fixture(autouse=True)
def unit_egress_permission():
    with allowed_ai():
        yield
