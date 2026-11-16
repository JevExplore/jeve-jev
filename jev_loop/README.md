# jev_loop: 이력 한 건을 세 갈래로 정규화

구성원 프로필의 프로젝트 이력 한 건(`row_id`)을 받아 **고객사→프로젝트, 기술, 역할** 세 갈래로 나눠 정규화한다.
갈래끼리는 서로의 결과를 보지 않고 병렬로 돈다. 판정은 Jev(TypeSafe System One)의 Choice 질문으로 한다.

```
이력 한 건 (raw의 project[] 한 줄 + 그 사람의 프로필)
   │
0. 공통 파싱 (코드): 기간, 입사 전 여부
   │
   ├── 고객사 → 프로젝트   고객사 60개 + 고객사 사전, 프로젝트 후보, 도메인, 프로그램
   ├── 기술                 master 150개 + 기술 사전
   └── 역할                 master 20개 + 역할 사전
   │
결과: 갈래별 확정 코드 + User2 검토 항목
```

기술과 역할은 **같은 흐름**이고 master, 사전, "해당 없음"의 뜻만 바꿔 끼운다.

## 고객사 → 프로젝트 갈래의 흐름

| 단계 | 처리 | Jev 호출 |
|---|---|---|
| 도메인 | master 이름과 완전일치. 안 맞으면 `DOMAIN_UNKNOWN` | 0 |
| 고객사 | 사전 완전일치면 확정. 아니면 Choice (고객사 60개 + 목록에 없음, 판단 불가). state는 고객사, 프로젝트명, 도메인 | 0 또는 1 |
| 프로젝트 후보 | 확정 고객사 + 참여 기간을 품는 프로젝트. 고객사가 없거나 후보가 없으면 기간만으로 넓힘 | 0 |
| 프로젝트 | 후보가 하나여도 Choice로 묻는다. state는 프로젝트명, 고객사, 도메인, 기간, 주요성과 | 1 |
| 맞추기 | 고객사를 못 정했는데 넓혀 찾은 프로젝트가 확정되면 그 고객사로 채움 (`via: project`). 넓혀 찾은 프로젝트의 고객사가 확정 고객사와 다르면 `CLIENT_MISMATCH` | 0 |
| 프로그램 | 확정 프로젝트가 속한 사업 묶음 | 0 |

- 입사 전 이력이거나 기간을 못 읽으면(`PERIOD_FORMAT`) 프로젝트 단계를 건너뛴다.
- 프로젝트명 칸이 내부 코드라서 주요성과를 state에 넣는다. `--no-achievement`로 끌 수 있다.
- 결과 키는 정답과 같은 이름(`pre_hire`, `project_id`, `program_id`, `domain_id`, `client_id`, `period_start`, `period_end`)에 `issues`, `steps`, `calls`, `via`, `is_review_needed`를 더한 것이다.
- 정답을 돌려주는 가짜 Jev로 3,700행을 돌리면 일곱 키 모두 정답과 같다. 정답 프로젝트는 항상 고객사+기간 후보 안에 있다. 실제 Jev 정확도는 아직 재지 않았다.

![기술, 역할 칸 정규화 흐름](images/pipeline.png)

## 기술, 역할 갈래의 흐름

| 단계 | 조건 | 처리 | Jev 호출 |
|---|---|---|---|
| 빈칸 | `""`, `-`, `없음`, `N/A` | 끝 | 0 |
| 조각 | 구분자가 `, `와 `/ `뿐 | 조각마다 사전 완전일치면 확정 | 0 |
| J1 조각 Choice | 사전에 없는 조각 | 보기 고르기 + 개수 질문을 한 요청으로. 개수가 "여러 개"면 그 조각만 루프로 | 조각당 1 |
| J2 처음 모드 | 붙은 `/` `,`, `;`, 줄바꿈이 있는 칸 | 원문 전체에서 남은 표현 중 맨 앞 하나 | 회차당 1 |
| J3 막힌 뒤 모드 | J2가 판단 불가나 목록에 없음으로 막힘 | 확실한 것 중 맨 앞, 애매한 표현은 건너뜀 | 회차당 1 |

- 루프는 J2와 J3 합쳐 최대 10회차다. 보기를 고르면 확률과 관계없이 그 이름을 `state.이미_고른_기술`에 넣고 보기에서 뺀다.
- 판단 불가에는 넣을 이름이 없어서, J2로 계속 물으면 같은 표현에서 또 막힌다. 그래서 J3로 바꾼다.
- **자동 확정은 사전 완전일치 또는 보기 확률 0.8 이상일 때뿐**이다. 나머지는 모두 User2 검토 항목이 된다.
- 행 단위로 합칠 때 같은 ID는 한 번만 남기고, 다른 곳에서 확정된 ID의 LOW_PROB 항목은 뺀다.

### 검토 이유

| 코드 | 뜻 |
|---|---|
| `LOW_PROB` | 보기를 골랐지만 확률이 기준보다 낮음 |
| `UNSURE` | 판단 불가 |
| `NOT_LISTED` | master 목록에 없음 (추가 후보) |
| `END_LOW` | 끝내는 확률이 낮음 (빠진 표현이 있을 수 있음) |
| `LIMIT` | 최대 회차 도달 또는 응답 형식 오류 |
| `NO_CANDIDATE` | 고객사와 기간에 맞는 프로젝트 후보가 없음 |
| `CLIENT_MISMATCH` | 고른 프로젝트의 고객사가 확정한 고객사와 다름 |
| `PERIOD_FORMAT` | 기간을 읽을 수 없음 |
| `DOMAIN_UNKNOWN` | 도메인이 master 이름과 맞지 않음 |

고객사 → 프로젝트 갈래의 검토 항목에는 어느 칸인지(`field`: client, project, period, domain)가 붙는다.

### User2 검토 카드 (칸 하나에 한 장)

```json
{
  "row_id": "V0098-009", "field": "tech", "raw": "자바스크립트/Hibernate/python",
  "context": {"row": {"project_name": "...", "client": "...", "role": "...", "achievement": "..."},
              "person": {"job_profile": [{"job": "...", "skillset": "..."}]}},
  "confirmed": [{"id": "S0052", "name": "JavaScript", "prob": 0.99, "via": "jev"}],
  "issues": [{"reason": "LOW_PROB", "target": "...", "picked": {"id": "S0037", "name": "Python", "prob": 0.69},
              "candidates": [{"id": "S0037", "name": "Python", "prob": 0.69}], "signals": {"더는 없음": 0.06},
              "reason_text": "보기를 골랐지만 확률이 기준보다 낮음"}],
  "dropped": [], "is_review_needed": true,
  "trace": {"model": "jev-1.14.0", "prompt_version": "v2.1-ko", "calls": 4, "time": "...", "steps": []}
}
```

- `context`는 User2만 본다. 같은 이력의 다른 칸 원문(주요성과 포함)과 그 사람의 직무다. Jev에는 보내지 않는다.
- `candidates`는 master 보기만 확률 상위 5개이고, 끝내는 보기 확률은 `signals`에 따로 담는다.

## 실행

Python 3.9 이상, 표준 라이브러리만 쓴다.

```bash
python3 -m jev_loop V0001-002                     # 이력 한 건, 세 갈래
python3 -m jev_loop V0001-002 --branch tech       # 한 갈래만 (client_project, tech, role)
python3 -m jev_loop V0001-002 --json              # 결과 JSON
python3 -m jev_loop V0001-002 --dry-run           # Jev를 부르지 않고 보낼 요청만 출력
python3 -m jev_loop V0001-002 --lang en           # 기술, 역할 영어 지시문 (비교 실험용)
python3 -m jev_loop.evaluation.run_sample tech    # 표본 370건 평가 → output/
python3 -m unittest discover -s tests             # 테스트 (Jev 호출 없음)
```

`.env`에 `TYPESAFE_API_KEY`를 둔다. 선택: `JEV_MODEL`(기본 `jev-latest`), `JEV_BASE_URL`, `JEVE_DATA_DIR`.
`.env`는 저장소 폴더, 그다음 저장소 바로 위 폴더 순서로 읽는다.

**데이터 위치**: `JEVE_DATA_DIR`(없으면 저장소 바로 위 폴더) 아래의 `raw/`, `master/`, `dictionary/`, `normalized/`를 읽는다.
데이터, 사전, `.env`, `output/`은 커밋하지 않는다.

## 코드 구조

| 파일 | 역할 |
|---|---|
| `project_row.py` | 이력 한 건: 공통 파싱, 세 갈래 병렬 실행 |
| `client_project.py` | 고객사 → 프로젝트: 도메인, 고객사, 프로젝트 후보와 판정, 맞추기, 프로그램 |
| `field_pipeline.py` | 기술, 역할 칸 하나: 조각, 사전, J1, J2와 J3 루프, 행 합치기 |
| `review_card.py` | User2 검토 카드와 검토 이유 |
| `prompts.py` | 지시문, 끝내는 보기, 언어 선택 |
| `jev_client.py` | Jev 요청 (https만, 리다이렉트 차단, 429와 529 재시도) |
| `data.py` | raw, master, 사전 읽기 |
| `settings.py` | 경로, `.env` |
| `evaluation/` | 표본 370건과 정답 대조. **정답은 여기서만 읽는다** |

## 표본 370건 결과 (사전 v0.3.1, jev-1.14.0)

| | 기술 | 역할 |
|---|---|---|
| 정답 항목 중 자동 확정 | 89.5% | 95.6% |
| 틀린 확정 | 2 | 5 |
| 카드 받은 행 | 23.5% | 11.9% |
| 카드 없이 정답과 같음 | 75.9% | 88.1% |

- 표본(`evaluation/sample370.json`)은 기술 개수 1~6개와 역할 개수별 행, CI/CD, UI/UX 같은 어려운 표기를 고루 담았다.
- 카드 행의 절반 넘게는 검토 항목 1개 때문에 넘어간다.

## 아직 하지 않은 것

- 고객사 → 프로젝트 갈래를 실제 Jev로 측정
- 같은 사람의 프로젝트 중복 확인 (세 갈래 뒤 마무리 단계)
- 고객사 → 프로젝트 표본 평가 (`evaluation/`은 지금 기술, 역할만)
- 빈칸 처리: 지금은 빈칸이면 카드 없이 지나간다
