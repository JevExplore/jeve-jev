<h1 align="center">jeve-jev</h1>

<p align="center">
  <a href="https://github.com/JevExplore/jeve-jev/actions/workflows/ci.yml"><img src="https://github.com/JevExplore/jeve-jev/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI" height="20"></a>
  <a href="https://github.com/JevExplore/jeve-jev/actions/workflows/deploy.yml"><img src="https://github.com/JevExplore/jeve-jev/actions/workflows/deploy.yml/badge.svg?branch=main" alt="Deploy" height="20"></a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python%203.12-3776AB?style=flat&amp;logoColor=white&amp;logo=python" alt="Python 3.12" height="20">
  <img src="https://img.shields.io/badge/FastAPI-009688?style=flat&amp;logoColor=white&amp;logo=fastapi" alt="FastAPI" height="20">
  <img src="https://img.shields.io/badge/Jev%20(System%20One)-1F2937?style=flat&amp;logoColor=white" alt="Jev" height="20">
  <img src="https://img.shields.io/badge/OpenAI%20API-412991?style=flat&amp;logoColor=white" alt="OpenAI API" height="20">
  <br>
  <img src="https://img.shields.io/badge/PostgreSQL%2018-4169E1?style=flat&amp;logoColor=white&amp;logo=postgresql" alt="PostgreSQL 18" height="20">
  <img src="https://img.shields.io/badge/Amazon%20S3-569A31?style=flat&amp;logoColor=white&amp;logo=amazons3" alt="Amazon S3" height="20">
  <img src="https://img.shields.io/badge/Amazon%20EKS-FF9900?style=flat&amp;logoColor=white&amp;logo=amazoneks" alt="Amazon EKS" height="20">
</p>

구성원 프로필에 자유롭게 적은 프로젝트 이력(고객사, 프로젝트명, 기간, 역할, 기술)을 회사 표준 목록(master)의 코드로 바꾸는 정규화 파이프라인입니다. 사전으로 확실한 것만 먼저 확정하고, 나머지는 결정 모델 Jev에 보기를 주고 고르게 합니다. Jev가 0.85 이상으로 고르지 못한 값은 데이터 관리자(User2)의 검토 카드로 넘깁니다.

JevE는 엔티티 정규화 Agent와 관계형 인재 지식 그래프를 결정 모델(Jev) 기반으로 만든 서비스입니다. 이 저장소에서 확정한 참여 이력이 인재 지식 그래프의 원본이 됩니다.

```
고객사 "" + "A통신 18년 고객센터 시스템 재구축" + 20181001 - 20181228   →  P0505, 고객사 C0002 (프로젝트에서 채움)
고객사 "B시스템즈(주)" + "07년 구매 포털 PMO PJT(C케미칼)" + "0년 6개월"  →  P0027, C0019, 날짜 없이 6개월
기술 "WebLogic; JDBC; JSP; C ++; 위험 및 이슈관리"                         →  [S0112, S0049, S0054, S0039, S0005]
V0001-009 "TA" 20040202 - 20040430  +  V0001-010 "PL" 20040501 - 20040531  →  참여 V0001-009 하나 (P0005, TA와 PL)
```

[데이터 관리 흐름](#데이터-관리-흐름) · [정규화](#정규화) · [사람 검토](#사람-검토) · [결과](#결과) · [사전 누적](#사전-누적) · [전체 구성](#전체-구성) · [실행](#실행)

## 데이터 관리 흐름

<p align="center">
  <img src="assets/readme/data-flow.png" alt="User2 데이터 관리 흐름" width="1120">
</p>

API와 워커는 한 Pod의 컨테이너 2개로 뜹니다. 워커는 S3 `n_data/n_raw/`를 30초마다 훑어 ETag가 바뀐 프로필만 읽고, 그 안에서도 이전과 달라진 이력 행만 판정 작업으로 등록합니다. 판정 결과와 검토 카드, 확정 참여는 공용 RDS에 남깁니다.

세 갈래가 모두 확정된 행은 `final.participation`과 `final.person_tech`를 다시 계산하고, 같은 트랜잭션에서 `ops.outbox`에 변경 이벤트를 넣습니다. 그래프 반영 CronJob이 5분마다 이 대기열을 읽어 바뀐 사람만 Neo4j에 반영합니다.

검토 API는 밖에 열지 않습니다. 관리자 화면의 요청은 [jeve-server](https://github.com/JevExplore/jeve-server)가 내부 토큰(`X-Internal-Token`)을 붙여 중계합니다.

### 워커 안의 흐름

```mermaid
flowchart LR
    Raw["S3 원천 프로필 (n_data/n_raw/)"] --> Scan["30초 주기 스캔"]
    Scan --> Reg["접수·행 비교"]
    Reg --> Jobs["원천 버전과 작업 큐 (jev_api)"]
    Jobs --> Normalize["정규화 워커"]
    Refresh["사전 변경 재판정 (RULE_CHANGE)"] --> Normalize
    Normalize --> Engine["jev_loop: 사전, master, Jev"]
    Engine --> Work["판정 결과(work.career)와 검토 카드"]
    MasterRefresh["고객사·기술 마스터 추가 (MASTER_CHANGE)"] --> Work
    Admin["User2 검토 API"] --> Work
    Work -->|세 갈래 확정| Final["final.participation · final.person_tech · ops.outbox"]
    Final -.-> Graph["Neo4j 반영 (jeve-graph-reload, 5분)"]
```

## 정규화

<p align="center">
  <img src="jev_loop/images/pipeline_ndata.svg" alt="정규화 파이프라인" width="1120">
</p>

이력 한 건(`row_id`)을 **고객사→프로젝트, 기술, 역할** 세 갈래로 나눠 병렬로 정규화합니다. 갈래끼리는 서로의 결과를 보지 않습니다.

<div align="center">

| 단계 | 처리 |
|:---:|:---:|
| 공통 파싱 | 기간을 날짜 범위와 개월 수로 나누고 입사 전 이력인지 판단. `-`, `N/A`, `해당없음` 같은 빈칸 표기를 정리 |
| 고객사 → 프로젝트 | 고객사를 사전이나 Jev로 정한 뒤, 참여 기간을 품는 그 고객사 프로젝트에서 고름. 고객사가 비었으면 전체 프로젝트에서 찾고 고객사는 프로젝트를 따름 |
| 기술, 역할 | `, ` `/ ` `;`로 나뉜 조각은 사전에서 바로 확정. 사전에 없는 조각과 붙여 쓴 칸은 Jev에 한 표현씩 반복해서 물음 |
| 참여 묶음 | 세 갈래가 모두 확정된 행만, 같은 사람·같은 프로젝트에서 4일 안에 이어지는 행을 참여 하나로 묶음 |

</div>

자동 확정은 **사전 완전일치이거나 Jev가 고른 보기의 확률이 0.85 이상**일 때뿐입니다. Jev에는 이력 원문과 보기만 보내고, 같은 이력의 다른 칸이나 직무 정보는 User2 화면에서만 보여줍니다.

도메인과 사업 묶음은 정규화 대상이 아닙니다. 고객사와 프로젝트가 정해지면 master에서 따라옵니다.

## 사람 검토

<div align="center">

| 검토 대기 | 수정 요청 |
|:---:|:---:|
| <img src="assets/readme/screen-review.png" alt="검토 대기 화면" width="440"> | <img src="assets/readme/screen-change-request.png" alt="수정 요청 화면" width="440"> |

</div>

검토 카드는 갈래별로 이력 행 하나에 한 장입니다. 카드에는 원천 표기, Jev가 고른 후보와 확률, 확정하지 못한 이유(`LOW_PROB`, `UNSURE`, `NOT_LISTED` 등)가 붙습니다. User2는 승인하거나, 승인하면서 그 표기를 별칭 사전에 등록하거나, 작성자에게 수정을 요청합니다.

<div align="center">

| 바뀐 것 | 다시 판정하는 범위 |
|:---:|:---:|
| 프로필 파일 | 이전과 달라진 이력 행만 |
| 별칭 사전 추가·비활성화 | 그 표기가 걸린 이력 행만 (`ops.refresh_job`, `RULE_CHANGE`) |
| 고객사·기술 마스터 추가 | 그 갈래의 검토 대기 카드만 (`MASTER_CHANGE`) |

</div>

카드와 결정에는 버전을 붙여서, 그사이 원천이 바뀌었거나 다른 관리자가 먼저 처리한 카드에는 409를 돌려줍니다. 처리 내역에는 사람의 결정, 자동 확정, 사전 등록, 마스터 추가가 모두 남습니다.

확정된 사람마다 프로필 3줄 요약도 만듭니다(`final.person_profile`). 주로 해 온 일, 많이 쓴 기술, 최근 3년에 한 일 순서입니다. OpenAI로 만들고, 이름, 사번, 고객사, 프로젝트명은 보내지 않고 집계한 기술·역할·도메인 값만 보내며, 입력이 같으면 다시 부르지 않습니다. `OPENAI_API_KEY`가 없으면 같은 값으로 규칙 요약(`summary_model = rule`)을 만들고, 이미 있는 AI 요약은 덮어쓰지 않습니다. AI 요약에 세 번 실패한 사람(`failed`)과 규칙 요약을 AI 요약으로 바꿀 사람은 `POST /normalization/profile-summaries/backfill?force=true`로 다시 만듭니다.

## 결과

가상 프로필 200명, 이력 4,300행 기준입니다. 행마다 표준 코드 정답을 만들어 두고 대조했습니다.

<div align="center">

| 항목 | 목표 | 결과 |
|:---:|:---:|:---:|
| 기간 해석 | 정답셋과 일치 | 4,300행 모두 일치 |
| 고객사 빈칸 보완 (150행) | 자동 확정 오분류 1% 이하 | 142행 자동 확정, 모두 정답. 8행은 검토 카드 |
| 자동 확정 오분류율 | 1% 이하 | 오확정 1건 (최종 설정) |
| 사람 검토 전환율 | 10% 이하 | 운영 구간 14.0%, 전체 20.3% (미달) |

</div>

검토 전환율은 목표에 못 미쳤습니다. 사전은 운영하면서 쌓이므로, 2023년 이후 이력을 날짜순으로 넣은 운영 구간에서는 비율이 내려갑니다. 연도마다 행이 250~350개라 반복되는 표기 몇 개로도 비율이 크게 흔들립니다.

### 사전 누적

과거 이력으로 초기 사전을 먼저 만들고, 운영하면서 확실한 표기를 계속 등록하는 흐름을 택했습니다. 사전이 쌓일수록 Jev 호출과 User2 검토가 줄어듭니다. 확정 기준은 그대로 0.85입니다.

- **Jev 자동 등록**: Jev가 0.95 이상으로 고른 조각과 고객사 표기
- **User2 사전 추가**: 카드에서 "승인 + 사전 추가"를 누른 표기 (실험에서는 같은 표기에 같은 답을 두 번 고르면 누른 것으로 가정)
- **자주 나온 표기 정리**: 초기 구간에 3번 이상 나오고 한 코드로만 정해지는 표기 (초기 구축 때만)

2022년까지 시작한 3,076행으로 초기 사전을 만든 뒤, 2023년 이후 1,224행을 프로젝트가 끝난 순서로 하나씩 넣었습니다. 아래는 채택한 영어 프롬프트(v2.2, cp4)로 실제 Jev를 부른 결과입니다(2026-11-24).

<div align="center">

| 경우 (운영 1,224행) | Jev 호출 | User2 카드 | 카드 없이 끝난 행 | 틀린 확정 |
|:---:|:---:|:---:|:---:|:---:|
| 팀 사전만 (기준) | 3,468 | 325 | 75.6% | 0 |
| 운영 중 학습만 | 2,798 (−19%) | 213 (−34%) | 83.7% | 0 |
| 초기 사전 고정 | 2,679 (−23%) | 189 (−42%) | 85.2% | 0 |
| **초기 구축 + 운영 중 학습 (채택)** | **2,674 (−23%)** | **180 (−45%)** | **86.0%** | 0 |

</div>

<p align="center">
  <img src="jev_loop/images/growth_en_saved_calls.svg" alt="아낀 Jev 호출 (누적, 영어 프롬프트)" width="1120">
</p>

<div align="center">

| 누적 Jev 호출 | 누적 User2 카드 |
|:---:|:---:|
| <img src="jev_loop/images/growth_en_cumulative_calls.svg" alt="누적 Jev 호출 (영어 프롬프트)" width="440"> | <img src="jev_loop/images/growth_en_cumulative_cards.svg" alt="누적 User2 카드 (영어 프롬프트)" width="440"> |

</div>

사전이 닿는 곳(고객사, 기술·역할 조각)의 호출은 90% 줄었습니다. 전체 감소가 20%대에 머무는 것은, 남은 호출 대부분이 사전을 보지 않는 붙여 쓴 기술 칸 루프와 행마다 한 번 묻는 프로젝트 고르기이기 때문입니다.

### 프롬프트 개선

한국어 프롬프트(v2.1, cp3)에서는 Jev가 정답을 고르고도 확률을 '판단 불가'나 '목록에 없음'으로 나눠 카드가 많이 생겼습니다. 영어로 바꾸면서 프로젝트명 표기 차이(연도 코드, 고객사 약칭, 줄임말)를 알려 주고, 역할 앞의 범위 수식어('운영 PM'의 '운영')는 역할을 바꾸지 않는다고 적었습니다.

<div align="center">

| 전체 4,300행 | Jev 호출 | User2 대기 행 | 카드 | 틀린 확정 | 정답 ID 확정 (기술, 역할) |
|:---:|:---:|:---:|:---:|:---:|:---:|
| 한국어 | 11,543 | 1,587 (36.9%) | 1,815 | 2 | 94.5%, 93.0% |
| **영어 (채택)** | 11,467 | **875 (20.3%)** | **951** | **1** | **95.0%, 96.0%** |

</div>

호출 수는 거의 같고, 카드는 절반 가까이 줄었습니다. 특히 계약 카드가 925장에서 256장으로 가장 많이 줄었습니다. 한국어 프롬프트 때의 사전 누적 그래프와 갈래별 수치는 [PIPELINE.md](PIPELINE.md#사전-누적-초기-구축과-운영-중-등록)에 있습니다.

### 판정기 비교

Jev를 범용 LLM(gpt-6-luna)으로 바꿔도 되는지 같은 4,300행(옆 키 오타 2%)에서 3회씩 돌려 비교했습니다.

<div align="center">

| | 일반 프롬프팅 | Structured Outputs C | Jev |
|:---:|:---:|:---:|:---:|
| 검토 없이 잘못 들어간 오류 (회당) | 81.3건 | 1.3건 | **1.0건** |
| 검토 카드 수 흔들림 | ±12장 | ±65장 | **±5장** |
| 행당 처리 시간 (운영 구간) | 1.21초 | 1.22초 | **0.33초** |

</div>

가장 잘 다듬은 Structured Outputs도 오류는 Jev와 비슷했지만, 돌릴 때마다 카드 수가 크게 흔들리고 3.7배 느렸습니다. 판정기는 Jev로 유지했습니다. 실험 기록은 [jeve-agent `lab-StructuredOutput`](https://github.com/JevExplore/jeve-agent/tree/lab-StructuredOutput)에 있습니다.

갈래별 수치, 기준 확률 0.8과 0.85 비교, 사전 누적 실험은 [PIPELINE.md](PIPELINE.md#결과-n_data)에 있습니다.

## 전체 구성

<p align="center">
  <img src="assets/readme/architecture.png" alt="JevE 전체 기술 아키텍처" width="1120">
</p>

<div align="center">

| 저장소 | 맡은 일 | 기술 |
|:---:|:---:|:---:|
| [jeve-client](https://github.com/JevExplore/jeve-client) | 검색 화면, 관리자 화면, 관계 그래프 | React 19, TypeScript, Vite |
| [jeve-server](https://github.com/JevExplore/jeve-server) | 로그인·권한, 기준 정보, 검색·검토 중계, 질문 기록 | Spring Boot 4.1, Java 21 |
| **jeve-jev** | 프로필 이력 정규화 워커, 검토 API | FastAPI, Python 3.12 |
| [jeve-graphdb](https://github.com/JevExplore/jeve-graphdb) | Neo4j 그래프 적재, 검색 에이전트 | FastAPI, Python 3.11, Neo4j 5.26 |
| [jeve-agent](https://github.com/JevExplore/jeve-agent) | 비교 실험 (Hybrid RAG, Structured Outputs) | FastAPI, pgvector |

</div>

## 실행

Python 3.12 기준입니다. 팀 공용 `n_data`를 저장소 옆에 두거나 `JEVE_DATA_DIR`로 경로를 줍니다.

```bash
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements-api.txt
export JEVE_DATA_DIR="$(cd ../n_data && pwd)"
export JEVE_AS_OF=20261201
export JEVE_API_MODE=demo
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

다른 터미널에서 같은 환경변수로 `python -m app.workers`를 띄웁니다. `demo` 모드는 Jev 대신 판단 불가를 돌려주므로 사전, DB, 검토 흐름만 확인할 수 있습니다. 실제 판정은 `JEVE_API_MODE=live`와 Jev 키가 필요합니다. 로컬 DB 기본값은 `127.0.0.1:5432`이니 다른 DB를 쓰려면 `JEVE_DATABASE_URL`을 꼭 지정합니다.

```bash
python -m pip install -r requirements-dev.txt
ruff check .
python -m unittest discover -s tests   # Jev 호출 없음
```

PR마다, 그리고 `main`에 머지된 뒤에 CI가 ruff로 검사하고, 빈 PostgreSQL 18에 테스트 스키마를 올려 전체 테스트를 돌립니다. 배포는 EKS에 올린 뒤 롤아웃이 실패하면 이전 버전으로 되돌립니다. 프로젝트 기간에는 `main`에 머지될 때마다 돌았고, 지금은 수동 실행만 남겨 뒀습니다.

<div align="center">

| 위치 | 내용 |
|:---:|:---:|
| `app/` | FastAPI 서버, 워커, S3 스캔, 검토, RDS 동기화 |
| `jev_loop/` | 정규화 엔진 (파싱, 고객사→프로젝트, 기술·역할, 참여 묶음, 실험) |
| `normalizer/` | 이전 skeleton 파이프라인 |
| `k8s/` | API와 워커 Deployment, Service, ConfigMap |
| [`PIPELINE.md`](PIPELINE.md) | API 목록, 갈래별 흐름, 이유 코드, 결과 수치, 실험 기록 |
| [`DESIGN.md`](DESIGN.md) | 데이터 규칙, 정답 형식, Jev 제약, 백엔드 통합 설계 |

</div>

## 팀

<div align="center">

| 이름 | 역할 | 담당 |
|:---:|:---:|:---:|
| 김영환 | PM, AI/Data | 작업 조율, 가상 데이터 생성, 정규화 파이프라인 |
| 문준석 | TL, Infra | 시스템 아키텍처 설계, 클라우드 인프라 구성 |
| 박세현 | AI/Data, BE | 인재 검색 파이프라인 설계와 구현 |
| 손기훈 | FE, BE, Data | 프로젝트 기반 설계, 정규화, 화면 구상과 설계 |
| 황윤희 | AI/Data, BE | Neo4j 모델링과 적재, 그래프 탐색 기반 질의 처리 |

</div>

2026.11.02 ~ 2026.12.18
