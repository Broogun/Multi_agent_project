# 00. 현재 상태

새 세션은 [작업 규칙](05-working-agreement.md) 다음에 이 문서를 읽는다. 작업마다 **자기 담당 줄**을 갱신한다. 40줄 이내, 본문 복제 금지(링크만).

- 마지막 갱신: 261202

## 단계
계약·가짜 구현·역할별 TODO를 기본 협업 구조로 사용. 외부 검색·LLM 연동은 보류 → [기본 구조 정리](reports/261124-1655-a-base-structure.md). 이전 코드는 태그 `archive/v0-data-pipeline`에 보존 → [전환 리포트](reports/261124-1600-a-search-pivot.md)

## 핵심 결정
- 검색 결과는 별도 검색 창에 그대로 표시, 에이전트·DB로 들어가지 않음 → [06](06-search-policy.md)
- 계산 가격은 사용자가 판매처에서 확인한 값과 공공 데이터만 → [06](06-search-policy.md)
- LLM은 숫자를 만들지 않음, 결정은 사용자 → [05 §3](05-working-agreement.md#3-원칙-기획의-결정-사항)
- 검색은 GPT 웹 검색 + 허용 도메인 + 표시 전 필터, 링크만 표시 → [06](06-search-policy.md). 에이전트 LLM은 GPT(gpt-6.1-terra)로 실행 중
- 역할: A Broogun · B parky2won · C KIM-YUNHO. 모듈 계약은 `contracts.py`, 미완성 부분은 `fakes.py` 로 개발 → [05 §1](05-working-agreement.md#1-역할과-담당-범위)

## 담당별 현황 (자기 줄만 고친다)
| 담당 | 지금 하는 일 | 막힌 것 |
|---|---|---|
| A 검색·에이전트 (Broogun) | Swarm 장기 기억(#27), 보호 지출·쿨다운 및 2명 구조 실험(#28), 스마트초이스 비교(#30). #30 후속: 본인 부담액 미확인 시 비교 보류·사용자 답에 근거한 저축 처리·회귀 테스트 → [리포트](reports/261130-1407-a-confirmed-costs.md). 2명 구조 운영 안전(요금제 점검 상태·검증 실패 마무리)과 사이트 링크 안내(가격 없이 링크만, 허용 3곳) → [파이프라인 §4.5](architecture/external-info-pipeline.md) (#40으로 main 반영). 주간 쟁점 분석(유저 메모)·말투 단계(#41). 메모 분류(충동 인정·한 번뿐인 일·계획된 지출·판단 불가, 설명된 지출만 신호에서 뺌, 같은 대분류 반복 제한)는 이 PR. coach 화면(디자인 캔버스 컨셉, `coach/app`, 실행은 `coach/sim/live.py`)은 PR #47 리뷰 대기 평가 실행기 `coach/sim/evaluate.py`: 한 명이 명령 하나로 지표·판정·피드백 결과 분류·채점기 검증(가짜 코치 4종)·규칙 진단·출발선 지문 (B1 지표 정의와 함께, #54 대체, 261201). coach 보안 1차: LLM 전송 경계·입력 한도·금액 근거 분리·운영 중지 → [리포트](reports/261202-1325-a-coach-security-boundary.md). 금액 근거 결합: 대상·기간·종류를 ID로 묶고 코드가 문장 생성(코치 내부) → [리포트](reports/261202-1402-a-money-bindings.md). 보안·거버넌스·Ops M0~M6 구현·오프라인 검증·팀장 결정에 따른 운영 담당 확정 완료(리뷰·main 반영 별도) → [미션 TODO](todo/coach-harness-missions.md), [완료 범위·결정 기록](reports/261203-1835-a-coach-handover.md). 대안 찾기 UI(첫 화면·홈·설정): 요금제·청년 지원 안내 링크, 개인 입력/LLM/DB와 분리 → [근거](reports/261204-0014-a-coach-alternatives.md). | 월 저축액 정의(C), `SearchPanelEvent` '더 보기' 칸 계약 변경(C), 허용 사이트 약관 확인(미확인 7곳), 시간당 데이터 참고값 출처, 옛 `agent/`와 새 `coach/`가 말투·메모·이행을 따로 하는 것의 정리(어느 쪽을 시연 본체로 할지) |
| B 데이터·평가 (parky2won) | 싱글 에이전트 고도화 시작: 원본은 두고 `single-v2` 추가 (v2: 한국어 검사·반복 질문/제안 차단은 3회 실행, 나눠 낸 결제 후보 등 이후 수정은 실제 모델 확인 전), 싱글·멀티 비교 정리 → [문서](reports/261130-1445-b-single-baseline-vs-multi.md), 원본 P1 ~12/14 실제 측정 1회 → [TODO](todo/single-agent-opt.md), 채점 심판 입력 잘림 수정(#32) → [리포트](reports/261130-1400-b-judge-truncation.md), `coach/` B1 지표 정의표 초안(A 결정 반영, C 답 대기. 가짜 LLM 확인에서 개인정보 형식이 LLM 입력에 그대로 감) → [초안](reports/261201-1217-b-metric-definitions.md), B2 공격 입력 테스트(코드 방어만. 도구 인자로 피드백 중단 등 못 막는 것은 xfail) → `tests/test_coach_attacks.py` coach 화면 개편(가입 흐름·홈·기록·목표·설정·주간/월간 리포트를 목업 화면 언어로, 개발용 표시는 `?dev=1`로): 화면 + 서비스 수정(말투 단계 지난 주 반영·재수락 잠금, 온보딩 질문 개선, 뒤로 가기, **파일 저장·이어 가기·데이터 지우기 연결(D3, 화면 시연 범위)**) → [리포트](reports/261202-1028-b-coach-screen-polish.md), 브랜치 `parky2won/261201-report-tabs`. | 모델·반복 횟수·예산 미정, 지표 목표값 중 C 의견·U1 실패선·J11 ②③, C의 네 케이스 실행 기록(빈 지표 채우기); 선택 동의 미적용(거래 행에 적요 칸 없음, C와 형식 합의) |
| C 화면·연동 (KIM-YUNHO) | 데모 거래 데이터: 통합 거래내역(입력 경로 B 가정) 생성기 + P1~P5 초안(PR #8 머지), Supabase 열람용 공유(5명, 1/31까지), 시연 시나리오 초안 → [09](09-demo-scenario.md), LLM 평가 단계 1: 데모 데이터 1/31까지 연장·기간 중 쟁점 추가 (원래 2주는 그대로) → [리포트](reports/261127-0146-c-demo-live-extension.md), P1 기준선을 기록 응답으로 채점할 수 있는 케이스만 돌리는 스크립트 (`scripts/eval_single_agent_p1_reply_cases.py`), 싱글 에이전트 기준선 + 비교 하네스 초안 (`src/spending_agent/baseline/`, 가짜 LLM으로만 검증) → [리포트](reports/261127-1119-c-single-agent-baseline.md), LLM 평가 단계 2: 반응 규칙·자기 기록 효과 초안 P1~P5, 세 세계 비교 → [리포트](reports/261127-1135-c-response-rules.md), 압축 메모리 기반 Swarm 설계·실행 계획 초안 → [설계 계획](architecture/memory-backed-swarm-plan.md), 기준선 하네스를 P1~P5 반응 규칙에 맞춤 (제안 강도 4가지·제안한 날·기댓값 채점·막은 쟁점) → [리포트](reports/261127-1400-c-harness-strengths.md), 온보딩 목표를 대화로 정하게 바꿈 (고정 질의에서 목표 뺌, 보고서·목표안·목표 생성 버튼, 온보딩 질문 5개, 남는 돈 = 수입 − 지출, Swarm 온보딩 흐름, 목표 달성 채점) → [리포트](reports/261127-1900-c-onboarding-goal.md), 새 데이터 방향 제안: 마이데이터 통합 전제 + 매일 코멘트 → [11 전체 계획](11-comment-flow-plan.md), 전체 빌드(새 패키지 `coach/`, B0~B11) → [12](12-build-plan.md), B1 뼈대·B2 계산·B3 데이터 N1~N3 → [13](13-coach-personas.md), [리포트](reports/261130-2009-c-coach-engine-data.md), B4~B7 판단 구간 싱글·멀티 (가짜 LLM으로만 검증) → [리포트](reports/261130-2145-c-coach-brains.md), B8 준비: 조건 ①·채점·실행기·Claude 연결부 → [리포트](reports/261201-0043-c-coach-compare.md), 시험 실행 → [리포트](reports/261201-0155-c-coach-pilot.md), N1 두 달 점검 → [리포트](reports/261201-0412-c-coach-n1-check.md), 의도 묶기·쟁점별 묶음 → [리포트](reports/261201-0447-c-coach-intent-cases.md), 멀티를 LangGraph 스웜으로 → [리포트](reports/261201-1100-c-coach-swarm.md), N1 점검 2 → [리포트](reports/261201-1110-c-coach-n1-check2.md), 구성 비교 케이스 → [14](14-compare-cases.md), 네 케이스 첫 비교 → [리포트](reports/261201-1225-c-coach-n1-four-cases.md), 나뉜 이유 습관 재후보(`candidates.py`)·케이스 6 동적 쟁점별 Judge 가설 프로토타입(`DynamicBrain`)·케이스 7 2명 단방향(`DuoBrain`)·4케이스(`2·7·3·6`) 공통 출발선 상향 통일(월간 재검토·검색 격리 도구·판정 프롬프트·`wall_seconds`)·B1 누락 지표(`G1`·`G2`·`J10`·`J11`·`K3`·`K4`·목표 조정 반영)·`loop._run` `OverflowError` 수정 → [14](14-compare-cases.md), [리포트](reports/261201-1800-c-four-case-eval-alignment.md), 반응 규칙을 용도·실제 이유로 고르게 수정(F1·F1-2)·케이스 `6b`(원문 전략가) 추가·N1~N3 × 2회(24실행) 4구조(`2·7·3·6b`) 실제 GPT 비교 완료 → [리포트](reports/261202-0310-c-four-case-n123-repeat2.md), [반응 규칙](reports/261201-2030-c-reaction-rule-matching.md), [수정사항](todo/coach-eval-fixes.md) | 새 데이터 방향 팀 합의 (입력 경로 B 대체), 기록 형식(3명) 합의, B8 본 실행의 비용 승인, 온보딩 보고서·목표안 형식 계약 합의, 공유 DB 다시 올리기 (머지 뒤) |

## 열린 질문
- 검색 기반으로 바꾸면서 남길 기능 범위 (구독 점검·목표 계산을 유지할지) → [03](03-product-plan.md)
- 검색 이용 조건(데이터 보관·출처 표시·결과 순서 변경) 확인 → [06](06-search-policy.md#미확인-구현-전에-확인)

## 다음 액션
→ [TODO 목록](todo/00-todo-list.md)
