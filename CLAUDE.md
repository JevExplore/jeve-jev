# CLAUDE.md

JevE 과제 6의 **정규화 파이프라인** 저장소 (`JevExplore/jeve-jev`). 구성원 프로필의 자유기술 프로젝트 이력(고객사·프로젝트·역할·기술)을 회사 마스터 코드로 바꾼다. 규칙으로 풀고, 못 푼 것은 판정 모델 Jev에 묻는다. 결과는 인재 지식 그래프에 적재된다.

## 문서

- `README.md`: 흐름, 출력 형식과 예시, 결과 수치, 설계 결정 요약, 코드 구조
- `DESIGN.md`: 데이터 규칙, 정답 형식(그래프 담당과의 약속), Jev 제약, 판정 기준 세부, 아직 정하지 않은 것. **데이터 처리·출력 형식·판정 기준을 바꾸기 전에 읽는다**
- `docs/`: 논의 기록 등 로컬 문서 (저장소에 없음)

## 반드시 지킬 것

- API 및 정규화 엔진은 정답을 읽지 않는다. `normalizer/score.py`, `jev_loop/evaluate.py`, `jev_loop/growth.py`에서 채점과 실험용 User2 모사에만 정답을 쓴다
- 규칙은 `master/`와 팀 공통 별칭 사전 `dictionary/`만 쓴다. 정답을 보고 만든 사전(팀 규칙 문서에서 뽑은 역할명 사전 등)은 정답 누설이라 쓰지 않는다
- 자동 확정은 선택한 보기의 확률 0.85 이상만 (0.7~0.85 재검토, 0.7 미만 사람 확인)
- 정답 파일 형식은 바꾸지 않는다. 파이프라인 출력은 정답 형식에 칸을 더하기만 한다
- 기존 `jev_loop/`와 `normalizer/`는 Python 표준 라이브러리만 쓴다. 웹 백엔드 `app/`의 의존성은 `requirements-api.txt`에 따로 둔다.
- 데이터(raw, master, 정답), `.env`, `output/`, `cache/`, `docs/`는 커밋하지 않는다. 예시 데이터와 멘토링 자료는 외부 공유 금지
- **[확정]** 은 팀이 정한 것, **[제안]** 은 합의 전이다. 제안을 확정처럼 쓰지 않는다
- 모든 작업 브랜치와 PR의 기본 대상 브랜치는 `main`이다(`main` 머지 시 `.github/workflows/deploy.yml`이 dev EKS에 배포한다)

## 명령

```bash
python3 -m normalizer.run                       # 규칙 단계까지 → output/
python3 -m normalizer.run --ping                # Jev 연결과 키 확인
python3 -m normalizer.run --judge               # 못 푼 것을 Jev에 묻는다
python3 -m normalizer.score                     # 채점
python3 -m normalizer.score --output-dir GOLD   # 채점기 검증 (100%)
python3 -m normalizer.experiments.role_pick     # 실험: 역할 여럿 줄을 Jev가 고름
python3 -m normalizer.score --role-pick         # 실험 채점 (확률 구간별)
python3 -m unittest discover -s tests           # 테스트
```

## 알아둘 것

- `jev_loop`와 `app`은 기본으로 저장소 옆 `n_data`를 찾는다. 이전 `normalizer`는 skeleton용이다 (`.env`의 `JEVE_DATA_DIR`로 변경). 없으면 데이터 테스트는 건너뛰고, 합성 데이터 테스트(`test_score`, `test_run`, `test_config`, `test_jev` 등)만 돈다
- 데이터 테스트는 행 번호를 박지 않고 데이터에서 시험할 줄을 골라 쓴다 (데이터가 바뀌어도 고칠 필요 없음)
- `--judge`는 판정 기록(`cache/judgments.jsonl`)에 없는 질문만 API로 보낸다. `JEV_MODEL`을 바꾸면 기록 키가 달라져 전부 다시 묻는다 (비용)
- 원천은 한 행이 한 프로젝트다. 병합 행이 들어오면 전처리가 에러로 멈춘다
