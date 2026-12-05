# JevE 정규화 파이프라인

구성원 프로필의 자유기술 프로젝트 이력(고객사, 프로젝트명, 기간, 역할, 기술)을 회사 표준 목록(master)의 코드로 바꾸고, 같은 계약을 여러 줄로 적은 이력을 참여 하나로 묶는다.
결과는 인재 지식 그래프에 적재된다. 과제 6 「엔티티 정규화 Agent와 관계형 인재 지식 그래프 (결정 모델 Jev 기반)」의 정규화 부분이다.

```
고객사 "" + "SKB 18년 고객센터 시스템 재구축" + 20181001 - 20181228   →  P0505, 고객사 C0002 (프로젝트에서 채움)
고객사 "에스케이씨앤씨(주)" + "07년 구매 포털 PMO PJT(SK케미칼)" + "0년 6개월"  →  P0027, C0019, 날짜 없이 6개월
기술 "WebLogic; JDBC; JSP; C ++; 위험 및 이슈관리"                         →  [S0112, S0049, S0054, S0039, S0005]
V0001-009 "TA" 20040202 - 20040430  +  V0001-010 "PL" 20040501 - 20040531  →  참여 V0001-009 하나 (P0005, TA와 PL)
```

- 이력 한 건(`row_id`)을 **고객사→프로젝트, 기술, 역할** 세 갈래로 나눠 병렬로 정규화한다. 갈래끼리는 서로의 결과를 보지 않는다
- 구분 규칙을 미리 안다는 전제를 두지 않는다. 사전으로 **확실한 것만** 확정하고, 나머지는 판정 모델 **Jev**의 Choice 질문으로 정한다
- 자동 확정은 **사전 완전일치 또는 Jev 확률 0.85 이상**(팀 기준)뿐이다. 나머지는 후보, 확률, 이력 맥락을 붙여 데이터 관리자(User2)에게 넘긴다
- 세 갈래가 모두 확정된 행만 **사람 단위 참여**로 묶어 그래프에 올린다. User2를 기다리는 행은 판정 테이블에만 남는다

## FastAPI 백엔드

FastAPI 백엔드(`app/`, `main` 브랜치)는 기존 `jev_loop`를 API와 백그라운드 워커로 연결한다. S3 원천 프로필(`n_data/n_raw/`)의 변경된 이력만 정규화하고, 확정된 참여(`final.participation`)·인물 기술 숙련도(`final.person_tech`)·GraphDB 전달 이벤트(`ops.outbox`)를 공용 RDS(PostgreSQL)에 기록한다(작업 큐·검토 카드는 `jev_api` 스키마, 정식 데이터·대기열은 `identity`/`source`/`work`/`final`/`ops` 스키마). 발표 구조와 운영 연동 순서는 [백엔드 통합 설계](DESIGN.md#fastapi-백엔드-통합-설계)에 있다.

```mermaid
flowchart LR
    Raw["S3 원천 프로필 (n_data/n_raw/)"] --> Scan["30초 주기 스캔 / POST /normalization/s3/scan"]
    Local["개발용 PUT"] --> Reg["접수·행 비교 (app/services/normalization.py)"]
    Scan --> Reg
    Reg --> Jobs["RDB 원천 버전과 작업 큐 (jev_api)"]
    Jobs --> Normalize["정규화 워커 (app/workers.py)"]
    Refresh["사전 변경 재판정 (ops.refresh_job)"] --> Normalize
    MasterRefresh["고객사, 기술 마스터 추가 시 그 갈래 User2 대기 재판정 (MASTER_CHANGE)"] --> Work
    Normalize --> Engine["jev_loop 사전, Master, Jev"]
    Engine --> Work["RDB 판정(work.career)과 검토 카드"]
    Admin["User2 검토 API"] --> Work
    Work -->|세 갈래 확정| Final["final.participation · final.person_tech · ops.outbox"]
    Final -.-> Graph["별도 GraphDB 적재 (jeve-graphdb#31)"]
```

### 파일 구조

| 위치 | 역할 |
|---|---|
| `app/main.py`, `app/routers/`, `app/schemas.py` | FastAPI 서버, `/health`·`/ready`, 접수·S3 스캔·조회, User2 검토, 입력 JSON 검증 |
| `app/s3_source.py`, `app/services/normalization.py` | S3 `n_data/n_raw/` ETag 비교 스캔·단건 프로필 접수, `row_id`별 변경 감지 및 작업 등록 |
| `app/workers.py`, `app/rds_resources.py`, `jev_loop/` | 공용 RDS 마스터·사전 로드, S3 주기 스캔, `ops.refresh_job` 소비, 원천 행 정규화 및 heartbeat 갱신 |
| `app/services/refresh.py` | 별칭 사전 추가·비활성화 시 생성된 `ops.refresh_job(RULE_CHANGE)`을 소비해 영향 행 재판정 큐 등록 |
| `app/services/master_refresh.py` | 고객사, 기술 마스터 추가(`master.change_log`)마다 `ops.refresh_job(MASTER_CHANGE)`을 만들고 그 갈래의 User2 대기만 다시 판정 (#80) |
| `app/services/reviews.py` | User2의 승인과 수정 요청, 버전 충돌 검사, 결정 이력, 검토·처리 내역 필터 조회 |
| `app/db.py`, `app/services/publication.py`, `app/services/rds_sync.py` | 원천·판정 보존, 확정 참여(`final.participation`)·기술 숙련도(`final.person_tech`)·`ops.outbox` 동시 반영 |

### 로컬에서 시작

Python 3.12를 기준으로 사용한다(`Dockerfile`·CI와 동일). 팀 공용 `n_data`를 저장소와 같은 상위 폴더에 두거나 `JEVE_DATA_DIR`에 경로를 직접 지정한다.

```bash
git clone https://github.com/JevExplore/jeve-jev.git
cd jeve-jev
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-api.txt
export JEVE_DATA_DIR="$(cd ../n_data && pwd)"
export JEVE_AS_OF=20261201
export JEVE_API_MODE=demo
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

다른 터미널에서도 같은 가상환경과 환경변수를 설정하고 `python -m app.workers`를 실행한다. 데모 모드에서는 Jev 질문에 판단 불가를 반환하므로 사전, RDB, 검토 흐름을 확인할 수 있다. 실제 Jev로 판정할 때는 API와 워커를 `JEVE_API_MODE=live`로 실행한다. API에는 Spring과 같은 `INTERNAL_API_TOKEN`을 설정하고, 워커에는 Jev 키를 설정한다. 워커의 기본 프롬프트는 브랜치 2와 같은 `v2.2-en / cp4`다. 이전 한국어 판을 비교할 때는 워커에 `--lang ko`를 준다. DB 연결은 `JEVE_DATABASE_URL`, `DATABASE_URL`, 또는 `SPRING_DATASOURCE_URL`(`jdbc:` 자동 제거) + `PGUSER`/`PGPASSWORD`/`PGSSLMODE`로 지정하며, 로컬 개발 기본값은 `postgresql://jeve:jeve@127.0.0.1:5432/jeve`다(`live` 모드에서는 DB 환경변수가 없으면 즉시 실패하며, API 서버는 `INTERNAL_API_TOKEN`도 필수다).

```bash
curl -X PUT http://127.0.0.1:8000/normalization/profiles/V0001 \
  -H 'Content-Type: application/json' \
  --data-binary "@$JEVE_DATA_DIR/n_raw/V0001.json"
```

### API와 워커가 하는 일

| 요청 | 설명 |
|---|---|
| `GET /docs` | API와 요청 형식을 확인하고 로컬에서 테스트 |
| `GET /health`, `GET /ready` | 프로세스 생존 확인(`/health`, 인증 예외)과 DB `SELECT 1` 준비 확인(`/ready`, readinessProbe) |
| `POST /normalization/s3/scan` | S3 `n_data/n_raw/` 수동 즉시 스캔 트리거(ETag 비교로 신규·변경 파일만 접수, 5MB 초과 파일 건너뜀) |
| `PUT /normalization/profiles/{person_id}` | 전체 프로필 접수. `202`와 작업 ID, `profile_revision`을 즉시 반환. 기존 행은 ID를 유지하고 새 행은 미사용 ID를 붙임. 빠진 행은 삭제로 처리하므로 항상 전체 배열을 보냄. `If-Match`에 마지막으로 받은 `profile_revision`(처음이면 `0`)을 넣으면 그사이 다른 저장이 있을 때 `412` (늦게 다시 온 예전 요청이 새 이력을 지우지 않게) |
| `GET /normalization/jobs/{job_id}` | 처리 상태 확인. `POST /normalization/jobs/{job_id}/retry`는 실패한 최신 행만 다시 큐에 등록 |
| `GET /normalization/rows/{row_id}` | 최신 원천 버전의 판정과 승인 상태 확인. 작업이 `completed`여도 User2 검토 상태일 수 있음 |
| `GET /reviews`, `POST /reviews` | 열린 카드 조회(`branch`·`confidence` 필터 지원, 응답 헤더 `X-Total-Count` 포함). 이미 자동 확정된 입력도 `row_id`, `source_revision`, `branch`를 보내면 정정용 카드 생성. 목록은 `cursor`로 이어 읽음(`X-Next-Cursor`) |
| `POST /reviews/{task_id}/decision` | 현재 `decision_revision`에 승인 또는 수정 요청 기록. 이전 원천이나 이미 변경된 카드에는 `409`. **승인 + 사전 추가**는 `register_alias: true`(걸린 표기가 여럿이면 `aliases: [{text, item_id}]`) |
| `GET /normalization/dictionary` | 운영 중 사전에 더하거나 막은 표기 (출처 `jev` 또는 `user2`, 상태 `active` 또는 `blocked`). `include_base=true`면 시작 사전 표기도 출처 `baseline`으로 같이 |
| `GET /dashboard/summary` | 관리자 홈 요약: 행 수(`rows`: 전체, 처리 중, 자동 확정, 검토 완료, 검토 대기), 칸 수(`cells`: 행 × 갈래 3칸 기준의 전체, 처리 중, 자동 확정, 검토 완료, 열린 카드 `pending`, 수정 요청 카드 `held`. `pending`은 `GET /reviews`의 `X-Total-Count`(열린 카드)와 같다. `rows.pending`은 열린 카드나 수정 요청 카드가 하나라도 있는 행 수라서 `cells.pending`과 대소가 정해져 있지 않다), 갈래별 대기 `pending_by_branch`(열린 카드와 수정 요청 카드를 합친 카드 수. 수정 요청이 없을 때만 `cells.pending`과 합이 같다), 확신도 구간(high 0.7 이상, medium 0.5~0.7, low), 가장 오래 기다린 일수, 최근 7일 승인 수(KST), 반복해서 걸린 표기 상위 `top`개 |
| `GET /changes?limit=&before=` | 처리 내역 최신 순: User2 결정(`review`), 자동 확정(`auto`), 사전 등록과 막음(`dictionary`), 관리자 마스터 추가(`master`, `master.change_log`의 applied create). `source`·`action`·`actor`(복수 지정 시 OR), `since`(시간대 생략 시 KST), `q`·`q_actor` 필터 지원. 다음 페이지는 응답 `next_before`를 `before`로 |
| `GET /normalization/people/{person_id}/participations` | 확정 참여와 구간 조회. 수정본이 대기 중인 동안 마지막 확정본 유지 |
| `GET /normalization/outbox/batches?after=0` | 기존 소비자 호환용 배치 조회(`jev_api.outbox`). 공용 RDS의 GraphDB 전달 대기열은 `ops.outbox`다. |
| `GET /normalization/rows/{row_id}/evidence/{source_revision}` | GraphDB가 가리킨 승인 구간의 원천 버전 조회 |

### 2022년 경계로 증분 적재를 검증할 때

팀의 [사전 누적 실험](#사전-누적-초기-구축과-운영-중-등록)은 **시작 연도**로 데이터를 나눈다. 2022년까지 시작한 이력과 개월 수만 적힌 이력은 초기 3,076행에 포함한다. 2023년 이후 시작한 1,224행은 종료일, 시작일, `row_id` 순으로 한 건씩 추가한다.

FastAPI에서 같은 순서를 재현할 때는 처음에 사람별 초기 이력만 모아 접수하고, 다음 단계에서 각 사람의 **이미 접수된 이력을 포함한** 프로필에 새 행 한 건을 추가해 재접수한다. 새 행만 담으면 생략된 기존 행은 삭제로 처리된다. 저장된 영어 Jev 판정을 재생해 순서와 저장 동작을 검증했다. 4,300행이 모두 처리됐고 각 증분 접수는 작업 하나만 추가했다. 검토 대기 수는 초기 704행에서 누적 875행으로 늘었다.

- 실험 CLI는 `python -m jev_loop.growth --cutoff 2022 --as-of 20261201 --lang en`이다. 이 명령은 실제 Jev를 호출하고, `after/gold/`는 실험의 User2 응답 모사와 채점에서만 쓴다.
- FastAPI는 열린 카드에서 원문과 후보를 보고 마스터 코드를 선택하거나 작성자에게 수정을 요청한다. 승인하면 해당 이력의 판정과 참여만 갱신한다. 별칭 학습 실험에서 쓰는 정답과 등록 로그는 FastAPI의 입력으로 사용하지 않는다.
- **사전은 채택 파이프라인대로 쌓인다.** 워커는 공용 RDS `dictionary.rule_version`(초기 `baseline` + 운영 등록)을 읽어 판정한다.
  - Jev가 조각(개수 "하나")이나 고객사 표기를 **0.95 이상**으로 고르면 워커가 바로 등록한다 (`origin = jev`)
  - User2가 카드에서 **승인 + 사전 추가**를 누른 표기만 등록한다 (`origin = user2`). 그냥 승인은 그 행만 확정한다. 같은 답 두 번 자동 등록은 하지 않는다
  - 표기 하나는 코드 하나. Jev 등록이 다른 코드와 부딪히면 그 표기를 막고(`blocked`), User2 등록이 부딪히거나 막힌 표기면 `409`로 알려 주고 아무것도 바꾸지 않는다
  - 시작 사전에 있는 표기, 팀이 정할 수 없는 표기(`팀장`, `Architect`, `사업관리`, `품질관리`, `이슈관리`), 프로젝트명은 등록하지 않는다
  - 관리자가 별칭 사전 화면에서 규칙을 추가·비활성화하면 `jeve-server`가 `ops.refresh_job(RULE_CHANGE)`을 적재하고, 워커(`app/services/refresh.py`)가 영향 받는 활성 원천 행을 재판정 큐에 자동 등록한다
- **새 마스터는 워커가 다시 읽는다 (#76).** 관리자가 화면에서 마스터를 추가하면 `jeve-server`가 `master.change_log`에 `applied`로 남긴다. 워커는 10초(`JEVE_MASTER_CHECK_SECONDS`)마다 `change_log`와 마스터 테이블 행 수를 보고, 바뀌었으면 마스터를 다시 읽는다. 이미 검토로 간 행은 아래 고객사, 기술 마스터 추가 때만 다시 판정한다(카드 답변 API는 요청마다 마스터를 새로 읽어서 기존 카드에서도 새 마스터 코드를 받는다. 검토 화면은 '목록에 없음'에서 `GET /admin/masters`로 전체 마스터를 검색해 고른다)
- **고객사, 기술 마스터가 추가되면 그 갈래의 User2 대기를 다시 판정한다 (#80).** 예를 들어 마스터에 없던 입사 전 직장 A가 적힌 User2 대기 6건은 A를 고객사 마스터에 추가하면 User2가 누르지 않아도 닫힌다. 이미 확정된 행(자동 확정, User2 승인)은 건드리지 않는다.
  - 워커가 `master.change_log`(applied, create, `client` 또는 `tech`)마다 `ops.refresh_job(MASTER_CHANGE)`을 하나 만들고, 같은 종류의 밀린 작업을 묶어 User2 대기를 한 번만 돈다
  - 새 행 판정 사이에 20건씩 끼워서 돈다(S3 스캔과 새 행 판정이 밀리지 않게). 같은 종류는 워커 하나만 돈다
  - 고객사는 `client_project`, 기술은 `tech` 갈래만 새 마스터로 다시 판정한다. 행 revision, 다른 갈래, 확정된 칸은 그대로 둔다
  - 확정되면 카드를 닫고 처리 내역에 `master_refresh`(처리자 `jev`)로 남긴다. Jev가 0.95 이상으로 고른 표기는 새 행과 같이 사전에 넣는다. 여전히 애매하면 카드를 건드리지 않는다(User2가 보던 카드가 바뀌지 않게)
  - 이미 확정돼 있던 코드(기술 칸의 다른 기술, 고객사만 정해진 카드의 고객사)가 다시 판정에서 바뀌면 카드를 그대로 둔다
  - 판정에서 검토 항목이 나온 카드만 대상이다. 관리자가 자동 확정된 칸을 확인하려고 연 카드는 건드리지 않는다
  - 카드 한 장이 오류가 나도 나머지를 끝까지 돌고, 다 돈 뒤 작업을 재시도로 돌린다 (최대 3번)
  - 카드 답변과 같은 사람 단위 잠금을 잡고 쓰며, 다시 판정하는 사이 User2가 먼저 답했거나 수정 요청이 걸린 카드는 건너뛴다
  - 워커가 마스터를 읽은 뒤 고객사나 기술이 추가되면, 그 사이 판정한 행이 고객사나 기술로 User2 대기에 갈 때 저장하지 않고 새 마스터로 다시 판정한다 (다시 판정이 그 행을 못 보고 끝나는 것을 막음)
  - 처리 내역에서 카드로 확정된 칸(User2 승인, 마스터 추가 재판정)은 자동 확정으로 한 번 더 세지 않는다
  - 데모(dry-run) 워커는 하지 않는다. 프로젝트, 역할 마스터 추가는 대상이 아니다
- 워커는 참여 기간을 품는 계약이 없으면 그 고객사 전체 계약으로 넓혀 묻는다(채택 파이프라인과 같음). `--strict-period`를 주면 넓히지 않고 `PROJECT_PERIOD_CONFLICT` 카드로 보낸다

### S3 연동 및 운영 기준 (EKS `p2-3`)

SKALA 클러스터 제약으로 SQS를 쓰지 않고, 워커(`jeve-jev-worker`)가 S3 원천 접두사를 주기 스캔하는 방식으로 운영한다(`k8s/deployment.yaml`).

- **S3 주기 스캔 (`#63`, `#65`)**: `JEVE_S3_SCAN_ENABLED=true`, `JEVE_S3_SCAN_PREFIX=n_data/n_raw/`, `JEVE_S3_SCAN_INTERVAL_SECONDS=30`. 각 파일의 ETag를 `jev_api.profiles.source_version`과 비교해 신규·변경 파일만 접수하며, 5MB 초과 파일은 건너뛴다. 즉시 실행이 필요하면 `POST /normalization/s3/scan`을 호출한다. S3에서 프로필 파일 전체를 삭제해도 스캔은 이를 감지하지 않는다. 개별 이력을 삭제하려면 해당 이력을 뺀 프로필 JSON을 다시 업로드한다.
- **기준일 고정 (`#65`)**: API·워커 모두 `JEVE_AS_OF=20261201`로 고정해 참여 중/예정 종료 판정 기준을 데이터 기준일과 일치시킨다.
- **내부 호출 토큰 (`#67`)**: API 서버(`app/main.py`)는 `JEVE_API_MODE=live`(기본값)에서 `INTERNAL_API_TOKEN`이 비어 있으면 기동을 거부한다(fail-fast). `/health`·`/ready` 외 모든 엔드포인트는 `X-Internal-Token`이 일치해야 하며, 다르면 `401`이다. 로컬 `demo` 모드에서만 토큰 없이 실행할 수 있다(워커는 토큰 대신 Jev 키를 사용한다).
- **공용 RDS 동기화 (`#56`, `#59`, `#61`)**: `JEVE_SYNC_FINAL_RDS=true` 상태로 운영한다. 세 갈래가 확정되면 `final.participation`, `final.participation_segment`, `final.person_tech`(`HAS_SKILL` 숙련도)를 재계산하고 `ops.outbox`에 `UPSERT`/`DELETE` 이벤트를 같은 트랜잭션으로 적재한다. `jev_api.outbox`(`/normalization/outbox*`)는 구 호환용이며, `jeve-graphdb#31` 소비자가 `ops.outbox`로 전환된 뒤 제거한다.
- **보안·상태 점검 (`#67`, `#68`)**: API·워커 모두 non-root UID `10001`(`HOME=/tmp`)과 k8s `securityContext`(`runAsNonRoot`, `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`, `seccompProfile: RuntimeDefault`)로 실행한다. 워커는 매 루프 `/tmp/jeve-worker-heartbeat`를 갱신해 `livenessProbe`로 멈춤을 감지한다.

### 테스트 및 PR CI

PR마다 `.github/workflows/ci.yml`이 격리된 PostgreSQL 18 서비스 컨테이너에 `tests/schema/rds_test_schema.sql`을 적용하고 전체 단위·통합 테스트를 실행한다.

> **주의**: PostgreSQL 통합 테스트는 `jev_api.*` 테이블을 `TRUNCATE`하고 `dictionary.rule_version`에서 `baseline`이 아닌 규칙을 삭제한다. 공용·개발 DB나 기존 로컬 DB의 오삭제를 막기 위해 `tests/schema/rds_test_schema.sql`은 **비어 있는 `jeve_test` DB**에서만 단일 트랜잭션으로 적용되며, 통합 테스트 역시 `JEVE_TEST_DATABASE_URL`이 `jeve_test` DB와 표식 테이블(`jeve_test.fixture_ready`)을 가리킬 때만 실행된다. 로컬 실행 시에는 아래와 같이 **테스트 전용 일회용 컨테이너**를 사용한다.

```bash
python -m pip install -r requirements-api.txt 'httpx>=0.27,<1'
(
  set -e
  test_pg=$(docker run --rm -d -p 127.0.0.1::5432 \
    -e POSTGRES_USER=jeve -e POSTGRES_PASSWORD=jeve \
    -e POSTGRES_DB=jeve_test postgres:18)
  trap 'docker stop "$test_pg" >/dev/null' EXIT

  export JEVE_TEST_DATABASE_URL="postgresql://jeve:jeve@$(docker port "$test_pg" 5432/tcp)/jeve_test?sslmode=disable"
  export JEVE_AS_OF=20261201

  for _ in $(seq 1 30); do
    docker exec "$test_pg" pg_isready -h 127.0.0.1 -U jeve -d jeve_test >/dev/null && break
    sleep 1
  done

  psql -X --single-transaction "$JEVE_TEST_DATABASE_URL" -v ON_ERROR_STOP=1 -f tests/schema/rds_test_schema.sql
  python - <<'PY'
import unittest
from tests.test_fastapi_flow import PG_READY

if not PG_READY:
    raise SystemExit("PostgreSQL 통합 테스트 준비 실패")

suite = unittest.defaultTestLoader.discover("tests", top_level_dir=".")
result = unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(0 if result.wasSuccessful() else 1)
PY
)
```

## 데이터

| 데이터 | 규모 | 쓰임 |
|---|---|---|
| **n_data** (지금 기준) | 200명, 원천 4,300행, 참여 3,782건, 계약 1,064건 | 고객사 빈칸 150행, 기간이 개월 수뿐인 행 258행, 기준일(2026-12-01) 뒤 예정 종료 180건, 같은 계약을 이어서 여러 줄로 적은 참여 487건(518행 추가), 계약 주체 `SK(주)` 기입 약 10%. 표기는 사람마다 한 가지(습관)로 고정 |
| skeleton (이전) | 200명, 원천 3,700행 (한 행 = 한 참여) | 빈칸, 개월 수, 분할 없음. 결과 기록은 [`Feat/1-jevLoopPipeline`](https://github.com/JevExplore/jeve-jev/tree/Feat/1-jevLoopPipeline) README |

n_data 폴더: `n_raw/`(원천, `row_id`는 과거순 001부터), `n_master/`, `dictionary/`(팀 사전 0.3.1), `after/gold/`(채점과 실험용), `n_nor/`(User2 확인까지 끝난 기대 출력). 정규화 실행과 FastAPI는 정답을 입력으로 읽지 않는다.

## 전체 흐름

![n_data 정규화 파이프라인](jev_loop/images/pipeline_ndata.svg)

### 0. 공통 파싱 (코드)

| 대상 | 처리 |
|---|---|
| 기간 | **날짜 범위**(`20250901 - 20260225`)는 시작일, 종료일로 나눈다. 종료일이 기준일(`--as-of`, `JEVE_AS_OF`, 없으면 오늘) 뒤면 `period_end_type: planned`. **개월 수**(`1년 2개월`)는 `duration_months`로 두고 날짜는 비운다 |
| 입사 전 | 날짜가 있으면 시작일 < 입사일. 개월 수뿐이면 프로젝트를 찾은 뒤 정한다(사내 프로젝트 마스터에서 찾으면 입사 후) |
| 빈칸 | `""`, `-`, `없음`, `N/A`, `해당없음`, `해당사항 없음` |
| 깨진 글자 | 기술, 역할 칸의 HTML 문자 참조를 판정 전에 푼다 (`C&#35` → `C#`) |

도메인과 프로그램은 정규화 대상이 아니다. 고객사와 프로젝트가 정해지면 master에서 따라온다.

### ① 고객사 → 프로젝트

고객사는 이력 한 건에 하나이고, 프로젝트는 master 프로젝트와 맞춘다. SK AX 프로젝트는 수주 때부터 master에 있다고 본다.

| 경우 (n_data 행) | 처리 | 결과 |
|---|---|---|
| 고객사 있음 (4,150) | 사전 완전일치면 확정. 아니면 Jev Choice (master 고객사 + 목록에 없음, 판단 불가) | 0.85 이상 확정. 목록에 없음 + 입사 전이면 **새 고객사로 등록 대기**. 그 밖은 User2이고, 고객사가 정해지기 전에는 프로젝트를 찾지 않는다 |
| 고객사 빈칸 (150) | 고객사를 건너뛰고 **모든 고객사**의 프로젝트에서 찾는다 (보기 설명에 고객사 이름) | 찾으면 고객사는 프로젝트의 것. 못 찾으면 `CLIENT_BLANK` |
| 입사 전 (62) | 고객사만 정한다 | 도메인은 고객사의 것 |
| 프로젝트 ① | Jev Choice. 날짜가 있으면 참여 기간을 품는 프로젝트만, **개월 수뿐이면 계약 길이가 그 이상인 것만**, 맞는 것이 없으면 그 고객사 전체. state에 프로젝트명, 고객사, 기간, 주요성과 | 0.85 이상 확정, 낮거나 판단 불가면 User2. 개월 수 행은 `DURATION_ONLY` |
| 프로젝트 ② | ①에서 목록에 없음이면 **SK(주)** 프로젝트로 한 번 더 (계약 주체) | 나오면 고객사를 SK(주)로 바꾸고 프로젝트 확정. 없으면 User2 |
| 도메인, 프로그램 | 확정 프로젝트의 도메인과 사업 묶음 (프로젝트가 없으면 고객사의 도메인) | |

### ②, ③ 기술, 역할 (같은 흐름, master와 사전만 다름)

| 단계 | 조건 | 처리 | Jev 호출 |
|---|---|---|---|
| 빈칸 | 위 빈칸 표기 | 끝, `[]` (카드 없음) | 0 |
| 칸 전체 사전 | 칸 전체가 사전 표기 (`단위업무 분석/설계자`) | 자르지 않고 확정 | 0 |
| 조각 | 구분자가 `, `, `/ `, `;`(띄어쓰기 관계없음)뿐 | 조각마다 사전 완전일치면 확정. 붙은 `/`는 이름일 수 있어 자르지 않는다 (`UI/UX`, `CI/CD`) | 0 |
| J1 조각 Choice | 사전에 없는 조각 | 보기 고르기 + 개수 질문. 개수가 "여러 개"면 그 조각만 루프로 | 조각당 1 |
| J2 처음 모드 | 붙은 `/` `,`, 줄바꿈이 있는 칸 | 원문 전체에서 남은 표현 중 맨 앞 하나 | 회차당 1 |
| J3 막힌 뒤 모드 | J2가 판단 불가나 목록에 없음으로 막힘 | 확실한 것 중 맨 앞, 애매한 표현은 건너뜀 | 회차당 1 |

- 보기를 고르면 확률과 관계없이 그 이름을 state에 넣고 보기에서 뺀다. J2와 J3 합쳐 최대 10회차다
- n_data 기술 칸은 조각 경로 73%, 루프 27%(대부분 붙은 `/`), 역할 칸은 조각 99%다

### ④ 행 승인과 참여 묶음 (코드)

| 단계 | 처리 |
|---|---|
| 행 승인 | 세 갈래 모두 검토 항목이 없는 행(자동 확정 또는 User2 승인)만 |
| 묶음 | 같은 사람, 같은 `project_id`, 묶음의 가장 늦은 종료일과 다음 시작일 간격 4일 이하(겹쳐도 됨)면 참여 하나. `participation_id`는 묶음에서 가장 이른 `row_id`, 원천 행은 `segments`로 남긴다. 역할과 기술은 구간 합집합 |
| 묶지 않음 | 입사 전 행(프로젝트 없음), 개월 수만 적힌 행(날짜 없음)은 각각 참여 하나 |
| 다시 계산 | 승인이나 정정이 생기면 그 사람의 승인 행만 다시 묶는다. 처리 순서와 관계없이 결과가 같다 |

출력은 행 단위 판정(`*_rows.jsonl`, User2 카드 포함)과 참여 단위 결과(`*_participations.jsonl`, `n_nor`와 같은 꼴 + 대기 행 목록) 두 가지다.

### User2 검토

| 이유 코드 | 뜻 |
|---|---|
| `LOW_PROB` | 보기를 골랐지만 확률이 기준보다 낮음 |
| `UNSURE` | 판단 불가 |
| `NOT_LISTED` | master 목록에 없음 (추가 후보) |
| `END_LOW` | 끝내는 확률이 낮음 (빠진 표현이 있을 수 있음) |
| `LIMIT` | 최대 회차 도달 또는 응답 형식 오류 |
| `NEW_CLIENT` | 처음 보는 고객사 (입사 전 이력), 새 고객사로 등록 대기 |
| `NO_CANDIDATE` | 고객사와 SK(주)에 프로젝트 후보가 없음 |
| `CLIENT_BLANK` | 고객사 칸이 비어 있고 프로젝트도 확정하지 못함 (원래 이유는 `detail`) |
| `DURATION_ONLY` | 기간이 개월 수뿐이고 프로젝트도 확정하지 못함, 입사 전 여부도 모름 (원래 이유는 `detail`) |
| `PERIOD_FORMAT` | 기간을 읽을 수 없음 |
| `HIRE_DATE_UNKNOWN` | 입사일이 없어 입사 전인지 알 수 없음 |

- 카드는 **갈래별로, 프로젝트 행(`row_id`) 하나에 한 장**이다. 한 칸에서 여러 표현이 걸리면 같은 카드에 검토 항목이 여러 개 들어간다. 고객사→프로젝트 검토 항목에는 어느 칸인지(`field`)가 붙는다
- User2가 하는 일: **승인**(그 행만 확정), **승인 + 사전 추가**(그 표기를 사전에 넣어 다음부터 사전에서 확정), 다른 후보로 수정(그 갈래 확정), 목록에 없음(master 추가 요청), 판단 불가로 닫기. 원천에 없는 사실(개월 수 행의 실제 날짜, 빈 기술)은 채우지 않는다
- 사전 추가는 User2가 표기를 보고 직접 누를 때만 한다. 행에 따라 PL도 되고 PM도 되는 표기(`제안 PM` 등)는 승인만 하고 사전에 넣지 않는다
- 카드를 기다리는 동안 다음 행, 다음 사람은 계속 처리한다

```json
{
  "row_id": "V0098-009", "field": "tech", "raw": "자바스크립트/Hibernate/python",
  "context": {"row": {"project_name": "...", "client": "...", "role": "...", "achievement": "..."},
              "person": {"job_profile": [{"job": "...", "skillset": "..."}]}},
  "confirmed": [{"id": "S0052", "name": "JavaScript", "prob": 0.99, "via": "jev"}],
  "issues": [{"reason": "LOW_PROB", "picked": {"id": "S0037", "name": "Python", "prob": 0.69},
              "candidates": [{"id": "S0037", "name": "Python", "prob": 0.69}], "signals": {"더는 없음": 0.06},
              "reason_text": "보기를 골랐지만 확률이 기준보다 낮음"}],
  "is_review_needed": true,
  "trace": {"model": "jev-1.14.0", "prompt_version": "v2.1-ko", "calls": 4, "steps": []}
}
```

`context`(같은 이력의 다른 칸 원문, 주요성과, 직무)는 User2만 본다. Jev에는 보내지 않는다.

## 빠른 시작

Python 3.9 이상, 표준 라이브러리만 쓴다.

```bash
echo "TYPESAFE_API_KEY=키" > .env                 # 선택: JEV_MODEL, JEV_BASE_URL, JEVE_DATA_DIR, JEVE_AS_OF
export JEVE_DATA_DIR=../n_data                    # 생략해도 저장소 옆 n_data를 읽는다 (n_raw, n_master, dictionary, after/gold)

python3 -m jev_loop V0001-002                     # 이력 한 건, 세 갈래
python3 -m jev_loop V0001-002 --branch tech       # 한 갈래만 (client_project, tech, role)
python3 -m jev_loop V0001-002 --dry-run           # Jev를 부르지 않고 보낼 요청만 출력
python3 -m jev_loop.run --sample --as-of 20261201 # 유형별 대표 행만 (먼저 시험)
python3 -m jev_loop.run --as-of 20261201          # 전체: 사람마다 row_id 순으로 판정, 승인 행을 참여로 묶음 → output/
python3 -m jev_loop.run --people V0001 --dry-run  # Jev 없이 흐름만
python3 -m jev_loop.run --as-of 20261201 --threshold 0.8 --name t080   # 기준 확률만 바꿔 비교
python3 -m jev_loop.evaluate run output/X_rows.jsonl   # run 결과를 n_data 정답(after/gold/)과 대조
python3 -m jev_loop.evaluate tech                 # skeleton 표본 370건 평가
python3 -m jev_loop.growth --as-of 20261201 --name growth_2022 --base-dict ../before/dictionary   # 사전 누적 실험 (팀 사전 0.3.1에서 시작)
python3 -m jev_loop.growth --as-of 20261201 --name growth_2022 --base-dict ../before/dictionary --learn-only  # 초기 구축 없이 운영 중 학습만
python3 -m unittest discover -s tests             # 테스트 (Jev 호출 없음)
```

기준일은 `YYYYMMDD`만 받는다(`2026-12-01`은 오류). 결과는 사람 하나가 끝날 때마다 `output/`에 이어 쓰고, 한 행에서 예외가 나면 그 행에 `error`로 남기고 계속한다.

**데이터 위치**: `JEVE_DATA_DIR`이 없으면 저장소 옆 `n_data/`(없으면 저장소 바로 위 폴더)를 쓴다. 그 아래 `raw/`, `master/`, `dictionary/`를 읽고, 없으면 n_data 이름(`n_raw/`, `n_master/`)을 읽는다. 고도화 이전 skeleton으로 돌리려면 `JEVE_DATA_DIR`을 `JevE/before`로 준다. 정답(`after/gold/`, `n_nor/`, `normalized/`)은 `jev_loop/evaluate.py`만 읽는다. 데이터, 사전, `.env`, `output/`은 커밋하지 않는다.

## 코드

| 파일 | 역할 |
|---|---|
| `jev_loop/project_row.py` | 이력 한 건: 공통 파싱(기간 세 꼴), 세 갈래 병렬 실행, 검토 카드와 이유 코드 |
| `jev_loop/client_project.py` | 고객사 → 프로젝트 (고객사 빈칸, 개월 수, SK(주) 재검색, 새 고객사) |
| `jev_loop/field_pipeline.py` | 기술, 역할: 조각, 사전, J1, J2와 J3 루프, 칸 합치기 |
| `jev_loop/participation.py` | 승인된 행을 사람 단위 참여로 묶음, 대기 행은 따로 |
| `jev_loop/run.py` | 여러 사람 한 번에: 사람마다 row_id 순, 사람끼리는 병렬. 유형별 대표 행(`--sample`) |
| `jev_loop/prompts.py` | 지시문과 끝내는 보기. 기본 영어(기술, 역할 v2.2, 고객사와 프로젝트 cp4), `--lang ko`는 이전 한국어판(v2.1, cp3) |
| `jev_loop/jev_client.py` | Jev 요청 (https만, 리다이렉트 차단, 429와 529 재시도) |
| `jev_loop/data.py` | 경로(n_data 폴더 이름 포함), `.env`, raw, master, 사전, 기간과 개월 수 읽기 |
| `jev_loop/evaluate.py` | run 결과와 n_data 정답 대조, skeleton 표본 370건 대조 |
| `jev_loop/growth.py` | 사전 누적 실험: 초기 적재로 초기 사전 구축, 운영 행을 끝난 순서대로 처리하며 사전 등록. 등록 규칙(`Dictionaries`)과 User2 흉내(정답 파일) |
| `jev_loop/__main__.py` | 명령줄 실행 (이력 한 건) |

## 결과 (n_data)

n_data 4,300행 전체를 세 갈래 모두 실제 Jev로 돌렸다. **이 절은 팀 사전만 쓰고 한국어 프롬프트(v2.1, cp3)로 돌린 기록이다. 지금 기본(영어 프롬프트, 사전 누적) 결과는 아래 "사전 누적" 절에 있다.** n_data는 2026-11-24판(원천 문장을 다시 쓴 판, 정답은 이전과 같음), 사전 v0.3.1, jev-1.14.0, 기준일 2026-12-01, 2026-11-24 실행(오류 0, 280초).
**자동 확정 기준은 세 갈래 모두 같다: 사전 완전일치, 또는 Jev 확률 0.85 이상(팀 기준).** 사람마다 row_id 순(과거순)으로 판정했고, User2 답은 넣지 않았다(카드 수만 셈). 원천 문장을 다시 쓰기 전과의 비교, 0.8과의 비교는 아래에 있다.

### 갈래별

| | 고객사→프로젝트 | 기술 | 역할 |
|---|---|---|---|
| 자동 확정 | 3,377행 모두 정답 (틀린 확정 0) | 정답 ID 93.6% | 정답 ID 90.6% |
| 틀린 확정 | 0 | 1 | 2 |
| **User2 카드 받은 행** | **923 (21.5%)** | **593 (13.8%)** | **504 (11.7%)** |
| 카드 안 검토 항목 | 923 | 884 | 622 |
| 카드 후보 안에 정답 | 887행 | 649 ID | 412 ID |
| 카드에도 없는 정답 | | 7 ID | 36 ID |
| Jev 호출 | 5,973 | 5,342 | 1,072 |

| 계약 갈래 경우별 | 자동 확정 (모두 정답) | 카드 |
|---|---|---|
| 고객사 빈칸 (150) | 142 | 8 |
| 기간 개월 수 (258) | 131 | 127 |
| 고객사 칸에 `SK(주)`, `SK주식회사`로 적은 행 (436) | 392 | 44 |
| 기준일 뒤 예정 종료 (180) | 162 | 18 |
| 입사 전 (62) | 62 | 0 |

기간 파싱(코드)은 4,300행 모두 정답과 같다.

### User2 카드

| 항목 | 값 |
|---|---|
| User2 카드 | 고객사/프로젝트 923, 기술 593, 역할 504, 합계 2,020 |
| Jev 총 호출 | 12,387 (행당 2.88) |
| 카드 없이 끝난 행 (자동 승인) | 2,558 (59.5%) |
| 카드를 하나 이상 받은 행 (대기) | 1,742 (40.5%) |

| 카드를 받은 갈래 | 행 수 |
|---|---|
| 고객사→프로젝트만 | 700 |
| 기술만 | 427 |
| 역할만 | 350 |
| 고객사→프로젝트, 기술 | 111 |
| 고객사→프로젝트, 역할 | 99 |
| 기술, 역할 | 42 |
| 셋 다 | 13 |

| 갈래 | LOW_PROB | UNSURE | NOT_LISTED | END_LOW | CLIENT_BLANK | DURATION_ONLY |
|---|---|---|---|---|---|---|
| 고객사 | 18 | 0 | 12 | | | |
| 프로젝트 | 694 | 57 | 10 | | 8 | 124 |
| 기술 | 648 | 14 | 41 | 181 | | |
| 역할 | 367 | 151 | 54 | 50 | | |

### 참여 묶음

| 정답 참여 | 개수 | 결과 |
|---|---|---|
| 한 행, 자동 승인 | 2,026 | 모두 같은 참여 |
| 여러 행(분할), 모든 행 자동 승인 | 187 | 모두 같은 묶음, 같은 프로젝트 |
| 여러 행, 일부 행 대기 | 138 | 승인된 행끼리 137개는 한 참여, 1개는 가운데 행이 대기라 갈라짐 |
| 여러 행, 모든 행 대기 | 162 | 아직 묶지 않음 |
| 한 행, 대기 | 1,269 | 아직 묶지 않음 |

다른 계약을 잘못 묶은 경우는 0이다. 정답에 없는 묶음 139개는 모두 형제 행이 대기라 덜 묶인 것이고, User2가 승인하면 그 사람만 다시 묶어 정답 묶음이 된다.

### 눈에 띄는 것

| 갈래 | 내용 |
|---|---|
| 프로젝트 | LOW_PROB 694건 중 692건은 Jev가 고른 것이 정답 (확률 중앙값 0.75) |
| 프로젝트 | 개월 수 행 카드 127건 중 111건은 원래 이유가 LOW_PROB (기간으로 후보를 못 좁혀 보기가 많고, 주요성과가 프로젝트명을 늘 다시 적지는 않는다) |
| 고객사 | 검토 30건: 옛 이름 `정보통신부지식정보센타`, `에스케이씨앤씨(주)`(정답 SK(주)), `(주)로엔엔터테인먼트`, `방송통신위원회전파연구소` 등 |
| 기술 | 틀린 확정 1건: `DR 구축` → DR 설계 (정답 DR 구현) |
| 역할 | 틀린 확정 2건: 역할 표기 목록에 있는 `PL; 단위업무 개발 및 일정 관리`(한 행)의 상세 조각 → 개발자, `제안 PM` → 제안 담당 |
| 역할 | `역할; 상세` 33행은 상세 조각이 Jev로 가서 모두 카드다. 칸의 `;`가 "역할; 역할 상세"라 생기는 파이프라인 한계로 둔다 |
| 역할 | 카드에도 정답이 없는 36건은 사전에 없는 표기(`변화관리자`, `DB성능모니터링`, `DB성능개선`, `DB성능장애진단`)를 Jev가 목록에 없음이나 판단 불가로 답한 경우 |

### 원천 문장을 다시 쓰기 전과 (같은 0.85)

n_data의 정답, 프로젝트명, 고객사 칸, 기간은 그대로이고 원천 글자만 바뀌었다: 기술 칸 739행(순서, 대소문자, 구분자, 끝 ` 등`), 역할 칸 241행(대소문자, 접두, 행마다 다른 `역할; 상세`), 주요성과 4,300행(프로젝트 대상과 사람별 문체). 자세한 내용은 n_data README 2장.

| | 다시 쓰기 전 | 다시 쓴 뒤 | 차이 |
|---|---|---|---|
| 자동 승인 행 | 2,793 (65.0%) | 2,558 (59.5%) | -235 |
| 카드 고객사→프로젝트 | 635 | 923 | +288 |
| 카드 기술 | 584 | 593 | +9 |
| 카드 역할 | 502 | 504 | +2 |
| **카드 합계** | **1,721** | **2,020** | **+299** |
| 틀린 확정 (계약, 기술, 역할) | 0, 1, 34 | 0, 1, 2 | |
| Jev 호출 | 12,253 | 12,387 | +134 |

- 계약 카드가 늘었다. 이 갈래에서 바뀐 입력은 주요성과뿐이다. 예전 주요성과는 모든 행이 공식 프로젝트명으로 시작했고, 지금은 사람마다 일부 행에만 적고 대상 이름을 줄여 쓴다. 개월 수 행 카드가 77 → 127로 가장 많이 늘었다 (따로 두 번 부른 것이라 기준 근처 흔들림도 섞여 있다)
- 역할 틀린 확정 34 → 2는 같은 문장 `PL; 단위업무 개발 및 일정 관리`를 5명이 33행에 쓰던 것을 행마다 다른 상세로 바꾼 결과다. 파이프라인은 바꾸지 않았다

### 기준 확률 0.8과 0.85 (원천 문장을 다시 쓰기 전 n_data)

원천 문장을 다시 쓰기 전 n_data에 기준 확률만 바꿔 각각 실제 Jev로 돌렸다(0.8은 2026-11-23, 0.85는 2026-11-24). 따로 두 번 부른 것이라 기준 근처 확률은 실행마다 조금 흔들린다(0.8에서 대기였다가 0.85에서 승인된 행 24개).

| | 0.8 | 0.85 | 차이 |
|---|---|---|---|
| 자동 승인 행 | 3,143 (73.1%) | 2,793 (65.0%) | -350 |
| User2 대기 행 | 1,157 | 1,507 | +350 |
| 카드 고객사→프로젝트 | 374 | 635 | +261 |
| 카드 기술 | 521 | 584 | +63 |
| 카드 역할 | 390 | 502 | +112 |
| **카드 합계** | **1,285** | **1,721** | **+436** |
| 틀린 확정 (계약, 기술, 역할) | 0, 1, 34 | 0, 1, 34 | 0 |
| Jev 호출 | 12,268 | 12,253 | -15 |
| 승인 행으로 만든 참여 | 2,860 | 2,572 | -288 |
| 여러 행을 묶은 참여 | 266 | 208 | -58 |

- 0.8 실행에서 확률 0.80~0.85로 확정된 것: 계약 257건(프로젝트 254, 고객사 3, 모두 정답), 기술 82개(틀림 1개, `클러스터링` 0.82), 역할 97개(모두 정답). 0.85에서는 이것들이 User2 카드로 간다
- 틀린 확정은 줄지 않았다. 역할 34건은 확률 0.92 이상이라 기준을 올려도 막지 못하고, 기술 1건은 0.85 실행에서 확률이 0.85로 나와 그대로 확정됐다
- skeleton 3,700행에서는 같은 비교에서 카드 1,358 → 1,736, 기술 틀린 확정 17 → 5, 역할 22 → 22였다

## 사전 누적: 초기 구축과 운영 중 등록

현업도 도입 때 초기 사전을 만드는 데 시간을 쓴다(멘토 의견). 그래서 **과거 이력으로 초기 사전을 먼저 만들고, 운영하면서 확실한 표기를 계속 등록하는 흐름**으로 간다. 그러면 운영할수록 Jev 호출과 User2 검토가 줄어든다. 확정 기준은 그대로 0.85다.

**User2는 가정이다.** 실제 데이터 관리자가 카드에 답할 수 없으므로, 이 파이프라인은 User2가 있다면 이렇게 움직인다고 가정하고 만들었다. 실험에서 User2는 정답 파일로 흉내 냈다: 카드를 받으면 정답을 고르고, 같은 표기에 같은 답을 두 번 고르면 "승인 + 사전 추가"를 누른 것으로 본다. 실제 화면과 저장(FastAPI)은 따로 만든다.

**시연 시점은 2026년 12월이다.** 기준일 2026-12-01까지의 이력을 이 흐름으로 처리한 상태에서 시연을 시작한다. 그때 사전은 초기 구축과 운영 중 등록을 모두 거친 0.4.1(972개)이고, 기준일 뒤로 끝나는 참여(예정 종료 180건)는 `period_end_type: planned`로 남는다.

### 사전 판

| 사전 | 폴더 | 표기 수 | 쓰는 곳 |
|---|---|---|---|
| 0.3.1 팀 공용 사전 | `JevE/before/dictionary` | 781 | 사전 누적 실험의 시작 사전 (`--base-dict`) |
| **0.4.0 메인 사전** | `n_data/dictionary` | 953 (+172, 초기 구축) | **정규화 파이프라인 입력** |
| 0.4.1 정규화 완료 사전 | `n_data/nor_dict` | 972 (+191, 초기 구축과 운영) | Text2Cypher 질의 정규화 |

더한 표기는 사전 파일의 `added`에 출처(Jev 0.95 이상, User2 사전 추가, 자주 나온 표기 정리)와 처음 등록된 row_id로 적혀 있다. User2 경로 41개(0.4.0에 37, 0.4.1에 4)는 위 가정대로 User2가 "승인 + 사전 추가"를 누른 것으로 두고 확정했다. 전체 4,300행에서 틀린 확정은 1건이고, 사전 등록 때문에 생긴 것은 없다. 사전은 n_data 생성기(`n_data/scripts/build.py`, 등록 목록 `scripts/learned/`)가 만든다.

### 사전에 넣는 규칙

| 경로 | 조건 | 언제 |
|---|---|---|
| Jev 자동 등록 | 조각(개수 "하나")이나 고객사 표기를 Jev가 **0.95 이상**으로 고름. 한 번이면 등록 | 초기 구축, 운영 |
| User2 사전 추가 | User2가 카드에서 **승인 + 사전 추가**를 누름 (실험에서는 같은 표기에 같은 답이 두 번 나오면 누른 것으로 가정). 다른 답이 나온 표기는 막는다 | 초기 구축, 운영 |
| 자주 나온 표기 정리 | 초기 구간에 3번 이상 나왔고 한 코드로만 정해지는 표기 | 초기 구축만 |

- 표기 하나는 코드 하나에만 간다. 다른 코드로 또 등록되려 하면 빼고 다시 넣지 않는다. 팀 사전에 있는 표기는 건드리지 않는다
- 팀이 정할 수 없는 표기로 정한 것(`팀장`, `Architect`, `사업관리`, `품질관리`, `이슈관리`)은 등록하지 않는다. 막지 않았을 때 `팀장`이 PM으로 등록돼 PL 행 8건이 틀렸다
- 칸 전체가 사전 표기면 자르지 않고 확정한다(위 ②, ③ 표)
- 프로젝트명은 자유기술이라 사전을 두지 않는다
- 실험의 User2는 정답 파일로 흉내 낸 가정이다(매번 정답을 고름). 정답은 `growth.py`의 User2 흉내와 채점에서만 읽는다

### 실험 (n_data 4,300행, 실제 Jev, 2026-11-24, 한국어 프롬프트 v2.1, cp3)

1. **초기 적재**: 2022년까지 시작한 3,076행(71.5%)을 사람마다 과거순으로, 팀 사전만으로 판정
2. **초기 구축**: 그 결과에서 사전에 161개를 더함 (Jev 0.95 이상 117, User2 같은 답 두 번 35, 자주 나온 표기 9)
3. **운영**: 2023년 이후 시작한 1,224행을 **프로젝트가 끝난 순서**로 하나씩 처리하며 위 규칙대로 등록

| 경우 | 운영 시작 때 사전 | 운영 중 등록 | Jev 호출 | User2 카드 | 카드 없이 끝난 행 | 틀린 확정 |
|---|---|---|---|---|---|---|
| 팀 사전만 (기준) | 팀 사전 0.3.1 | 안 함 | 3,503 | 574 | 60.1% | 0 |
| 운영 중 학습만 | 팀 사전 0.3.1 | 함 (81개 늘어남) | 2,828 (−19%) | 449 (−22%) | 67.8% | 0 |
| 초기 사전 고정 | 팀 사전 + 초기 구축 161개 | 안 함 | 2,701 (−23%) | 421 (−27%) | 68.6% | 0 |
| **초기 구축 + 운영 중 학습** | 팀 사전 + 초기 구축 161개 | 함 (19개 늘어남) | **2,702 (−23%)** | **422 (−26%)** | **68.7%** | **0** |

- **운영 중 학습만**: 아무 준비 없이 도입한 경우다. 처음 몇 달은 모르는 표기가 많아 Jev와 User2를 많이 거치고, 사전이 차면서 효과가 커진다(기준 대비 절감률 첫 구간 12% → 세 번째 구간 21%)
- **초기 구축**: 과거 이력으로 사전을 미리 채운 경우다. 첫 구간부터 27% 줄고, 운영 중에는 더 배울 것이 적다. 두 경우의 차이(호출 약 126번, 카드 27장)는 대부분 운영 초반에 생긴다

![아낀 Jev 호출 (누적)](jev_loop/images/growth_saved_calls.svg)

![누적 Jev 호출](jev_loop/images/growth_cumulative_calls.svg)

![누적 User2 카드](jev_loop/images/growth_cumulative_cards.svg)

**전체로는 20%대인 이유**: 사전이 닿는 곳(고객사, 기술과 역할 조각)의 호출은 939번 → 93번으로 90% 줄었다. 남은 호출의 대부분은 사전을 보지 않는 두 곳이다: 붙여 쓴 `/`, `,`가 있는 기술 칸의 루프(약 38%)와 행마다 한 번씩 묻는 프로젝트 고르기(약 35%). 이 데이터는 사람마다 표기를 고정해 같은 표기가 실제보다 많이 반복되므로, 실제 감소 폭은 다를 수 있다.

### 프롬프트를 영어로 다듬은 뒤 (v2.2, cp4)

위 실험은 한국어 프롬프트(v2.1, cp3)로 돌렸다. 카드를 보면 Jev가 정답을 고르고도 자신 없어 한 경우가 많았다(프로젝트 카드 700장 중 695장이 정답을 골랐고, 남은 확률은 '판단 불가' 0.15와 '목록에 없음' 0.11로 갔다). 그래서 지시문을 영어로 바꾸며 세 곳을 다듬었다(`jev_loop/prompts.py`, 기본 영어, `--lang ko`로 이전 판).

| 갈래 | 다듬은 것 |
|---|---|
| 프로젝트 | 프로젝트명이 공식명과 다르게 적히는 꼴(연도 코드, 연도 접두, 고객사 약칭, 괄호와 순서, 팀 접미, 줄임말)을 알려 주고 "이름이 다르다는 것만으로 보기를 버리지 않는다", 해마다 이어지는 계약은 참여 기간이 들어가는 해를 고른다. '목록에 없음'은 사업이 분명히 다를 때만, '판단 불가'는 기간과 사업이 똑같이 맞는 보기가 둘 이상일 때만 |
| 기술, 역할 조각 | 한글명과 영문명, 업무 영역을 풀어 쓴 말도 같은 대상이고, 분명하면 자신 있게 고른다 |
| 역할 조각 | 범위, 시스템, 단계, 트랙을 나타내는 수식어는 역할을 바꾸지 않는다 ('운영 PM'은 PM) |

채택 파이프라인(초기 구축 + 운영 중 학습)으로 4,300행 전체를 다시 돌린 결과다 (실제 Jev, 2026-11-24).

| 구간 | 프롬프트 | Jev 호출 | User2 대기 행 | 카드 (계약, 기술, 역할) | 틀린 확정 | 정답 ID 확정 (기술, 역할) |
|---|---|---|---|---|---|---|
| 초기 적재 3,076행 | 한국어 | 8,841 | 1,204 (39.1%) | 664, 397, 332 = 1,393 | 2 | 93.9%, 91.2% |
| | **영어** | 8,793 | **704 (22.9%)** | 207, 352, 212 = **771** | 1 | 94.4%, 95.3% |
| 운영 1,224행 | 한국어 | 2,702 | 383 (31.3%) | 261, 114, 47 = 422 | 0 | 96.1%, 97.6% |
| | **영어** | 2,674 | **171 (14.0%)** | 49, 85, 46 = **180** | 0 | 96.6%, 97.6% |
| **전체 4,300행** | 한국어 | 11,543 | 1,587 (36.9%) | 925, 511, 379 = 1,815 | 2 | 94.5%, 93.0% |
| | **영어** | 11,467 | **875 (20.3%)** | 256, 437, 258 = **951** | 1 | 95.0%, 96.0% |

- 계약 카드가 925 → 256장으로 가장 많이 줄었다. 프로젝트 LOW_PROB 카드는 700 → 129장
- 틀린 확정은 늘지 않았다 (계약 0, 기술 0, 역할 2 → 1)
- Jev 호출 수는 거의 같다. 호출은 사전과 루프 구조가 정하고, 프롬프트는 확신도를 바꾼다
- 영어판에서도 사전 누적 효과는 같은 모양이다 (운영 1,224행, 같은 행)

| 경우 | Jev 호출 | User2 카드 | 카드 없이 끝난 행 | 틀린 확정 |
|---|---|---|---|---|
| 팀 사전만 (기준) | 3,468 | 325 | 75.6% | 0 |
| 운영 중 학습만 | 2,798 (−19%) | 213 (−34%) | 83.7% | 0 |
| 초기 사전 고정 | 2,679 (−23%) | 189 (−42%) | 85.2% | 0 |
| **초기 구축 + 운영 중 학습 (채택)** | **2,674 (−23%)** | **180 (−45%)** | **86.0%** | 0 |

![아낀 Jev 호출 (누적, 영어 프롬프트)](jev_loop/images/growth_en_saved_calls.svg)

![누적 Jev 호출 (영어 프롬프트)](jev_loop/images/growth_en_cumulative_calls.svg)

![누적 User2 카드 (영어 프롬프트)](jev_loop/images/growth_en_cumulative_cards.svg)

## skeleton 결과 (이전 기록)

skeleton 3,700행(한 행 = 한 참여, 빈칸과 개월 수 없음) 결과는 [`Feat/1-jevLoopPipeline`](https://github.com/JevExplore/jeve-jev/tree/Feat/1-jevLoopPipeline) README에 그대로 있다(0.8 기준). 같은 jev_loop로 카드는 0.8에서 1,358장(고객사/프로젝트 233, 기술 811, 역할 314), 0.85에서 1,736장(411, 928, 397)이었다. n_data는 행이 늘고 어려운 경우(고객사 빈칸, 개월 수, 계약 주체)가 더해져 계약 카드는 늘었고, 기술 카드는 줄었다(원인별로 나눠 재지는 않았다).

## 아직 하지 않은 것

- 실제 User2 화면(승인, 승인 + 사전 추가)과 그 결정을 결과와 사전에 반영해 다시 묶는 흐름: FastAPI로 따로 만든다 (사전 등록 규칙은 `growth.py`의 `Dictionaries`)
- 붙여 쓴 기술 칸을 사전 이름일 때만 자르기 **[제안]** (지난 결과로 추정하면 루프 칸 333개 중 318개가 사전만으로 끝남)
- 역할 칸 `;` 뒤 상세는 별도 검토 대상으로 둔다
- 프로젝트명, 기술 빈칸과 오타가 든 데이터
- 한 갈래에서 예외가 나면 그 행 전체가 `error`로 남는다 (다른 행과 사람은 계속)

## 이전 파이프라인 (`normalizer/`)

첫 정규화 작업(#1)의 파이프라인이다. 칸을 구분자로 자르고 규칙(master, 사전)으로 먼저 맞춘 뒤, 못 푼 표기를 Jev에 묻는다. 비교용으로 남겨 두며 세부 기준은 [DESIGN.md](DESIGN.md)에 있다. skeleton 꼴 폴더(`raw/`, `master/`)만 읽는다.

```bash
python3 -m normalizer.run --judge         # 규칙 단계 후 못 푼 것을 Jev에 묻는다
python3 -m normalizer.score               # 정답과 비교해 채점
```
