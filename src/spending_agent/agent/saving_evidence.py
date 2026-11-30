"""이름 없는 출금을 지출에서 빼기 전에 실제 질문·답 근거를 연결한다.

분명한 금액·날짜와 저축 표현만 인정한다. 모호한 답은 추가 확인 대상으로 남긴다.
LLM이 만든 이체 분류나 도구 인자만으로 저축을 확정하지 않는다.
"""
from __future__ import annotations

import re
from collections import Counter

_MONEY = re.compile(r"(\d[\d,]*)\s*(만\s*원|원)")
_DAY = re.compile(r"(?<!\d)(\d{1,2})\s*일")
_SAVING = re.compile(r"저축|적금|저금")
_UNCERTAIN = re.compile(r"모르|아마|같아|같네|같습|예정|계획|아직")
_NOT_SAVING = re.compile(r"아니|아닙|않|없|안\s*(?:해|하|넣|모)|월세|관리비|보험|생활비|용돈|정산|환불")
_YES = re.compile(r"\s*(네|예|응|맞아요|맞습니다)[.!\s]*")


def _amounts(text: str) -> set[int]:
    return {int(n.replace(",", "")) * (10000 if unit.startswith("만") else 1)
            for n, unit in _MONEY.findall(text)}


def saving_verdicts(rows: list[dict], replies: list[dict]) -> dict[int, dict]:
    """거래에 있는 출금에 연결되는 답만 반환한다. 뒤의 답이 앞의 답을 갱신한다."""
    days: dict[int, set[int]] = {}
    counts: dict[int, Counter] = {}
    for r in rows:
        if r.get("타입") == "이체" and r.get("대분류") == "미분류" and int(r["금액"]) < 0:
            days.setdefault(-int(r["금액"]), set()).add(int(r["날짜"][8:10]))
            counts.setdefault(-int(r["금액"]), Counter())[r["날짜"][:7]] += 1
    out = {}
    for q in replies:
        target, answer = str(q.get("target", "")), str(q.get("answer", ""))
        target_amounts = _amounts(target)
        target_days = {int(d) for d in _DAY.findall(target)}
        question = str(q.get("question", ""))
        for clause in re.split(r"[.!?;\n]|이고|이며", answer):
            money = _amounts(clause)
            dates = {int(d) for d in _DAY.findall(clause)}
            for amount, actual_days in days.items():
                if max(counts[amount].values()) > 1:
                    continue                    # 같은 달 같은 금액의 출금 여러 건은 금액만으로 구분할 수 없다
                if money:
                    linked = money == {amount}
                elif dates:
                    linked = actual_days <= dates and bool(dates & target_days) and amount in target_amounts
                else:
                    linked = target_amounts == {amount}
                if not linked:
                    continue
                saving = bool(_SAVING.search(clause))
                if _YES.fullmatch(answer) and _SAVING.search(question) and not _NOT_SAVING.search(question):
                    saving = True
                uncertain = bool(_UNCERTAIN.search(clause))
                if uncertain or _NOT_SAVING.search(clause):
                    saving = False
                elif not saving:
                    continue
                out[amount] = {"is_saving": saving, "uncertain": uncertain, "target": target, "answer": answer,
                               "question": question, "date": q.get("date")}
    return out
