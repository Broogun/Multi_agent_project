# 데모 운영 담당 확정과 M0~M6 완료 범위 정리

- 날짜: 261203
- 작성: A Broogun / Codex
- 결정: 사용자(팀장 Broogun), 이 대화에서 명시적으로 지시
- 관련: [미션 보드](../todo/coach-harness-missions.md), [운영 절차](../operations/coach-runbook.md), [담당 설정](../operations/coach-release-policy.toml), [PR #76](https://github.com/Broogun/Multi_agent_project/pull/76)

## 결론

배포 변경 검토는 B `parky2won`·C `KIM-YUNHO`, AI 중단·데이터 삭제 운영은 A `Broogun`으로 확정한다. M5의 담당 확정 대기를 해소하고 M0~M6의 구현·오프라인 검증·운영 문서 완료를 표시한다. 전체 프로젝트 완료나 main 병합·배포 완료를 뜻하지 않는다.

## 결정 근거와 이번 예외

사용자 지시:

> 그냥 확정해서 내용 정리만해줘 지금 다른 팀원들 다 바빠서 이번만 예외야

기존에 제시한 담당안을 사용자(팀장)가 이번에 직접 확정한 것으로 기록한다. 다른 팀원들의 추가 답변은 요구하지 않는다. B·C가 직접 검토·동의했다고 쓰지 않는다. 담당 확정과 내용 정리에 한정한 예외이며 일반 작업 규칙이나 코드 리뷰 절차를 영구 변경하지 않는다.

## 확정한 내용

| 항목 | 담당 / 범위 |
|---|---|
| 배포 변경 검토 | B·C: 기존 코드 리뷰 역할 유지. 담당 지정 자체가 PR 승인은 아님 |
| AI 중단·복구 | A: 운영 제어 파일·실행 기록·오프라인 검증을 확인하고 중단/복구 판단 |
| 사용자 데이터 삭제 운영 | A: 별도로 확인된 요청의 사용자 범위·확인 절차·삭제 결과 점검 |
| 기록 | TOML의 confirmed_by=Broogun, confirmed_at=2026-12-03T18:35:00+09:00 |

실제 삭제·배포·유료 API 실행은 이번에 하지 않는다. 담당 확정이 실행 승인을 대신하지 않는다. `release_authorized=false`, 실제 모델 평가 `not_run`, 공개 준비 `not_assessed`를 유지한다.

## 검증과 기록

응용 코드는 바꾸지 않는다. 직전 M6 소스의 전체 회귀 1567 passed·4 skipped·1 deselected와 8종 리허설(15개 검사)·CI 통과 근거는 당시 기록으로 보존한다. 이번에는 담당 설정을 읽는 관련 pytest와 `--require-owners` 인계 검사를 확인하고 그 결과를 아래에 기록한다.

- `uv run --frozen --no-sync pytest tests/test_coach_release.py -q -m "not live"`: **23 passed**, 기존 경고 17개.
- 동일한 응용 소스의 기존 전체 회귀·리허설 근거와 확정 TOML을 `report_coach_checks.py --require-owners`로 대조: 종료 코드 0, `same_code=true`, `owners_confirmed=true`, `handover_ready=true`.
- `release_authorized=false`, 실제 모델 평가 `not_run`, 공개 준비 `not_assessed` 유지. 인계 준비는 로컬 데모의 운영 담당·기술 근거 확인을 뜻한다.
- 전체 Ruff·diff·관련 문서 링크 검사 통과. 전체 회귀와 리허설을 이번에 새로 돌렸다고 기록하지 않는다. 담당 설정과 문서만 변경했고 검증 JSON은 git 제외 `out/`에 둔다.

## 남은 TODO

1. PR 코드 리뷰·통합·main 반영.
2. 모델·예산·고정 기준·동일 출발선 확정 후 실제 모델 평가.
3. 통합 앱의 발표 화면 리허설.

다중 사용자 인증·권한·백업/물리 소거·제공자 보관은 공개 전 별도 과제다. MCP·영속 AI 캐시는 기존 보류 결정을 유지한다.
