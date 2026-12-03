"""네트워크 없는 제공자/루프 단위 검사의 명시적 권한. 서비스 검사는 자체 사용자 동의로 대체한다."""
import copy
from contextlib import contextmanager

from spending_agent.coach import consent
from spending_agent.coach.store import Store


class UnitScope(consent.EgressScope):
    """단위 검사의 임의 프로토콜 자료는 보존한다. 실제 서비스에서는 이 형식을 쓰지 않는다."""
    def message(self, text, role):
        return self.hide(text)

    def tool_output(self, name, raw):
        return self.hide(raw)


@contextmanager
def allowed_ai():
    store = Store()
    user = store.user("unit")
    user.add_consents(["거래", "가맹점"], "2026-12-01")
    state = user.set_ai_consent(True, ["거래", "가맹점"], "2026-12-01")
    scope = UnitScope(user, "feedback", state["revision"], True, frozenset(state["scopes"]), "unit")
    try:
        with consent.bind(scope):
            yield scope
    finally:
        store.close()


def business_reports(reports):
    """독립 실행의 동의 사건 ID는 다르다. 실제 판단·금액·상태는 그대로 비교한다."""
    result = copy.deepcopy(reports)
    for report in result:
        report["meta"].pop("ai_consent_revision", None)
    return result
