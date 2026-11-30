"""coach 저장: 유저 분리, 시점 보기, 덧붙이기만, 통째로 저장·취소."""
from __future__ import annotations

import sqlite3

import pytest

from spending_agent.coach.store import Store
from spending_agent.coach.types import COMMENT_MAX, TX_COLUMNS, stamp


def row(tid, day, time="12:00", amount=-5000, kind="지출", **kw):
    r = {"거래ID": tid, "날짜": day, "시간": time, "타입": kind, "대분류": "식비", "소분류": "", "내용": "가게",
         "금액": amount, "결제수단": "카드", "메모": ""}
    return {**r, **kw}


@pytest.fixture
def u():
    return Store().user("u1")


# ---------------------------------------------------------------- 유저 분리
def test_users_do_not_see_each_other():
    s = Store()
    a, b = s.user("a"), s.user("b")
    a.add_rows([row("T1", "2026-12-01")], "2026-12-01T21:00:00")
    b.add_rows([row("T1", "2026-12-01", amount=-9)], "2026-12-01T21:00:00")          # 같은 거래ID 라도 섞이지 않는다
    a.add_comment("T1", "점심", "2026-12-01T22:00:00")
    va, vb = a.view("2026-12-31T00:00:00"), b.view("2026-12-31T00:00:00")
    assert va.rows[0]["금액"] == -5000 and va.rows[0]["메모"] == "점심"
    assert vb.rows[0]["금액"] == -9 and vb.rows[0]["메모"] == "" and not vb.comments


def test_empty_user_id_is_rejected():
    with pytest.raises(ValueError, match="user_id"):
        Store().user(" ")


# ---------------------------------------------------------------- 시점 보기
def test_view_shows_only_what_arrived_by_cutoff(u):
    u.add_rows([row("T1", "2026-12-01")], "2026-12-01T21:00:00")
    u.add_rows([row("T2", "2026-12-02")], "2026-12-02T21:00:00")
    assert [t["거래ID"] for t in u.view("2026-12-01T21:00:00").rows] == ["T1"]
    assert [t["거래ID"] for t in u.view("2026-12-02T21:00:00").rows] == ["T1", "T2"]
    assert tuple(u.view("2026-12-01T21:00:00").rows[0]) == TX_COLUMNS


def test_transaction_cannot_arrive_before_it_happens(u):
    u.add_rows([row("T1", "2026-12-06", "21:40")], "2026-12-06T21:00:00")
    assert not u.view("2026-12-06T21:00:00").rows
    assert u.view("2026-12-06T21:40:00").rows


def test_last_comment_by_cutoff_wins_and_history_is_kept(u):
    u.add_rows([row("T1", "2026-12-01")], "2026-12-01T21:00:00")
    u.add_comment("T1", "택시 늦음", "2026-12-02T09:00:00")
    u.add_comment("T1", "  비와서   탐 ", "2026-12-03T09:00:00")
    assert u.view("2026-12-01T23:00:00").rows[0]["메모"] == ""
    assert u.view("2026-12-02T10:00:00").rows[0]["메모"] == "택시 늦음"
    assert u.view("2026-12-03T10:00:00").rows[0]["메모"] == "비와서 탐"
    assert len(u.view("2026-12-03T10:00:00").comments) == 2


def test_account_balance_does_not_leak_from_the_future(u):
    for as_of, bal in (("2026-12-01T00:00:00", 100), ("2026-12-10T00:00:00", 50)):
        u.put_account({"account_id": "bank", "institution": "은행", "kind": "입출금", "balance": bal, "as_of": as_of})
    assert u.view("2026-12-05T00:00:00").accounts[0]["balance"] == 100
    assert u.view("2026-12-11T00:00:00").accounts[0]["balance"] == 50


# ---------------------------------------------------------------- 입력 검사
def test_same_rows_are_ignored_but_changed_rows_are_blocked(u):
    assert u.add_rows([row("T1", "2026-12-01")], "2026-12-01T21:00:00") == 1
    assert u.add_rows([row("T1", "2026-12-01")], "2026-12-02T21:00:00") == 0
    with pytest.raises(ValueError, match="내용이 다르다"):
        u.add_rows([row("T1", "2026-12-01", amount=-1)], "2026-12-02T21:00:00")


def test_memo_comes_only_from_comments(u):
    u.add_rows([row("T1", "2026-12-01", 메모="플랫폼 메모")], "2026-12-01T21:00:00")
    assert u.view("2026-12-02T00:00:00").rows[0]["메모"] == ""
    assert u.add_rows([row("T1", "2026-12-01", 메모="바뀐 메모")], "2026-12-02T21:00:00") == 0     # 메모만 바뀐 것은 같은 거래


@pytest.mark.parametrize("bad", [{"타입": "송금"}, {"금액": 1.5}, {"금액": True}, {"날짜": "12/01"}])
def test_bad_rows_are_rejected(u, bad):
    with pytest.raises((ValueError, TypeError)):
        u.add_rows([row("T1", "2026-12-01", **bad)], "2026-12-01T21:00:00")


@pytest.mark.parametrize(("tid", "text", "at", "why"), [
    ("T9", "점심", "2026-12-02T09:00:00", "들어오지 않은"),
    ("T1", "점심", "2026-12-01T20:00:00", "들어오지 않은"),
    ("T1", "  ", "2026-12-02T09:00:00", "비었다"),
    ("T1", "가" * (COMMENT_MAX + 1), "2026-12-02T09:00:00", "자까지"),
])
def test_bad_comments_are_rejected(u, tid, text, at, why):
    u.add_rows([row("T1", "2026-12-01")], "2026-12-01T21:00:00")
    with pytest.raises(ValueError, match=why):
        u.add_comment(tid, text, at)


# ---------------------------------------------------------------- 덧붙이기만
@pytest.mark.parametrize("sql", ["UPDATE ledger SET body = '{}'", "DELETE FROM ledger", "UPDATE comments SET text = 'x'",
                                 "DELETE FROM comments", "UPDATE transactions SET body = '{}'"])
def test_history_cannot_be_rewritten(u, sql):
    u.add_rows([row("T1", "2026-12-01")], "2026-12-01T21:00:00")
    u.add_comment("T1", "점심", "2026-12-02T09:00:00")
    u.add_ledger([{"issue_id": "I1", "feedback_at": "2026-12-06T21:00:00", "status": "추가", "direction": None,
                   "value": None, "base": None, "close_reason": None}])
    with pytest.raises(sqlite3.IntegrityError, match="수 없다"):
        u._s.db.execute(sql)


def test_one_ledger_entry_per_issue_and_feedback(u):
    e = {"issue_id": "I1", "feedback_at": "2026-12-06T21:00:00", "status": "추가", "direction": None, "value": None,
         "base": None, "close_reason": None}
    u.add_ledger([e])
    with pytest.raises(sqlite3.IntegrityError):
        u.add_ledger([e])


def test_issue_turns_certain_under_the_same_id(u):
    head = {"issue_id": "I1", "type": "습관", "target": "배달", "found_at": "2026-12-01T00:00:00", "certainty": "잠정",
            "evidence": ["T1"]}
    u.add_issue(head, "2026-12-01T00:00:00")
    u.add_issue({**head, "certainty": "확정"}, "2026-12-06T21:00:00")
    assert u.view("2026-12-05T00:00:00").issues[0]["certainty"] == "잠정"
    assert [i["certainty"] for i in u.view("2026-12-07T00:00:00").issues] == ["확정"]
    assert u.next_id("issues", "I") == "I2"


# ---------------------------------------------------------------- 통째로·탈퇴
def test_failed_transaction_leaves_nothing(u):
    with pytest.raises(RuntimeError), u.transaction():
        u.add_rows([row("T1", "2026-12-01")], "2026-12-01T21:00:00")
        raise RuntimeError
    assert not u.view("2026-12-31T00:00:00").rows


def test_erase_removes_only_that_user():
    s = Store()
    a, b = s.user("a"), s.user("b")
    for x in (a, b):
        x.set_phase("connected", "2026-12-01T00:00:00")
        x.add_rows([row("T1", "2026-12-01")], "2026-12-01T21:00:00")
        x.add_comment("T1", "점심", "2026-12-02T09:00:00")
    a.erase()
    assert a.phase == "new" and not a.view("2026-12-31T00:00:00").rows and not a.view("2026-12-31T00:00:00").comments
    assert b.phase == "connected" and len(b.view("2026-12-31T00:00:00").comments) == 1


def test_file_store_survives_reopen(tmp_path):
    path = tmp_path / "coach.db"
    s = Store(path)
    s.user("a").add_rows([row("T1", "2026-12-01")], "2026-12-01T21:00:00")
    s.close()
    assert len(Store(path).user("a").view("2026-12-31T00:00:00").rows) == 1


def test_stamp_normalizes_times():
    assert stamp("2026-12-01") == "2026-12-01T00:00:00" and stamp("2026-12-01T09:30") == "2026-12-01T09:30:00"
    with pytest.raises(ValueError, match="Invalid"):
        stamp("12월 1일")
