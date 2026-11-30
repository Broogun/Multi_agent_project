"""피드백 날짜: 주간은 일요일 저녁, 월간은 말일 저녁. 말일이 일요일이면 월간 하나로 합친다 (docs/11 §7)."""
from __future__ import annotations

import datetime as dt

FEEDBACK_HOUR = 21           # 이 시각 뒤에 들어온 거래와 쓴 코멘트는 다음 피드백에서 다룬다
DAY = dt.timedelta(days=1)


def kind_on(day: dt.date) -> str | None:
    if (day + DAY).month != day.month:
        return "monthly"
    return "weekly" if day.weekday() == 6 else None


def cutoff_on(day: dt.date) -> str:
    return dt.datetime.combine(day, dt.time(FEEDBACK_HOUR)).isoformat()


def next_feedback(after: dt.date) -> dt.date:
    """after 다음 날부터 처음 오는 피드백 날."""
    d = after + DAY
    while kind_on(d) is None:
        d += DAY
    return d
