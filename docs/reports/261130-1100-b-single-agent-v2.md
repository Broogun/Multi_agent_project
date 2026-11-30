# 싱글 에이전트 고도화는 원본을 남기고 v2 에서 한다

- 날짜: 261130
- 작성: B (parky2won), Claude Code로 작성
- 관련: [TODO single-agent-opt](../todo/single-agent-opt.md), [기준선 하네스 리포트](261127-1119-c-single-agent-baseline.md)

## 결론
`baseline/single.py` 는 비교 기준으로 그대로 두고, 개선은 `baseline/single_v2.py` (`--agent single-v2`)에서 한다.

## 배경
싱글 에이전트 고도화를 맡았다. 원본은 Swarm 비교의 기준선이라 직접 고치면 비교 기준이 사라진다.

## 한 일 / 결정
- `single.py` 를 복사해 `single_v2.py` 를 만들었다. 지금은 클래스 이름·에이전트 이름·설명만 다르다.
- CLI `--agent` 에 `single-v2` 를 더했다.

## 버린 대안
- `single.py` 직접 수정: 전후 비교와 Swarm 비교의 기준이 없어진다.
- 원본 클래스를 상속: 프롬프트·루프를 바꾸려면 원본과 얽힌다.

## 근거
`single-v2` 는 실제 모델로 돌리지 않았다 (성능 개선 여부 미확인). 원본 측정 결과는 [TODO 진행 기록](../todo/single-agent-opt.md#진행-기록).

## 다음
- 원본 `single` 의 실제 모델 측정부터 → [TODO](../todo/single-agent-opt.md)
