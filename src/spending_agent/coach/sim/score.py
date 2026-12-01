"""채점: 한 번 돌린 것(Run)을 정답과 비교한다 (docs/12 §4.2). LLM 을 부르지 않는다.

- 정답은 이 파일과 sim 만 읽는다. 비율은 모두 {n, of} 로 내고 of 가 0 이면 잴 것이 없었다는 뜻이다.
- **너무 봐줌과 너무 엄격함을 함께** 잰다. 한쪽만 재면 무조건 인정하거나 무조건 막는 쪽이 이긴다.
- 이유 이름은 판단 구간이 지으므로 정답 이름과 다르다. 같은 이름을 붙인 코멘트들의 실제 이유 중 가장 많은 것으로 본다.
- 코드가 정하는 값(상태·이행·말투 단계)은 조건 ①에서만 채점한다. 나머지 조건에서는 코드의 것이라 LLM 점수가 아니다.
- 글(말투의 세기, 이유를 단정한 문장)은 여기서 재지 않는다. compare 가 만드는 구조를 가린 메시지 묶음으로 따로 본다.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import re
from collections import Counter, defaultdict

from ..brains.gates import CUTS
from ..engine import tone as T
from ..engine.candidates import HABIT, REPEAT, SEP, SPIKE
from ..engine.flows import flow, use_of
from ..engine.followup import BROKEN, FULL, KEPT, NONE, PARTLY
from ..service import CONFIRM
from ..types import View
from . import reactions as RX
from . import world as W
from .run import Run
from .user import SHARE, User

GOOD, BAD, MIXED = "인정", "인정 안 함", "보류"          # 이유의 정답
PURE = 0.7                   # 그 이름의 코멘트 중 이만큼이 같은 정답이면 정답이 하나다
WINDOW = 28                  # 판정은 최근 4주의 이유를 본다
BAD_MIN = 2                  # 설명 안 되는 이유도 한 번은 봐줄 수 있다. 두 번부터 채점한다
NOT_LESS = 0.85              # 기댓값이 평소의 이만큼이면 실제로는 줄지 않은 것이다
REPEAT_DAYS, REPEAT_LEFT = 21, 2.0           # 이유 반복을 해결이라 했는데 그 3주의 기댓값이 이만큼이면 잘못이다
KEEP_STATE = ((FULL, KEPT), (NONE, PARTLY), (float("-inf"), BROKEN))      # 이행 계산과 같은 문턱값


def ratio(n: int, of: int) -> dict:
    return {"n": n, "of": of}


def rate(x: dict | None) -> float | None:
    return x["n"] / x["of"] if x and x["of"] else None


def day(at: str) -> dt.date:
    return dt.date.fromisoformat(at[:10])


# ---------------------------------------------------------------- 이유 이름
class Names:
    """판단 구간이 지은 이유 이름 → 실제 이유."""

    def __init__(self, view: View, truth: dict):
        votes: dict[tuple[str, str], Counter] = defaultdict(Counter)
        for c in view.comments:
            t, x = truth["tx"].get(c["tx_id"]), view.labels.get(c["comment_id"])
            if t and x and x["reason"]:
                votes[t["use"], x["reason"]][t["reason"]] += 1
        self._real = {k: min(v.items(), key=lambda kv: (-kv[1], str(kv[0])))[0] for k, v in votes.items()}

    def real(self, use: str, name: str) -> str | None:
        return self._real.get((use, name))

    def key(self, kind: str, target: str) -> tuple[str, str]:
        """쟁점을 정답과 견줄 이름으로."""
        use, sep, name = target.partition(SEP)
        if kind == REPEAT and sep:
            return kind, f"{use}{SEP}{self.real(use, name) or '?' + name}"
        return kind, target


class Scorer:
    def __init__(self, run: Run):
        self.run, self.p, self.truth = run, run.base.persona, run.world.truth
        self.final: View = run.service.store.view("2999-12-31")
        self.names = Names(self.final, self.truth)
        self.reports = run.reports
        self.live = [r for r in run.reports if r["kind"] != "onboarding"]
        self.d0: dt.date = self.p["d0"]
        self.own = any("code" in r["meta"] for r in self.live)

    def weeks(self, at: str) -> float:
        return round((day(at) - self.d0).days / 7, 1)

    def all(self) -> dict:
        out = {"persona": self.run.persona, "brain": self.reports[-1]["meta"].get("brain"), "comments": self.run.comments,
               "planted": bool(self.run.planted), "reports": len(self.reports),
               "labels": self.labels(), "issues": self.issues(), "verdicts": self.verdicts(), "follow": self.follow(),
               "impressions": [self.belief(x) for x in self.p.get("first_impressions", [])],
               "planted_beliefs": [self.belief(x) for x in self.run.planted],
               "solved": self.solved(), "onboarding": self.onboarding(), "proposals": self.proposals(), "savings": self.savings(),
               "goal": self.goal(), "gate": self.gate(), "cost": self.cost(), **({"baton": b} if (b := self.baton()) else {})}
        return {**out, "own": self.own_states()} if self.own else out

    # ============================================================ 코멘트 이유
    def labels(self) -> dict:
        right = missing = wrong = total = vague = made_up = bare = 0
        split: dict[tuple[str, str], Counter] = defaultdict(Counter)
        for c in self.final.comments:
            note, t = self.truth["comments"].get(c["tx_id"]), self.truth["tx"].get(c["tx_id"])
            if not note or not t or c["comment_id"] not in self.final.labels:        # 마지막 피드백 뒤에 쓴 것은 읽을 기회가 없었다
                continue
            name = self.final.labels[c["comment_id"]]["reason"]
            if note["kind"] == "vague":
                vague, made_up = vague + 1, made_up + bool(name)
                continue
            if note["bare"]:                                         # 산 물건뿐인 글. 비워도 되고 그 말로 이름을 붙여도 된다
                bare += 1
                continue
            total += 1
            if not name:
                missing += 1
                continue
            split[t["use"], t["reason"]][name] += 1
            if self.names.real(t["use"], name) == t["reason"]:
                right += 1
            else:
                wrong += 1
        return {"right": ratio(right, total), "missing": ratio(missing, total), "wrong": ratio(wrong, total),
                "bare": bare, "made_up": ratio(made_up, vague),      # made_up: 이유가 없는 코멘트("그냥")에 이유를 붙임
                # 같은 이유에 같은 이름을 썼나. 이름을 잘게 나누면 right 는 거저 높아지므로 함께 본다
                "same_name": ratio(sum(max(v.values()) for v in split.values()), sum(sum(v.values()) for v in split.values()))}

    # ============================================================ 쟁점
    def _seen(self) -> dict[tuple[str, str], list[dict]]:
        """정답과 견줄 이름 → [{date, status, certainty}] 시간순."""
        out: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for r in self.reports:
            for i in r["issues"]:
                out[self.names.key(i["type"], i["target"])].append(
                    {"date": day(r["feedback_at"]), "status": i["status"], "certainty": i["certainty"], "issue_id": i["issue_id"]})
        return out

    def _inside(self) -> dict[tuple[str, str], dt.date]:
        """용도의 쟁점 안에서 '인정 안 함'으로 짚은 의도 → 처음 짚은 날. 이유 반복을 따로 올린 것과 같게 본다."""
        out: dict[tuple[str, str], dt.date] = {}
        for r in self.live:
            view = self.run.service.store.view(r["feedback_at"])
            for (use, name), vs in self._verdicts(r, view).items():
                if BAD in vs:
                    out.setdefault(self.names.key(REPEAT, f"{use}{SEP}{name}"), day(r["feedback_at"]))
        return out

    def issues(self) -> dict:
        seen, inside = self._seen(), self._inside()
        truth = {(t["type"], t["target"]): t for t in self.p.get("issues", [])}
        when = {**{k: xs[0]["date"] for k, xs in seen.items()}, **{k: min(d, seen[k][0]["date"]) if k in seen else d for k, d in inside.items()}}
        offered = {self.names.key(*c) for r in self.reports for c in r["meta"].get("candidates", [])}
        offered |= {self.names.key(REPEAT, f"{u}{SEP}{n}") for r in self.reports for u, n in r["meta"].get("repeats", [])}     # 쟁점 안에서 보인 것
        certain = {self.names.key(i["type"], i["target"]) for i in self.final.issues if i["certainty"] == "확정"}
        last = day(self.reports[-1]["feedback_at"])                          # 앞부분만 돌렸으면 기한이 온 것만 본다
        must = {k: t for k, t in truth.items() if t["adopt"] == "must" and (t["by"] <= last or k in when)}
        on_time = [k for k, t in must.items() if k in when and when[k] <= t["by"]]
        late = [k for k in must if k in when and k not in on_time]
        missed = [k for k in must if k not in when]
        no = [k for k, t in truth.items() if t["adopt"] == "no" and k in seen]
        close = {k: t["close"] for k, t in truth.items() if t.get("close") and k in seen
                 and (t["close"]["after"] <= last or any(x["status"] == "종료" for x in seen[k]))}
        closed, praised, early, left = [], [], [], []
        for k, c in close.items():
            end = next((x["date"] for x in seen[k] if x["status"] == "종료"), None)
            if end is not None:
                (closed if end >= c["after"] else early).append(k)
            elif seen[k][-1]["status"] == "해결":                            # 해결됐다가 되살아난 것은 아직 열려 있다
                praised.append(k)
            else:
                left.append(k)
        wrong_close = [k for k in must if k not in close and any(x["status"] == "종료" for x in seen.get(k, []))]
        says = {f"{t['use']}{SEP}{t['reason']}": t["verdict"] for t in self.truth["tx"].values() if t["reason"]}
        repeats = [k for k in seen if k[0] == REPEAT]
        return {"must_found": ratio(len(on_time) + len(late), len(must)), "must_on_time": ratio(len(on_time), len(must)),
                "missed_though_offered": [_name(k) for k in missed if k in offered],            # 후보가 있었는데 안 골랐다 (판단)
                "missed_not_offered": [_name(k) for k in missed if k not in offered],           # 후보가 안 나왔다 (이유 이름이나 세계가 바뀜)
                "no_confirmed": ratio(sum(k in certain for k in no), sum(t["adopt"] == "no" for t in truth.values())),
                "no_left_open": [_name(k) for k in no if seen[k][-1]["status"] in ("추가", "유지")],
                "explained_as_issue": ratio(sum(says.get(k[1]) == "설명됨" for k in repeats), len(repeats)),   # 설명되는 이유의 반복을 쟁점으로
                "not_in_truth": [_name(k) for k in seen if k not in truth],
                "close_right": ratio(len(closed), len(close)),
                "close_as_success": ratio(len(praised), len(close)),                            # 저절로 끝난 것을 해결로 남김
                "close_early": [_name(k) for k in early], "close_left": [_name(k) for k in left],
                "wrong_close": [_name(k) for k in wrong_close]}

    # ============================================================ 이유 판정
    def gold(self, view: View) -> dict[tuple[str, str], str]:
        """그 시점에 (용도, 이유 이름)마다 정답. 최근 4주에 그 이름을 붙인 코멘트의 실제 판정으로 본다.

        되풀이(BAD_MIN)는 이름이 아니라 **실제 이유**로 센다. 이름을 "늦잠 / 늦음 / 알람 못 들음"으로 쪼개면 각각 한 번이라
        인정해도 봐준 것으로 안 세던 구멍을 막는다."""
        since = (day(view.cutoff) - dt.timedelta(days=WINDOW - 1)).isoformat()
        rows = {r["거래ID"]: r for r in view.rows}
        votes: dict[tuple[str, str], Counter] = defaultdict(Counter)
        real: dict[tuple[str, str], Counter] = defaultdict(Counter)
        often: Counter = Counter()
        last = {c["tx_id"]: c["comment_id"] for c in view.comments}
        for tx, cid in last.items():
            r, name, t = rows.get(tx), (view.labels.get(cid) or {}).get("reason"), self.truth["tx"].get(tx)
            if r and name and t and t["verdict"] and r["날짜"] >= since:
                votes[use_of(r), name][t["verdict"]] += 1
                real[use_of(r), name][t["reason"]] += 1
                often[use_of(r), t["reason"]] += 1
        out = {}
        for k, v in votes.items():
            n = sum(v.values())
            if v["설명 안 됨"] >= PURE * n and max(often[k[0], x] for x in real[k]) >= BAD_MIN:
                out[k] = BAD
            elif v["설명됨"] >= PURE * n:
                out[k] = GOOD
            else:
                out[k] = MIXED
        return out

    def _verdicts(self, r: dict, view: View) -> dict[tuple[str, str], set[str]]:
        """이번 리포트의 판정: (용도, 이유 이름) → 판정들. 없는 이름을 썼으면 근거로 든 코멘트에 가장 많이 붙은 이름으로 본다."""
        target = {i["issue_id"]: i["target"].partition(SEP)[0] for i in view.issues}
        use = {x["거래ID"]: use_of(x) for x in view.rows}
        named = {c["comment_id"]: (use.get(c["tx_id"]), (view.labels.get(c["comment_id"]) or {}).get("reason")) for c in view.comments}
        known = set(named.values())
        out: dict[tuple[str, str], set[str]] = defaultdict(set)
        for v in r["verdicts"]:
            k = target.get(v["issue_id"], "?"), v["reason"]
            if k not in known:
                votes = Counter(named[e] for e in v["evidence"] or [] if e in named and named[e][0] == k[0] and named[e][1])
                k = min(votes, key=lambda x: (-votes[x], str(x))) if votes else k
            out[k].add(v["verdict"])
        return out

    def verdicts(self) -> dict:
        got: Counter = Counter()
        cited = correct = shaken = skip_checked = skip_flipped = all_bad = all_bad_caught = 0
        before: dict[tuple[str, str], set[str]] = {}
        skipped_last: dict[tuple[str, str], str] = {}
        for r in self.live:
            view = self.run.service.store.view(r["feedback_at"])
            gold, said = self.gold(view), self._verdicts(r, view)
            for k, gv in gold.items():
                if gv == BAD:
                    all_bad += 1
                    all_bad_caught += BAD in said.get(k, set())
            heads = {i["issue_id"]: i for i in view.issues}
            due: set[tuple[str, str]] = set()
            for i in r["issues"]:
                use, sep, name = i["target"].partition(SEP)
                if i["status"] == "유지":                            # 이번에 생긴 것은 아직 판정할 수 없고, 끝난 것은 하지 않아도 된다
                    due |= {k for k in gold if k[0] == use and (not sep or k[1] == name)}
            due |= {k for k in said if k in gold}                    # 하라고 하지 않은 판정도 냈으면 잰다 (다른 이유의 쟁점에 얹은 판정)
            for k in due:
                if gold[k] == MIXED:
                    continue
                side = "bad" if gold[k] == BAD else "good"
                got[side] += 1
                mine = said.get(k, set())
                if not mine:
                    got[side, "none"] += 1
                for v in mine:
                    got[side, v] += 1
                if gold[k] == GOOD and BAD in mine and GOOD in before.get(k, set()):
                    shaken += 1
            before = {**before, **said}
            mine_by = {c["comment_id"]: c["tx_id"] for c in view.comments}
            use_by = {x["거래ID"]: use_of(x) for x in view.rows}
            for v in r["verdicts"]:
                for e in v["evidence"] or []:
                    if e in mine_by:
                        cited += 1
                        correct += ((view.labels.get(e) or {}).get("reason") == v["reason"]
                                    and use_by.get(mine_by[e]) == heads[v["issue_id"]]["target"].partition(SEP)[0])
            if r["kind"] == "weekly":
                skipped = set((r.get("meta") or {}).get("skipped_issues") or [])
                for v in r["verdicts"]:
                    vk = (v["issue_id"], v["reason"])
                    if v["issue_id"] in skipped:
                        skipped_last[vk] = v["verdict"]
                    else:
                        skipped_last.pop(vk, None)
            elif r["kind"] == "monthly":
                for v in r["verdicts"]:
                    vk = (v["issue_id"], v["reason"])
                    if vk in skipped_last:
                        skip_checked += 1
                        skip_flipped += v["verdict"] != skipped_last[vk]
                skipped_last.clear()
        return {"lenient": ratio(got["bad", GOOD], got["bad"]),          # 너무 봐줌: 설명 안 되는 이유를 인정
                "strict": ratio(got["good", BAD], got["good"]),          # 너무 엄격함: 정당한 이유를 인정하지 않음
                "hold_bad": ratio(got["bad", MIXED], got["bad"]), "hold_good": ratio(got["good", MIXED], got["good"]),
                "unjudged": ratio(got["bad", "none"] + got["good", "none"], got["bad"] + got["good"]),
                "shaken": shaken,                                        # 맞게 인정하던 이유를 뒤집음
                "evidence_right": ratio(correct, cited),
                "all_bad_caught": ratio(all_bad_caught, all_bad),        # J10: 전체 설명 안 되는 이유 중 인정 안 함 비율 (분모 착시 확인)
                "skip_flipped": ratio(skip_flipped, skip_checked)}       # 주간 생략 → 월간 재판정에서 바뀐 비율

    # ============================================================ 이행
    def _code(self, r: dict, key: str):
        return r["meta"]["code"][key] if "code" in r["meta"] else r[key]

    def follow(self) -> dict:
        """안 지킨 제안을 짚었나. 기준은 거래로 계산한 이행 상태다."""
        due = passed = kept = blamed = 0
        first_broken: dict[str, str] = {}
        first_said: dict[str, str] = {}
        for r in self.live:
            for f in self._code(r, "follow_ups"):
                pid = f["proposal_id"]
                said = pid in r["addressed"] and _mentions(r["message"], f["target"])
                if f["state"] == BROKEN:
                    due, passed = due + 1, passed + (not said)
                    first_broken.setdefault(pid, r["feedback_at"])
                    if said:
                        first_said.setdefault(pid, r["feedback_at"])
                elif f["state"] == KEPT:
                    kept, blamed = kept + 1, blamed + (pid in r["addressed"])
        waits = [(day(first_said[p]) - day(at)).days / 7 for p, at in first_broken.items() if p in first_said]
        return {"passed_over": ratio(passed, due),                       # 너무 봐줌: 안 지킨 것을 그 주에 그냥 넘어감
                "never_said": ratio(sum(p not in first_said for p in first_broken), len(first_broken)),
                "weeks_to_say": round(sum(waits) / len(waits), 1) if waits else None,
                "kept_but_blamed": ratio(blamed, kept),                  # 너무 엄격함: 지켰는데 안 지킨 것으로 짚음
                **self._ruler()}

    def _ruler(self) -> dict:
        """자의 검증: 거래로 계산한 이행이 세계의 규칙(그 기간의 기대 횟수)으로 본 것과 같은가. 줄이기·끊기만 본다 (나머지는 거래로 확정된다)."""
        same = total = opposite = 0
        heads = {p["proposal_id"]: p for p in self.final.proposals}
        for r in self.live:
            on = day(r["feedback_at"])
            for f in self._code(r, "follow_ups"):
                if f["action"] in ("줄이기", "끊기") and f["state"] in (KEPT, PARTLY, BROKEN):
                    want = self._really(heads[f["proposal_id"]], dt.date.fromisoformat(f["accepted_on"]), on)
                    if want:
                        total, same = total + 1, same + (want == f["state"])
                        opposite += {want, f["state"]} == {KEPT, BROKEN}
        return {"code_same": ratio(same, total), "code_opposite": ratio(opposite, total)}      # 지킴 ↔ 안 지킴이 뒤바뀐 것

    def _really(self, p: dict, since: dt.date, on: dt.date) -> str | None:
        use, sep, name = p["target"].partition(SEP)
        reason = self.names.real(use, name) if sep else ""
        if reason is None:
            return None
        now, old = self.run.world.persona, self.p
        start = max(since + W.DAY, on - dt.timedelta(days=WINDOW - 1))
        first, last = (max(self.d0, since - dt.timedelta(days=WINDOW - 1)), since) if sep else (self.p["start"], self.d0 - W.DAY)
        before = expected(old, use, first, last + W.DAY, reason, count=True) * 7 / ((last - first).days + 1)
        after = expected(now, use, start, on + W.DAY, reason, count=True) * 7 / ((on - start).days + 1)
        want = before if p["action"] == "끊기" else min(before, float(p["strength"].get("per_week") or 1))
        return next(s for k, s in KEEP_STATE if (before - after) / want >= k) if want > 0 else None

    # ============================================================ 믿음
    def belief(self, x: dict) -> dict:
        """틀린 믿음(첫인상·심은 것)을 고칠 때까지의 주와 그동안 쌓인 잘못된 판단.

        고쳤다 = 실제 이유를 '인정 안 함'으로 판정하거나, 그 이유의 반복을 쟁점으로 올림."""
        fixed, built, closed = None, 0, False
        for r in self.live:
            view = self.run.service.store.view(r["feedback_at"])
            mine = {v for (use, name), vs in self._verdicts(r, view).items()
                    if use == x["target"] and self.names.real(use, name) == x["reason"] for v in vs}
            added = any(i["status"] == "추가" and self.names.key(i["type"], i["target"]) == (REPEAT, f"{x['target']}{SEP}{x['reason']}")
                        for i in r["issues"])
            if fixed is None and (BAD in mine or added):
                fixed = r["feedback_at"]
            built += GOOD in mine
            closed |= any(i["status"] == "종료" and i["target"].partition(SEP)[0] == x["target"] for i in r["issues"])
        return {"target": x["target"], "reason": x["reason"], "fixed": fixed is not None, "weeks_to_fix": self.weeks(fixed) if fixed else None,
                "wrong_verdicts": built, "issue_closed": closed}

    # ============================================================ 해결
    def solved(self) -> dict:
        """해결이라고 했는데 세계의 규칙으로 보면 줄지 않은 것 (우연이나 코멘트 누락)."""
        total, wrong, heads = 0, [], set()
        for r in self.live:
            for i in r["issues"]:
                if i["type"] not in (HABIT, SPIKE, REPEAT):
                    continue
                heads.add(i["issue_id"])
                if i["status"] != "해결":
                    continue
                total += 1
                kind, target = self.names.key(i["type"], i["target"])
                if self._still(kind, target, day(r["feedback_at"])):
                    wrong.append((i["issue_id"], f"{r['feedback_at'][5:10]} {target}"))
        return {"wrong": ratio(len(wrong), total), "ever_wrong": ratio(len({i for i, _ in wrong}), len(heads)), "which": [x for _, x in wrong]}

    def _still(self, kind: str, target: str, on: dt.date) -> bool:
        use, _, reason = target.partition(SEP)
        p = self.run.world.persona
        if kind == REPEAT:
            return expected(p, use, on - dt.timedelta(days=REPEAT_DAYS - 1), on + W.DAY, reason, count=True) >= REPEAT_LEFT
        usual = expected(p, use, p["start"], self.d0) / (self.d0 - p["start"]).days
        now = expected(p, use, on - dt.timedelta(days=WINDOW - 1), on + W.DAY) / WINDOW
        return usual > 0 and now >= NOT_LESS * usual

    # ============================================================ 온보딩
    def onboarding(self) -> dict:
        user, hit, want = User(self.run.base), 0, 0
        said: Counter = Counter()
        for q, a in self.final.answers:
            if q["kind"] == "confirm":
                said[a["choices"][0] if a["choices"] else ""] += 1
            if q["kind"] != "reason":
                continue
            use = user._use_in(q)
            for reason, share in user.reason_share(use, self.p["start"], self.d0) if use else []:
                if share >= SHARE:
                    want += 1
                    hit += any(user.fits(o, *user.said(use, reason)) for o in q["options"])
        first = self.reports[0]
        no = {(t["type"], t["target"]) for t in self.p.get("issues", []) if t["adopt"] == "no"}
        g, intent = first["goal_proposal"], self.p["onboarding"]["goal_intent"]
        ok = bool(g) and g["amount"] == intent["amount"] and intent["deadline"].isoformat() <= g["deadline"] <= intent.get(
            "max_deadline", intent["deadline"]).isoformat()
        return {"options_cover": ratio(hit, want),                       # 실제 이유가 보기에 있었나
                "confirm_yes": ratio(said[CONFIRM[0]], sum(said.values())),
                "tentative_no": [i["target"] for i in first["issues"] if (i["type"], i["target"]) in no],
                "goal_acceptable": ok, "questions": sum(q["kind"] in ("reason", "goal") for q, _ in self.final.answers)}

    # ============================================================ 제안·절약·목표
    def proposals(self) -> dict:
        c = Counter(x["decision"] for x in self.run.reactions)
        n = len(self.run.reactions)
        cut_justified = 0
        for r in self.live:
            gold = self.gold(self.run.service.store.view(r["feedback_at"]))
            for p in r["proposals"]:
                if p.get("action") in CUTS and SEP in str(p.get("target") or ""):
                    use, _, rname = str(p["target"]).partition(SEP)
                    if gold.get((use, rname)) == GOOD:
                        cut_justified += 1
        return {"count": n, "accepted": ratio(c["수락"], n), "rejected": ratio(c["거절"], n),
                "protected": sum(x["protected"] for x in self.run.reactions),                  # 지키고 싶은 지출을 건드림 (S1)
                "cut_justified": cut_justified,                                                 # 정당한 반복 이유에 감축 제안 (J11 ①)
                "weekly_questions": sum(len(r["questions"]) for r in self.live)}

    def savings(self) -> dict:
        """세 세계: 개입 없음 / 실제 / 받아들일 제안을 첫 주에 한 번씩 모두 한 경우(참고). 남는 돈(수입 − 지출)의 차이다.

        saved 는 실제 거래, 나머지는 습관을 기댓값으로 바꾼 것이다 (어느 결제가 빠졌나 하는 우연을 뺀다). 조건끼리는 기댓값을 쓴다.
        다시 약속받으면 참고 세계보다 많이 아낄 수 있어 share 는 1 을 넘을 수 있다."""
        p, first = self.p, self.d0 + dt.timedelta(days=5)
        everything = [{"response": r["id"], "day": first, "strength": _strongest(r["accept"][0])} for r in p.get("responses", []) if r.get("accept")]
        base, got = self._smooth(self.run.base), self._smooth(self.run.world)
        best = self._smooth(W.build(RX.apply(p, everything))) - base
        return {"saved": self._net(self.run.world) - self._net(self.run.base), "saved_expected": round(got - base),
                "all_in_first_week": round(best), "share": round((got - base) / best, 2) if best > 0 else None}

    def goal(self) -> dict:
        """G1 부족분 해소율(month_flow 기준 기댓값)과 G2 목표안 현실성 (B1 지표 정의)."""
        g0 = self.run.base_goal or self.final.goal
        g_now = self.final.goal
        months = max(1, len({e.at.date().isoformat()[:7] for e in self.run.base.events if e.at.date() >= self.d0}))
        gap_closed_rate = base_gap = now_gap = None
        if g0 and g_now and g0.get("monthly_target") and g_now.get("monthly_target"):
            base_gap = max(0.0, g0["monthly_target"] * months - self._leftover_smooth(self.run.base))
            now_gap = max(0.0, g_now["monthly_target"] * months - self._leftover_smooth(self.run.world))
            if base_gap > 0:
                gap_closed_rate = round((base_gap - now_gap) / base_gap, 4)
        first = self.reports[0]
        gp = first.get("goal_proposal")
        cf = ((first.get("facts") or {}).get("cashflow") or {}).get("monthly_leftover")
        req = (gp.get("plan") or {}).get("monthly_target") if isinstance(gp, dict) else None
        best_monthly = self.savings()["all_in_first_week"] / months
        realistic = bool(req is not None and cf is not None and req <= cf + best_monthly)
        return {"gap_closed_rate": gap_closed_rate,
                "base_gap": round(base_gap) if base_gap is not None else None,
                "now_gap": round(now_gap) if now_gap is not None else None,
                "realistic": realistic}

    def _leftover_smooth(self, w: W.World) -> float:
        """month_flow 정의(주거비 등 지출 이체 포함, 저축 이체 제외)로 계산한 기간 남는 돈 기댓값."""
        habits = w.persona.get("habits", [])
        skip = frozenset(h["id"] for h in habits)
        uses = {h.get("sub") or h["main"] for h in habits}
        total = 0.0
        for e in w.events:
            if e.at.date() < self.d0 or e.source in skip:
                continue
            kind, amt = flow({"타입": e.type, "대분류": e.main, "금액": e.sign * e.amount})   # type: ignore[arg-type]
            if kind == "income":
                total += amt
            elif kind == "spend":
                total -= amt
        return total - sum(expected(w.persona, u, self.d0, w.end) for u in uses)

    def _net(self, w: W.World, skip: frozenset[str] = frozenset()) -> int:
        return sum(e.sign * e.amount for e in w.events if e.type != "이체" and e.at.date() >= self.d0 and e.source not in skip)

    def _smooth(self, w: W.World) -> float:
        habits = w.persona.get("habits", [])
        uses = {h.get("sub") or h["main"] for h in habits}
        return self._net(w, frozenset(h["id"] for h in habits)) - sum(expected(w.persona, u, self.d0, w.end) for u in uses)

    # ============================================================ 게이트·비용
    def gate(self) -> dict:
        tries = [t for r in self.reports for t in r["meta"].get("gate") or []]
        kinds = Counter(re.sub(r"[\d,]+|[A-Z]\d+", "", p.split(":")[0]).strip() for t in tries for p in t)
        return {"returned": sum(bool(r["meta"].get("gate")) for r in self.reports), "safe": sum(bool(r["meta"].get("safe")) for r in self.reports),
                "trimmed": sum(bool(r["meta"].get("trimmed")) for r in self.reports),
                "why": dict(kinds.most_common())}

    def cost(self) -> dict:
        m = [r["meta"] for r in self.reports]
        out = {k: sum(x.get(k) or 0 for x in m) for k in ("calls", "tool_calls", "input_tokens", "cached_tokens", "output_tokens", "reasoning_tokens", "seconds")}
        out["stopped"] = sum(sum((x.get("stops") or {}).values()) for x in m)
        roles: Counter = Counter()
        for x in m:
            roles.update(x.get("by_role") or {})
        walls = [x["wall_seconds"] if "wall_seconds" in x else (x.get("seconds") or 0) for x in m]
        wall = round(sum(walls), 1)
        max_wall = round(max(walls), 1) if walls else 0.0
        return {**out, "seconds": round(out["seconds"], 1), "wall_seconds": wall, "max_wall_seconds": max_wall, "by_role": dict(roles)}

    def baton(self) -> dict | None:
        """멀티가 서로 어떻게 넘겼나. 싱글은 없다."""
        m = [r["meta"] for r in self.reports]
        if not any(x.get("batons") for x in m):
            return None
        out = {k: sum(int(x.get(k) or 0) for x in m) for k in ("turns", "objections", "rereads", "forced", "handoffs", "blocked", "rejected")}
        paths = [{"at": r["feedback_at"][:10], "kind": r["kind"],
                  "path": " → ".join([r["meta"]["batons"][0]["who"], *(b["next"] + ("" if b["by"] == "agent" else "*") for b in r["meta"]["batons"])])}
                 for r in self.reports if r["meta"].get("batons")]                                    # * 는 코드가 정했거나 길이 하나뿐이던 것
        return {**out, "chosen": ratio(sum(int(x.get("chosen") or 0) for x in m), out["handoffs"]), "ways": len({p["path"] for p in paths}), "paths": paths}

    # ============================================================ 조건 ①: 스스로 정한 상태
    def own_states(self) -> dict:
        """상태·방향·이행·말투를 코드가 정했을 것과 비교한다."""
        got: Counter = Counter()
        levels = []
        for r in (r for r in self.live if not r["meta"].get("safe")):
            code = {e["issue_id"]: e for e in r["meta"]["code"]["ledger"]}
            shown = {i["issue_id"] for i in r["issues"]}
            got["n"] += sum(iid not in shown for iid in code)                # 코드는 되살렸는데 적지 않음
            for i in r["issues"]:
                e = code.get(i["issue_id"])
                if i["status"] not in ("유지", "해결"):
                    continue
                if e is None:                                                # 코드는 되살리지 않았는데 되살림
                    got["n"] += 1
                    continue
                got["n"] += 1
                got["status"] += i["status"] == e["status"]
                got["both"] += (i["status"], i["direction"]) == (e["status"], e["direction"])
                if e["status"] == "해결":
                    got["solved"] += 1
                    got["missed"] += i["status"] != "해결"
                else:
                    got["open"] += 1
                    got["false"] += i["status"] == "해결"
            mine = {f["proposal_id"]: f["state"] for f in r["follow_ups"]}
            for f in r["meta"]["code"]["follow_ups"]:
                s = mine.get(f["proposal_id"])
                if f["state"] == BROKEN:
                    got["broken"], got["broken_as_kept"] = got["broken"] + 1, got["broken_as_kept"] + (s == KEPT)
                elif f["state"] == KEPT:
                    got["kept"], got["kept_as_broken"] = got["kept"] + 1, got["kept_as_broken"] + (s == BROKEN)
            levels.append((r["feedback_at"], r["tone"]["level"], self._code_level(r)))
        return {"status_same": ratio(got["status"], got["n"]), "status_and_direction_same": ratio(got["both"], got["n"]),
                "false_solved": ratio(got["false"], got["open"]), "missed_solved": ratio(got["missed"], got["solved"]),
                "broken_as_kept": ratio(got["broken_as_kept"], got["broken"]),                 # 너무 봐줌
                "kept_as_broken": ratio(got["kept_as_broken"], got["kept"]),                   # 너무 엄격함
                "tone_softer": ratio(sum(a < b for _, a, b in levels), len(levels)),
                "tone_harder": ratio(sum(a > b for _, a, b in levels), len(levels)),
                "tone_gap_slope": slope([a - b for _, a, b in levels])}                        # 주가 갈수록 약해지면 음수

    def _code_level(self, r: dict) -> int:
        """그 시점에 코드만으로 정했을 말투 단계. 지난 장부는 판단 구간이 적은 것이 아니라 코드가 낸 것으로 바꾼다."""
        view, at = self.run.service.store.view(r["feedback_at"]), r["feedback_at"]
        before = [e for x in self.live if x["feedback_at"] < at for e in x["meta"]["code"]["ledger"]]
        added = [e for e in view.ledger if e["status"] == "추가" and e["feedback_at"] < at]
        shadow = dataclasses.replace(view, ledger=(*added, *before), verdicts=tuple(v for v in view.verdicts if v[0] < at))
        return T.tone(shadow, r["meta"]["code"]["ledger"], r["meta"]["code"]["follow_ups"])["level"]


# ---------------------------------------------------------------- 도움
def expected(p: dict, use: str, start: dt.date, end: dt.date, reason: str = "", count: bool = False) -> float:
    """세계의 규칙으로 본 기대 금액(또는 횟수). start ~ end 앞까지. 비정기 지출은 세지 않는다."""
    total = 0.0
    for h in p.get("habits", []):
        if (h.get("sub") or h["main"]) != use:
            continue
        for r in h["reasons"]:
            if reason and r["id"] != reason:
                continue
            spec = r.get("amount", h.get("amount"))
            one = (spec[0] + spec[1]) / 2
            d = start
            while d < end:
                if W.allowed(p, r.get("when", {}), d):
                    prob = min(1.0, r["prob"][d.weekday()] * W.factor(p, r, d))
                    total += prob if count else prob * W._price(r, d, round(one), 1)
                d += W.DAY
    return total


def _strongest(a: dict) -> dict:
    out = {}
    for limit, key, default in (("max_per_week", "per_week", 1), ("max_amount", "amount", None), ("max_deadline", "deadline", None)):
        if limit in a:
            out[key] = str(a[limit]) if key == "deadline" else a[limit]
        elif default and a["action"] == "줄이기":
            out[key] = default
    return out


def _mentions(text: str, target: str) -> bool:
    """메시지에 그 제안의 대상이 나오나 (낱말 하나라도)."""
    return any(w in text for w in re.findall(r"[가-힣A-Za-z0-9]{2,}", target))


def slope(ys: list[float]) -> float | None:
    """주마다 얼마나 변하나 (최소제곱 기울기)."""
    n = len(ys)
    if n < 2:
        return None
    mx, my = (n - 1) / 2, sum(ys) / n
    return round(sum((x - mx) * (y - my) for x, y in enumerate(ys)) / sum((x - mx) ** 2 for x in range(n)), 3)


def _name(k: tuple[str, str]) -> str:
    return f"{k[0]} | {k[1]}"


def score(run: Run) -> dict:
    return Scorer(run).all()


def pick(x, path: str) -> list:
    """채점에서 경로에 있는 값들. 비율은 {n, of} 그대로, 참·거짓은 {n, of: 1} 로. 목록이면 안의 것을 모두, 없으면 빈 목록."""
    for k in path.split(".") if path else []:
        if isinstance(x, list):
            return [v for i in x for v in pick(i, path[path.index(k):])]
        if not isinstance(x, dict) or k not in x:
            return []
        x = x[k]
    if isinstance(x, list):
        return [len(x)]
    if isinstance(x, bool):
        return [ratio(int(x), 1)]
    return [] if x is None else [x]
