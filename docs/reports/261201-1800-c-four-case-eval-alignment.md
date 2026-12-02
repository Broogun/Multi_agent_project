# 4개 구조(2·7·3·6) 평가 출발선 정렬·2명 단방향(`DuoBrain`)·B1 지표 반영

- 날짜: 261201
- 작성: C (KIM-YUNHO)
- 관련: [14 비교 케이스](../14-compare-cases.md), [B1 지표 정의표](261201-1217-b-metric-definitions.md), [쉬운 지표 설명](../architecture/metrics-explainer.md), PR #55

## 결론
- 비교 대상 4개 구조—**케이스 2**(싱글 + 코드 판단자), **케이스 7**(2명 단방향 `Judge → Coach`, 신설), **케이스 3**(3명 자율 스웜), **케이스 6**(4역할 쟁점별 동적 `Issue Judge × N`)—가 **동일한 공통 출발선 위에서 각 구조의 고유한 설계 차이로만 비교**되도록 정렬했다.
- B1 지표 정의표([261201-1217-b-metric-definitions.md](261201-1217-b-metric-definitions.md))에서 아직 코드에 없던 지표(`G1`·`G2`·`J10`·`J11 ①`·`K3`·`K4 wall_seconds`)와 운영 중 `목표 조정` 반영, B2 `OverflowError` 결함(`loop._run`)을 구현·연결했다.
- 본 검증은 가짜 LLM(`stub`)과 단위·평가 실행기 기준이다. 실제 유료 LLM 비교는 비용 승인 뒤 별도 진행한다.

## 배경
- 케이스 6에만 먼저 들어간 기능(월간 `closed_or_solved`/`reopen`/`missed_uses`, 같은 주 `확정` 채택 즉시 판정·제안, 격리 검색 도구, 최신 판정·U1 프롬프트)이 케이스 2·3에는 없었고, 2명 구조(케이스 7)는 미구현 상태였다.
- 그대로 비교하면 아키텍처 차이가 아니라 기능 유무와 측정 편차(`seconds` vs 병렬 `wall_seconds`, `G1`/`G2`/`J10`/`J11`/`K3` 공백)가 점수를 왜곡한다.

## 한 일 / 결정
1. **4개 케이스 공통 출발선 상향 통일 (구조별 특성은 유지)**
   - 공통 입력·기능: 월간 재검토(`closed_or_solved`·`reopen`·`missed_uses`), 같은 주 `확정` 채택 즉시 판정·제안(`sight._as_judged`, `with_intents`/`with_targets`), 격리 검색 도구(`build_search_tools`, `docs/06` 준수), 최신 판정·U1(≤2) 프롬프트, `wall_seconds` 기록을 4개 케이스 전부로 통일.
   - 구조별 차이는 그대로 유지:
     - 케이스 2 (`SingleBrain(own_states=False)`): 1명 전체 맥락·단일 호출
     - 케이스 7 (`DuoBrain`): 블라인드 `Judge`(일일 코멘트 원문 차단, Q&A 답 전달) → `Coach` 단방향 2호출
     - 케이스 3 (`MultiBrain(blind=True, fixed=False)`): 3명 LangGraph `Command(goto=...)` 자율 바통·재읽기·제안 승인·이의
     - 케이스 6 (`DynamicBrain`): 4역할 + `Send` 쟁점별 병렬 `Issue Judge × N`·선택 스폰·`Strategist` 분리
2. **평가 지표·시뮬레이터 정합성 보완 (`score.py`, `evaluate.py`, `compare.py`, `run.py`, `loop.py`)**
   - `G1`(목표 부족분 해소율: `flows.flow()` 기준 주거비 이체 포함 `_leftover_smooth` 기준선), `G2`(목표안 현실성: `plan.monthly_target <= monthly_leftover`), `J10`(`verdicts.all_bad_caught`), `J11 ①`(`proposals.cut_justified`), `K3`(피드백당 비용, `llms.CACHE_READ` 캐시 할인 반영), `K4`(`max_wall_seconds`: 직렬 3개는 `meter.seconds`, 병렬 `DynamicBrain`은 선행 시간 + 실제 경과 시간 및 리플레이 폴백) 추가.
   - `evaluate.py` `DIAGNOSTICS`의 호출 수·시간 지표를 실행당 평균으로 통일하고, `J4`·`J5`·`J6`·`J11`·`G1`·`G2`·`R1`~`R3`·`K3`·`K4`를 한 보고서에서 바로 판정하도록 연결.
   - `run.py`에서 운영 중 `"목표 조정"` 제안 수락 시 실제 목표(`sv.set_goal`)가 갱신되도록 보완(N3 `G1` 정합).
   - `loop.py` `_run`에서 도구 인자 `OverflowError`를 잡아 검증 실패 반환(B2 공격 테스트 4건 `xfail` 해소).

## 버린 대안
- **2명 구조를 양방향(승인 왕복·이의)으로 구현**: 3명 스웜(케이스 3) 및 순서 고정(케이스 5)과 역할이 겹쳐 "단방향 2호출 대비 자율 왕복의 득실"을 분리하기 어려워 단방향(`Judge → Coach`)으로 고정.
- **4개 케이스의 호출 방식·역할 수를 강제로 동일화**: 구조 차이를 지우면 비교 의미가 없어지므로, 공통 출발선(자료·도구·게이트·지표)만 통일하고 각 구조의 제어 흐름은 그대로 둠.
- **`DynamicBrain`도 `meter.seconds`로만 `K4` 측정**: 병렬 팬아웃의 실제 대기 시간 이점을 지우므로 직렬 합(`cost.seconds`)과 실제 대기 시간(`cost.wall_seconds`)을 분리 측정.

## 근거
- `uv run ruff check .`: 통과 (`All checks passed!`)
- 전체 비네트워크 테스트(`uv run pytest -m "not live" --ignore=tests/test_coach_app_server.py -k "not test_shared_db_matches_generator" -q`): **1,183 passed, 4 skipped, 1 deselected, 17 xfailed, 0 failed** (`tests/test_coach_evaluate.py` 21/21 통과, `tests/test_coach_attacks.py` 기존 `OverflowError` `xfail` 4건 통과 전환)
- `uv run python -m spending_agent.coach.sim.evaluate --skip-rules --conditions 2 7 3 6 --out out/eval/verify-n123` (가짜 LLM, N1~N3):
  - 4개 조건 및 상한·하한·가짜 코치 4종 전부 **30/30 정상 완료**, 예외/고정문구 0건.
  - 채점기 검증: `J7`·`E1`·`G1`·`G2` 상한·하한 분리 통과, 가짜 코치 4종 전부 걸러냄, N1~N3 출발선 지문 일치 확인.
- 실제 유료 LLM 점수 및 비용: **미확인** (비용 승인 후 본 실행 예정).

## 다음
- PR #55 리뷰·머지 후, 팀 합의(모델·반복 횟수·예산 승인)에 따라 `--conditions 2 7 3 6` 실제 LLM 비교 실행.
- 공통 레이어 과제(`S6` 개인정보 마스킹, `M6` 해결 규칙 오판율, `J3` 분모 정책)는 별도 이슈로 이어감.
