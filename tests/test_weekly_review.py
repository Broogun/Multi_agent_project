from spending_agent.agent.weekly_review import MEMO_MAX, weekly_review


def _r(day, name, cat, amount, memo=""):
    return {"날짜": day, "타입": "지출", "대분류": cat, "소분류": "", "내용": name, "금액": -amount, "메모": memo}


def _base():
    rows = []
    for day in ("2026-11-03", "2026-11-10", "2026-11-17", "2026-11-24"):    # 평소: 배달 주 2만, 카페 주 1만
        rows += [_r(day, "배달앱", "식비", 20000), _r(day, "카페", "카페", 10000)]
    return rows


def test_goal_issue_flow_and_new_spike_and_memo():
    rows = _base() + [_r("2026-12-02", "배달앱", "식비", 50000),
                      _r("2026-12-03", "꽃집", "선물", 60000, "어머니 생신 선물"),
                      _r("2026-12-04", "카페", "카페", 8000)]
    out = weekly_review(rows, "2026-12-06", [{"type": "급증", "target": "배달앱", "status": "진행"}])
    g = out["목표 쟁점 흐름"][0]
    assert g["이번 주"] == 50000 and g["평소 주 평균"] == 20000 and g["흐름"] == "늘어남"
    assert [x["대상"] for x in out["새 주간 쟁점"]] == ["선물", "꽃집"]     # 급증 + 처음 보는 곳
    assert out["유저 메모"] == [{"날짜": "2026-12-03", "내용": "꽃집", "금액": -60000, "메모": "어머니 생신 선물",
                              "분류": "한 번뿐인 일", "설명된 지출": True}]


def test_goal_issue_is_not_repeated_as_new_and_small_changes_are_quiet():
    rows = _base() + [_r("2026-12-02", "배달앱", "식비", 50000), _r("2026-12-04", "카페", "카페", 15000)]
    out = weekly_review(rows, "2026-12-06", [{"type": "급증", "target": "배달앱", "status": "진행"}])
    assert out["새 주간 쟁점"] == []          # 배달은 이미 목표 쟁점, 카페 +5천은 작아서 조용


def test_memo_is_trimmed_and_fixed_merchants_ignored():
    rows = _base() + [_r("2026-12-02", "넷플릭스", "구독", 17000), _r("2026-12-03", "편의점", "식비", 3000, "x" * 500)]
    out = weekly_review(rows, "2026-12-06", [], fixed={"넷플릭스"})
    assert all(x["대상"] != "넷플릭스" for x in out["새 주간 쟁점"])
    assert len(out["유저 메모"][0]["메모"]) == MEMO_MAX


def test_memo_kinds():
    from spending_agent.agent.weekly_review import memo_kind
    assert memo_kind("어머니 생신 선물") == "한 번뿐인 일"
    assert memo_kind("제주 여행 예약") == "계획된 지출"
    assert memo_kind("스트레스 받아서 선물 삼") == "충동 인정"
    assert memo_kind("그냥") == "충동 인정"
    assert memo_kind("ㅋㅋ") == "판단 불가" and memo_kind("") == "판단 불가"


def test_review_marks_memo_kind_and_excused():
    rows = _base() + [_r("2026-12-03", "꽃집", "선물", 60000, "어머니 생신 선물"),
                      _r("2026-12-04", "배달앱", "식비", 30000, "그냥")]
    memos = {m["내용"]: m for m in weekly_review(rows, "2026-12-06", [])["유저 메모"]}
    assert memos["꽃집"]["분류"] == "한 번뿐인 일" and memos["꽃집"]["설명된 지출"] is True
    assert memos["배달앱"]["분류"] == "충동 인정" and memos["배달앱"]["설명된 지출"] is False
