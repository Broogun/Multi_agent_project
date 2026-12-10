<div align="center">

# 🎯 모아 — 목표 지향 소비 코치 에이전트

**거래와 매일의 한 줄 코멘트를 보고, 목표 기준으로 매주 짚어 주는 소비 코치**<br>
숫자·상태·검증은 코드가 맡고, LLM은 해석과 문장만 맡습니다.

![Python](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-StateGraph-1C3C3C)
![OpenAI](https://img.shields.io/badge/OpenAI-GPT-412991?logo=openai&logoColor=white)
![uv](https://img.shields.io/badge/uv-managed-DE5FE9)
![Status](https://img.shields.io/badge/status-실험·시연_단계-orange)

</div>

---

## ✨ 한눈에 보기

1. **사용자 흐름**: 계좌 연결·동의 → 질문·확인 → 온보딩 보고서와 목표 확정 → 매일 코멘트 → 주간·월간 피드백 → 제안 수락·보류·거절. 수락·거절과 새 코멘트는 다음 주 맥락이 됩니다.
2. **피드백 한 번의 안쪽 (하네스 4단계)**: 허용된 데이터 구성 → 제한된 판단·도구 실행 → 근거 검증·저장 → 종료·기록·재평가.
3. **판단 구간은 쟁점 분할이 기본입니다.** 앞뒤(사실표·집계·장부·예상·게이트·저장)는 코드라서 같고, 가운데 판단 구간만 싱글·2명·스웜으로 갈아 끼워 같은 조건에서 비교합니다.

## 🏗️ 시스템 아키텍처

<p align="center">
  <img src="docs/architecture/coach-system.png" alt="모아 시스템 아키텍처: 클라이언트·인터페이스·애플리케이션·도메인·인프라·외부 6계층, 프로세스 경계와 신뢰 경계" width="960">
</p>

<sub>그림 원본: [coach-system.svg](docs/architecture/coach-system.svg)</sub>

| 계층 | 구성 | 위치 |
|---|---|---|
| 클라이언트 | 웹 화면(SPA). 평가 하네스의 가상 유저 N1~N5는 HTTP 없이 같은 서비스를 직접 부른다 | `coach/app/static/`, `coach/sim/` |
| 인터페이스 | 표준 라이브러리 HTTP JSON API, 유저별 세션, 허용 도메인 대안 링크 | `coach/app/` |
| 애플리케이션 | `CoachService`가 유스케이스 순서와 트랜잭션 경계를 정한다 | `coach/service.py` |
| 도메인 | 계산 엔진(결정적 숫자) → 판단 구간(LangGraph, LLM) → 검증 게이트(근거·금액·보호 지출) | `engine/`, `brains/` |
| 인프라 | SQLite 저장소(유저별·덧붙이기만), LLM 게이트웨이(동의 필드·PII 가림·예산·기록·중단), 검색 어댑터(T1 공식 API, T2 격리 검색 창) | `store.py`, `gpt.py`, `consent.py`, `security.py`, `ops.py`, `control.py`, `search/` |
| 외부 | OpenAI API, 스마트초이스 Open API. 프로세스 밖으로는 인프라 계층을 거쳐서만 나간다 | - |

## 🔁 파이프라인

### 사용자 흐름 (`coach/service.py`)

| 이벤트 | 하는 일 | LLM |
|---|---|---|
| `connect` | 동의 저장, 계좌·3개월 거래 적재 → 사실표 | - |
| `questions` / `answer` | 고정 질문 → 이유 질문 → 확인 문장 → 목표 질문, 답은 맥락으로 저장 | 질문 보기만 |
| `onboarding` | 보고서(사실 / 잠정 쟁점 / 모르는 것)와 목표안 | ✅ |
| `set_goal` | 유저가 목표안을 확인·수정해 월 목표 생성 | - |
| `add_day` / `comment` | 그날 거래 적재, 코멘트 저장 | **부르지 않음** |
| `weekly` / `monthly` | 아래 주간 순서. 월간은 궤적·달성 정도와 재검토를 더함 | ✅ |
| `react` | 제안 수락·보류·거절 → 쿨다운 | - |

### 주간 피드백 순서

<p align="center">
  <img src="docs/architecture/coach-pipeline.png" alt="주간 피드백 런타임 뷰: 화면·API 서버·CoachService·저장소·엔진·판단 구간·게이트·LLM 게이트웨이·OpenAI 사이의 시퀀스" width="960">
</p>

<sub>그림 원본: [coach-pipeline.svg](docs/architecture/coach-pipeline.svg)</sub>

1. 그 시점까지의 거래와 코멘트를 고정한다
2. 코멘트에 용도·이유를 붙인다
3. **코드**가 지난주까지의 맥락으로 이유별 집계와 새 쟁점 후보를 만든다
4. **코드**가 장부 상태를 갱신하고 이번 달 예상을 계산한다
5. **판단 구간(LLM)** 이 이유 판정·쟁점 채택·종료·제안·메시지를 낸다. 숫자는 쓰지 않고 근거 ID만 고른다
6. **게이트(코드)** 를 통과하면 리포트를 저장한다. 실패하면 한 번 되돌리고, 또 실패하면 안전한 고정 문구로 낸다
7. 이번 주 코멘트에서 나온 맥락을 저장한다 (다음 주부터 쓴다)

자세한 설계: [12 빌드 계획 §3](docs/12-build-plan.md#3-목표-구조)

### 쟁점의 기준

쟁점은 "목표를 위해 같이 지켜볼 지출"입니다. **후보와 숫자는 코드가 만들고**, 채택·종료는 판단 구간이 정합니다. 문턱값은 모두 초기값입니다.

**후보 7가지** (`coach/engine/candidates.py`)

| 묶음 | 쟁점 | 후보가 되는 조건 |
|---|---|---|
| 반복 고정 (구조) | 정기결제 중복 | 같은 용도의 정기결제가 2개 이상 |
| | 정기결제 가격 변경 | 정기결제 금액이 올랐을 때 |
| 반복 변동 (습관) | 습관 지출 | 주 1회 이상 쓰는 용도. 온보딩은 이유를 물었거나 고민으로 말한 것 중 큰 것부터 5개, 운영 중에는 최근 4주 4번 이상인데 이유가 여러 이름으로 나뉜 것 |
| | 지출 급증 | 운영 2주 차부터, 최근 2주 모두 평소의 1.5배 이상이고 주 2만 원 이상 늘었을 때 |
| | 이유 반복 | 4주 안에 같은 용도·같은 이유가 3번 이상 |
| 한 번 나간 돈 (사건) | 새 결제 | 구독·OTT·음악 용도에서 처음 보는 결제 |
| | 큰 지출 | 10만 원 이상인데 코멘트로 이유를 남기지 않은 결제 |

- **쟁점으로 삼지 않는 용도:** 교통·보험·통신·주거·관리비·공과금·의료는 줄이라고 권하지 않습니다.
- **같은 쟁점을 다시 만들지 않습니다.** 유형과 대상이 같은 쟁점이 이미 있으면 후보에서 빠지고, 습관·급증 쟁점이 있는 용도는 그 안의 이유를 따로 떼지 않습니다.
- **결제 한 번에서 나온 후보는 4주 동안 남습니다.** 새 결제, 가격 변경, 큰 지출이 여기에 해당합니다.
- **추세만으로는 후보를 만들지 않습니다.** 온보딩에서 추세로 후보를 만들면 거짓 경보가 44%였기 때문입니다 ([11 §5](docs/11-comment-flow-plan.md)).

**장부 상태** (`coach/engine/ledger.py`): 추가·종료는 판단 구간이, 유지·해결은 코드가 정합니다.

| 상태 | 기준 |
|---|---|
| 유지 · 방향 | 최근 2주 평균이 평소의 75% 이하면 좋아짐, 125% 이상이면 나빠짐 |
| 해결 (습관·급증) | 최근 4주 합이 평소의 65% 이하이면서, 최근 2주가 각각 75% 이하 |
| 해결 (주 1회 미만 용도) | 월간에만, 최근 8주 합이 평소의 절반 이하 |
| 해결 (정기결제) | 예정일이 지나도 결제가 없을 때. 중복은 하나만 남았을 때 |
| 해결 (이유 반복) | 3주 동안 그 이유가 나오지 않을 때 |
| 되살림 | 해결된 쟁점이 2주 연속 평소 이상이면 같은 ID로 '유지'로 돌아옵니다 |

판단 구간은 쟁점마다 이유를 판정합니다. 기준은 진정성이 아니라 "이 설명이 이 지출을 설명하는가"이고, 결과는 인정·인정 안 함·보류 중 하나입니다.

### 판단 구간: 기본 구조는 쟁점 분할 (`coach/brains/dynamic.py`)

판단 구간은 바깥 틀이 네 구조 모두 같고, 가운데 에이전트 구성만 바뀝니다.

```mermaid
%%{init: {"theme": "base", "flowchart": {"wrappingWidth": 360, "nodeSpacing": 40, "rankSpacing": 50}, "themeVariables": {"fontSize": "15px", "primaryColor": "#ffffff", "primaryBorderColor": "#323992", "primaryTextColor": "#1f2d73", "lineColor": "#6b7088", "clusterBkg": "#F4F5FB", "clusterBorder": "#8a8fb8", "edgeLabelBackground": "#ffffff", "tertiaryTextColor": "#333333"}}}%%
flowchart TB
    B[/"Board<br/>사실표 · 집계 · 쟁점 후보 · 장부 · 예상<br/>숫자는 전부 코드"/]:::code
    R["공용 Reader<br/>코멘트 의도 묶기"]:::llm
    X{{"판단 구간 · 교체 가능<br/>싱글 · 2명 · 스웜 · 쟁점 분할"}}:::llm
    G{"게이트<br/>근거 ID · 금액<br/>보호 지출 · 상한"}:::code
    S[("리포트 저장")]:::code
    F["안전한 고정 문구"]:::code
    B --> R --> X
    X -->|"Draft JSON"| G
    G -->|"실패 사유와 함께 1번 되돌림"| X
    G -->|"통과"| S
    G -.->|"또 실패"| F
    classDef code fill:#ffffff,stroke:#323992,stroke-width:2px,color:#1f2d73
    classDef llm fill:#FFF4E0,stroke:#D98E04,stroke-width:2px,color:#5a3b00
```

#### 쟁점 분할 · 케이스 6b · 기본

```mermaid
%%{init: {"theme": "base", "flowchart": {"wrappingWidth": 360, "nodeSpacing": 40, "rankSpacing": 50}, "themeVariables": {"fontSize": "15px", "primaryColor": "#ffffff", "primaryBorderColor": "#323992", "primaryTextColor": "#1f2d73", "lineColor": "#6b7088", "clusterBkg": "#F4F5FB", "clusterBorder": "#8a8fb8", "edgeLabelBackground": "#ffffff", "tertiaryTextColor": "#333333"}}}%%
flowchart TB
    B[/"Board · 코드"/]:::code --> A["Analyst 분석<br/>Q&A · 코멘트 정리 · 판단 대상 선별"]:::llm
    subgraph fan["쟁점마다 하나씩 동시에 · LangGraph Send · 유저 글 원문 차단"]
        direction LR
        J1["Issue Judge 1"]:::llm
        J2["Issue Judge 2"]:::llm
        JN["Issue Judge N"]:::llm
        J1 ~~~ J2 ~~~ JN
    end
    A -->|"쟁점 수만큼 띄움"| fan
    fan -->|"병합"| S["Strategist 전략가<br/>확정 쟁점의 대안 조합 · 원문을 본다"]:::llm
    S <--> T[["T1 compare_plans · 공식 요금제 API<br/>T2 open_search_panel · 격리 검색 창"]]:::tool
    S -->|"제안이 있는 쟁점만"| P["Issue Judge 승인 · 반려<br/>구조화된 제안만 본다"]:::llm
    P --> C["Coach 코치<br/>유저에게 말하는 유일한 창구"]:::llm
    C -.->|"새 근거로 이의 · 1번<br/>그 쟁점 Judge만 재심"| P
    C --> D[/"Draft → 게이트"/]:::code
    classDef code fill:#ffffff,stroke:#323992,stroke-width:2px,color:#1f2d73
    classDef llm fill:#FFF4E0,stroke:#D98E04,stroke-width:2px,color:#5a3b00
    classDef tool fill:#EEF0F3,stroke:#7a8090,stroke-width:2px,color:#333333
```

| 역할 | 하는 일 |
|---|---|
| 분석 | 생활·고민 답과 코멘트를 정리하고 판단할 대상을 고른다 |
| 쟁점 판단자 × N | 쟁점·후보마다 LangGraph `Send`로 하나씩 띄운다. 주간은 변화 있는 쟁점만, 월간은 열린·종료/해결·놓친 지출을 지난 판정 없이 다시 본다 |
| 전략가 | 확정 쟁점에 대한 제안을 만든다. 공식 요금제 비교와 격리 검색 창 링크를 쓴다 |
| 코치 | 승인된 제안과 판정으로 메시지를 쓴다. 새 근거로 이의가 있으면 그 쟁점의 판단자 하나만 다시 본다 |

판단자는 유저 글 원문을 보지 못하고(정보 차단), 전략가는 원문을 봅니다 (`DynamicBrain(strategist_words=True)`, 케이스 6b).

#### 비교군: 같은 자리에 갈아 끼워 같은 조건으로 비교

**싱글 · 케이스 2 · `SingleBrain`**

```mermaid
%%{init: {"theme": "base", "flowchart": {"wrappingWidth": 360, "nodeSpacing": 40, "rankSpacing": 50}, "themeVariables": {"fontSize": "15px", "primaryColor": "#ffffff", "primaryBorderColor": "#323992", "primaryTextColor": "#1f2d73", "lineColor": "#6b7088", "clusterBkg": "#F4F5FB", "clusterBorder": "#8a8fb8", "edgeLabelBackground": "#ffffff", "tertiaryTextColor": "#333333"}}}%%
flowchart TB
    B[/"Board · 코드"/]:::code --> L["LLM 1명<br/>말 읽기 → 판단 → 제안 → 메시지"]:::llm
    T[["계산 도구<br/>comments · transactions · use_detail<br/>issue_history · effect · goal_plan"]]:::tool <--> L
    L <--> W[["검색 도구<br/>T1 공식 API · T2 격리 검색 창"]]:::tool
    L --> D[/"Draft → 게이트"/]:::code
    D -.->|"실패하면 같은 대화에서 고침"| L
    classDef code fill:#ffffff,stroke:#323992,stroke-width:2px,color:#1f2d73
    classDef llm fill:#FFF4E0,stroke:#D98E04,stroke-width:2px,color:#5a3b00
    classDef tool fill:#EEF0F3,stroke:#7a8090,stroke-width:2px,color:#333333
```

**2명 단방향 · 케이스 7 · `DuoBrain`**

```mermaid
%%{init: {"theme": "base", "flowchart": {"wrappingWidth": 360, "nodeSpacing": 40, "rankSpacing": 50}, "themeVariables": {"fontSize": "15px", "primaryColor": "#ffffff", "primaryBorderColor": "#323992", "primaryTextColor": "#1f2d73", "lineColor": "#6b7088", "clusterBkg": "#F4F5FB", "clusterBorder": "#8a8fb8", "edgeLabelBackground": "#ffffff", "tertiaryTextColor": "#333333"}}}%%
flowchart TB
    B[/"Board · 코드"/]:::code --> J
    subgraph blind["정보 차단 · 코멘트 원문을 못 본다"]
        J["Judge 판단<br/>쟁점 채택 · 확정 · 종료 · 이유 판정"]:::llm
    end
    TJ[["transactions · use_detail<br/>issue_history · effect · goal_plan"]]:::tool <--> J
    J -->|"판정 결과 · 단방향<br/>승인 왕복 없음"| C["Coach 코치<br/>제안 · 질문 · 메시지 · 목표안"]:::llm
    U[/"유저 코멘트 원문"/]:::code --> C
    C <--> TC[["comments · issue_history<br/>effect · goal_plan<br/>검색 도구 T1 · T2"]]:::tool
    C --> D[/"Draft → 게이트"/]:::code
    classDef code fill:#ffffff,stroke:#323992,stroke-width:2px,color:#1f2d73
    classDef llm fill:#FFF4E0,stroke:#D98E04,stroke-width:2px,color:#5a3b00
    classDef tool fill:#EEF0F3,stroke:#7a8090,stroke-width:2px,color:#333333
```

**스웜 3명 · 케이스 3 · `MultiBrain`**

```mermaid
%%{init: {"theme": "base", "flowchart": {"wrappingWidth": 360, "nodeSpacing": 70, "rankSpacing": 70}, "themeVariables": {"fontSize": "15px", "primaryColor": "#ffffff", "primaryBorderColor": "#323992", "primaryTextColor": "#1f2d73", "lineColor": "#6b7088", "clusterBkg": "#F4F5FB", "clusterBorder": "#8a8fb8", "edgeLabelBackground": "#ffffff", "tertiaryTextColor": "#333333"}}}%%
flowchart TB
    B[/"Board · 코드"/]:::code -->|"코드가 시작"| U["유저 이해<br/>코멘트를 금액 없이 읽음"]:::llm
    U -->|"다듬은 맥락 · 고친 이유 이름"| J["판단<br/>원문 차단"]:::llm
    J -->|"이유 이름 다시 봐 달라"| U
    J -->|"판정 · 제안 승인 / 반려"| C["코치<br/>유일한 유저 창구"]:::llm
    C -->|"승인 요청 · 새 근거 이의 1번"| J
    C -->|"원문과 다르니 다시 읽어 달라"| U
    U -->|"고칠 것 없음"| C
    C ==>|"respond_to_user"| D[/"메시지 · 질문 → 게이트"/]:::code
    classDef code fill:#ffffff,stroke:#323992,stroke-width:2px,color:#1f2d73
    classDef llm fill:#FFF4E0,stroke:#D98E04,stroke-width:2px,color:#5a3b00
```

다음 차례는 에이전트가 `handoff_to_*` · `respond_to_user` 도구로 고르고, 루프는 LangGraph `StateGraph` + `Command(goto=...)`입니다. 코드는 막기만 합니다: 정보 차단, 승인 안 된 제안, 한도(차례 8번 · 다시 읽기 2번 · 이의 1번).

**네 구조 비교**

| | 싱글 (2) | 2명 (7) | 스웜 (3) | 쟁점 분할 (6b) |
|---|---|---|---|---|
| LLM 역할 | 1 | 판단 · 코치 | 유저 이해 · 판단 · 코치 | 분석 · 판단자 × N · 전략가 · 코치 |
| 다음 차례를 정하는 것 | - | 코드 (고정) | 에이전트 (핸드오프 도구) | 그래프 (고정) + 판단자 수는 쟁점 수만큼 |
| 판단자의 원문 차단 | 없음 | 있음 | 있음 | 있음 |
| 제안 승인 | 없음 | 없음 | 판단이 승인 · 반려 | 쟁점별 판단자가 승인 · 반려 |
| 유저 창구 | LLM 1명 | 코치 | 코치 | 코치 |
| 코드 | `brains/single.py` | `brains/duo.py` | `brains/multi.py` | `brains/dynamic.py` |

- 네 구조 모두 **같은 유저·거래·코멘트·모델·도구·게이트·채점**을 씁니다.
- 멀티 구조의 판단자는 유저 글 원문을 보지 못합니다(정보 차단). 역할마다 보이는 것은 프롬프트가 아니라 **코드로 만들고 테스트**합니다.
- 구조별 비교 방법과 기록: [14 비교 케이스](docs/14-compare-cases.md), [N1~N3 × 2회 비교 리포트](docs/reports/261202-0310-c-four-case-n123-repeat2.md)

### 하네스: 거버넌스 · 보안 · LLMOps

| 관점 | 코드가 막는 것 | 위치 |
|---|---|---|
| 거버넌스 | 동의 범위 밖 필드는 외부 AI로 보내지 않음(기본 거래·가맹점), 철회 뒤 새 호출·저장 중지 · 보호 지출에 감축·해지 권유 금지 · 결정은 유저 | `consent.py`, `brains/gates.py` |
| 보안 | 없는 근거 ID·AI가 직접 쓴 금액 차단 · 조언·상태 문장을 현재 근거로 검증 · 지출 상한 제안을 평소 지출 범위로 제한 · 코멘트는 지시로 따르지 않음 · 전송 복사본에서 개인정보 패턴 가리기(완전한 탐지는 아님) | `brains/gates.py`, `claims.py`, `money.py`, `proposal_limits.py`, `security.py` |
| LLMOps | 호출마다 토큰·도구·시간 기록 · 예산 상한에서 멈춤 · 같은 요청 중복 진행 차단 · 데이터 버전이 바뀌면 지난 결과 무효화 · 기록 되감기로 비용 없이 원인 확인 | `ops.py`, `lifecycle.py`, `provenance.py`, `sim/replay.py` |

진행 기록: [보안·거버넌스·Ops 미션 M0~M6](docs/todo/coach-harness-missions.md), [운영 절차](docs/operations/coach-runbook.md)

## 🧭 원칙

| | 원칙 |
|---|---|
| 🧮 | **숫자는 코드가 만든다.** 금액·절감액·기간은 계산 결과만 LLM이 인용 |
| 🔍 | **검색은 보여주기만.** GPT 웹 검색 결과는 별도 창에 출처와 함께 표시, 에이전트 입력·DB·계산에 넣지 않음 |
| 🏛️ | **계산엔 확인된 가격만.** 유저가 확인한 가격·공공 데이터 |
| 🙋 | **결정은 유저가.** 구매·해지·변경을 자동 실행하지 않음 |
| ⚖️ | **규칙으로 정해지는 판단은 코드.** 줄었나·지켰나·반복 횟수·말투 단계는 코드, 해석이 필요한 것만 LLM |

> ⚠️ 평가는 가상 유저(N1~N5)와 팀이 정한 정답표로 합니다. 실제 사람에게 도움이 되는지, 실서비스 보안(인증·암호화·법 검토)은 아직 범위 밖입니다.

---

## 🚀 시작하기

Python 3.12 이상, Git, [uv](https://docs.astral.sh/uv/)가 필요합니다. GitHub 저장소 초대를 받았다면 먼저 수락합니다.

```powershell
git clone https://github.com/Broogun/Multi_agent_project.git
cd Multi_agent_project
uv sync --group dev
uv run ruff check .
uv run pytest
```

외부 API를 쓰는 작업은 `.env.example`을 `.env`로 복사해 본인의 키를 넣습니다. `.env`는 Git에서 제외되며 키를 코드·문서·커밋에 넣지 않습니다.

### LLM 없이 돌려 보기 (비용 없음)

```powershell
# 화면: 사람이 유저가 된다 (기본 판단기는 확인용, LLM 안 부름)
uv run python -m spending_agent.coach.sim.live --persona N1 --port 9100

# 네 구조가 끝까지 실행되는지만 확인 (가짜 LLM, 점수로 읽지 않음)
uv run python -m spending_agent.coach.sim.evaluate --quick --conditions 2 7 3 6b
```

실제 GPT 실행은 **비용 승인 뒤에만** 합니다. 명령과 예산 옵션은 [14 §3](docs/14-compare-cases.md#3-실행)에 있습니다. 실행 기록은 git에 올리지 않는 `eval/runs/` 아래에 둡니다.

## 👥 역할 분담

| 역할 | 담당 | 주로 보는 곳 |
|---|---|---|
| A 검색·에이전트·하네스 | Broogun | `coach/` 보안·운영(`consent`·`claims`·`ops`·`lifecycle`), `search/` |
| B 데이터·평가·화면 | parky2won | 지표 정의, 공격 입력 테스트, `coach/app/` |
| C 코치 엔진·판단 구간 | KIM-YUNHO | `coach/engine/`, `coach/brains/`, `coach/sim/` |

지금 하는 일은 [현재 상태](docs/00-status.md)에서 각자 갱신합니다. 리뷰어는 `.github/CODEOWNERS`를 따릅니다.

## 🤝 협업 방식

1. [작업 규칙](docs/05-working-agreement.md) → [현재 상태](docs/00-status.md) → 관련 문서와 [TODO](docs/todo/00-todo-list.md)를 읽습니다.
2. 최신 `main`에서 `<github아이디 소문자>/<YYMMDD>-<slug>` 브랜치를 만듭니다.
3. 모듈 사이 형식은 `coach/types.py`(코치)와 [contracts.py](src/spending_agent/contracts.py)(옛 구조)를 따르고, 바꿀 때는 팀원과 합의합니다.
4. 코드 변경에 필요한 테스트를 추가하고 린트·테스트를 실행합니다.
5. `docs/00-status.md`의 자기 줄을 갱신하고, 결정은 `docs/reports/`에 남깁니다.
6. 작업 브랜치를 push하고 PR을 엽니다. PR 템플릿의 테스트·AI 사용·결정 칸을 채웁니다.

```powershell
git switch main
git pull --ff-only origin main
git switch -c parky2won/261207-some-work
```

`main` 직접 push와 force push는 금지합니다.

## 🤖 AI 도구로 작업하기

Codex, Claude Code, Cursor는 [AGENTS.md](AGENTS.md)를 공용 진입점으로 씁니다. 팀 규칙은 `docs/05-working-agreement.md`, 개인 설정은 Git에서 제외된 `AGENTS.local.md` 또는 `CLAUDE.local.md`에 둡니다. AI가 만든 변경도 올리는 사람이 읽고 테스트합니다.

## ✅ 검증

```powershell
uv run ruff check .
uv run pytest
```

CI는 같은 린트를 실행하고 `uv run pytest -m "not live"`로 실제 API 테스트를 제외합니다. 실제 외부 API 테스트는 `@pytest.mark.live`로 표시하고 키를 설정한 환경에서만 따로 실행합니다. 검색 작업은 [검색 사용 원칙](docs/06-search-policy.md)을 먼저 확인합니다.

## 📁 문서와 폴더

| 위치 | 내용 |
|---|---|
| `src/spending_agent/coach/` | **현재 코치**: `service.py` 실행 흐름, `engine/` 계산, `brains/` 판단 구간·게이트, `app/` 화면 서버, `sim/` 가상 유저·채점 |
| `src/spending_agent/search/` | 요금제 비교·GPT 검색 어댑터 (결과는 화면 전용) |
| `src/spending_agent/agent/`, `baseline/`, `demo/` | 옛 데이터(P1~P5)용 구조와 기준선. 비교 기록 재현용으로 남김 |
| `tests/`, `eval/` | 테스트와 평가 설정 (실행 기록 `eval/runs/`는 git 제외) |
| `docs/` | [11 코멘트 흐름](docs/11-comment-flow-plan.md), [12 빌드 계획](docs/12-build-plan.md), [13 페르소나](docs/13-coach-personas.md), [14 비교 케이스](docs/14-compare-cases.md), [의사결정 로그 초안](docs/architecture/decision-log-draft.md) |
| `docs/todo/`, `docs/reports/` | 작업 목록과 결정·완료 기록 |

## 🗄️ 이전 버전

- 첫 기준 아키텍처(Policy-Gated Supervisor + 5개 전문 Worker)는 [초기 설계 문서](docs/architecture/goal_aware_consumption_agent_architecture.md)에 남겨 두었습니다. 지금 코치는 이 설계가 아니라 위 파이프라인을 따릅니다.
- 공공데이터 수집·거래 분석·MCP Tool 코드는 태그 `archive/v0-data-pipeline`에 보존되어 있습니다.
