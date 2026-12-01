from spending_agent.agent.tone import update_tone, week_signal


def _r(day, name, cat, amount, memo=""):
    return {"날짜": day, "타입": "지출", "대분류": cat, "소분류": "", "내용": name, "금액": -amount, "메모": memo}


def _run(signals, goal_late=False):
    st, out = {}, None
    for i, s in enumerate(signals):
        out = update_tone(st, f"2026-12-{i * 7 + 1:02d}", ["x"] if s else [], goal_late)
    return out


def test_level_rises_with_repeated_signals():
    assert _run([1])["단계"] == 1
    assert _run([1, 0, 1])["단계"] == 2
    assert _run([1, 1, 0, 1])["단계"] == 3


def test_goal_late_with_signal_jumps_to_3():
    assert _run([1], goal_late=True)["단계"] == 3
    assert _run([0], goal_late=True)["단계"] == 1


def test_steps_down_one_level_only_after_two_calm_weeks():
    st = {}
    for i, s in enumerate([1, 1, 1, 0]):
        out = update_tone(st, f"2026-12-{i + 1:02d}", ["x"] if s else [], False)
    assert out["단계"] == 3                     # 1주만 조용 → 유지
    out = update_tone(st, "2026-12-09", [], False)
    assert out["단계"] == 2                     # 2주 연속 조용 → 한 단계만


def test_same_day_counts_once():
    st = {}
    update_tone(st, "2026-12-01", ["x"], False)
    update_tone(st, "2026-12-01", ["x"], False)
    assert len(st["weeks"]) == 1


def test_memo_explained_spending_is_not_a_signal():
    rows = [_r("2026-12-03", "꽃집", "선물", 60000, "어머니 생신")]
    budget = {"남거나 넘은 돈": -50000}
    assert week_signal(rows, "2026-12-06", budget, None) == []
    rows[0]["메모"] = ""
    assert week_signal(rows, "2026-12-06", budget, None) == ["주간 지출 목표 50,000원 초과"]


def test_goal_issue_increase_is_a_signal():
    review = {"목표 쟁점 흐름": [{"쟁점": "급증|배달앱", "흐름": "늘어남", "차이": 30000}]}
    assert week_signal([], "2026-12-06", None, review) == ["목표 쟁점 '배달앱' 평소보다 30,000원 늘어남"]


def test_any_memo_no_longer_hides_the_signal():
    budget = {"남거나 넘은 돈": -50000}
    for memo in ("그냥", "스트레스 받아서", "ㅋㅋ", "점심"):
        rows = [_r("2026-12-03", "배달앱", "식비", 60000, memo)]
        assert week_signal(rows, "2026-12-06", budget, None), memo


def test_repeated_excuse_in_same_category_stops_counting():
    budget = {"남거나 넘은 돈": -50000}
    rows = [_r(d, "꽃집", "선물", 60000, "친구 생일 선물") for d in ("2026-11-15", "2026-11-22", "2026-11-29")]
    rows.append(_r("2026-12-03", "꽃집", "선물", 60000, "생일 선물"))
    assert week_signal(rows, "2026-12-06", budget, None)          # 4주에 3번째 넘으면 더는 한 번뿐인 일이 아님
