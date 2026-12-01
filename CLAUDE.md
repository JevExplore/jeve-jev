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


## 레포 정보 (협업)

- 커밋 전 검사: `python -m unittest discover -s tests`
- `Feat/3-fastApiServer`의 `deploy.yml`은 `main` push에 돈다. 이 브랜치가 `main`에 머지된 뒤부터는 머지가 곧 배포

## 협업 규칙 (JevE 레포 공통)

팀원 여러 명이 같이 쓰는 레포라 이슈, 브랜치, PR, 커밋이 그대로 협업 이력으로 남는다.
코드는 Claude가 같이 짜더라도 이슈, PR, 커밋은 팀원이 직접 템플릿을 채워 쓴 글처럼 보여야 한다.
이 섹션은 JevE 레포(jeve-server, jeve-client, jeve-jev, jeve-graphdb, jeve-agent)에 똑같이 들어 있다. 고칠 때는 다른 레포도 같이 맞춘다.

### 작업 순서

작업을 받으면 아래 순서대로 한다. 중간을 건너뛰지 않는다.

1. **이슈.** `gh issue list`로 관련 이슈가 있는지 본다. 없으면 템플릿대로 이슈부터 만든다
   - 라벨은 대응표대로, assignee는 `@me`
   - 큰 작업을 나눈 이슈면 상위 이슈의 sub-issue로 건다. 앞 이슈가 끝나야 할 수 있으면 blocked by로 건다
   - 오타, 문서 한 줄 같은 작은 수정도 이슈를 만든다. Chore나 Docs로 짧게 쓰면 된다
2. **브랜치.** `main`을 최신으로 받고 그 위에서 판다
   ```bash
   git switch main && git pull origin main
   git switch -c feat/#12-profile-extraction
   ```
3. **커밋.** 작게 나눠 커밋한다. 커밋 전에 이 레포의 검사 명령이 통과하는지, `git status`에 `.env`, IDE 설정, 빌드 결과물이 섞여 있지 않은지 본다. `git add .` 대신 파일을 지정해서 add한다
4. **PR.** push하고 base `main`으로 연다
   - 제목은 이슈 제목과 같게, 라벨은 이슈와 같게, assignee는 `@me`
   - Development 연결은 본문 `- close #번호`로 한다. 이슈의 할 일을 일부만 하면 `- #번호`로 링크만 걸고 이슈는 열어둔다
   - Reviewer는 내가 직접 지정한다. Claude는 넣지 않는다. Checklist의 Reviewer 항목도 내가 지정한 뒤에 체크한다
5. **멈춤.** PR 링크를 알려주고 멈춘다
6. **리뷰 반영.** 리뷰가 오면 새 커밋으로 반영하고 push한다(force push 금지). 항목마다 답글을 남긴 뒤 재리뷰를 요청한다
   - Pn 규칙: P1, P2는 반드시 반영. P3~P5는 판단해서 반영 여부를 답글로 남긴다
   - 답글 형식: `- P3 토큰 유효시간 검증: 반영 (b7b672d)` / `- P5 UserRole 위치: 그대로 둠. 다른 도메인에서 쓰게 되면 옮김`
7. **머지.** 내가 하라고 할 때만 한다. 방식은 **Merge commit**(squash, rebase 안 씀)
   - `main`에 push되면 배포가 도는 레포가 있다(레포 정보 참고). 그 레포는 머지가 곧 배포다
8. **정리.** 머지 후 연결한 이슈가 닫혔는지 확인한다. `main`으로 옮겨 pull한다. 원격, 로컬 브랜치 삭제는 물어보고 한다

본문은 임시 파일에 쓰고 `--body-file`로 넘긴다.

```bash
gh issue create --title "[Feat] 프로필 항목 추출 API" --label ":sparkles: Feature" --assignee @me --body-file /tmp/issue.md
gh pr create --base main --title "[Feat] 프로필 항목 추출 API" --label ":sparkles: Feature" --assignee @me --body-file /tmp/pr.md
```

급한 수정(배포된 기능이 깨졌을 때)도 이슈 → 브랜치 → PR을 거친다. 리뷰를 기다리기 어려우면 나한테 먼저 물어보고, 머지 뒤에라도 리뷰를 받는다.

### Claude Action (GitHub에서 `@claude`로 부를 때)

- 이 파일의 규칙이 Action 기본 지침보다 우선한다. 특히 커밋, PR, 코멘트에 `Co-authored-by`, `Generated with Claude Code` 같은 서명을 넣지 않는다
- Action이 자동으로 만드는 `claude/issue-<번호>-<날짜>` 브랜치는 예외로 그대로 쓴다. 커밋 메시지는 이 파일의 형식을 따른다
- Action은 PR을 직접 만들지 못하고 compare 링크만 준다. PR은 사람이 그 링크로 열고, 제목, 라벨, assignee, Development는 작업 순서 4번대로 채운다

### 브랜치

| 브랜치                      | 용도                                               |
| --------------------------- | -------------------------------------------------- |
| `main`                      | 기본 브랜치. 모든 PR의 base. 직접 push 하지 않는다 |
| `<type>/#<이슈번호>-<설명>` | 작업 브랜치. 이슈 하나에 브랜치 하나               |

- type은 대응표의 브랜치 칸을 따른다. 설명은 영문 소문자 kebab-case. 예: `feat/#12-profile-extraction`, `fix/#20-threshold-boundary`
- 브랜치 이름의 `#`은 쉘에서 따옴표로 감싼다(`git push -u origin "feat/#12-profile-extraction"`). URL에서는 `%23`으로 쓴다
- 이 규칙 전에 만든 브랜치(`feat/16-...`, `Feat/3-...`, `Feat-13-...`)는 이름을 바꾸지 않고 그대로 쓴다
- 진행 중인 큰 작업 브랜치에 하위 PR을 모으는 경우(`Feat/3-fastApiServer`처럼)만 그 브랜치를 base로 쓰고, 다 끝나면 그 브랜치를 `main`으로 PR 한다

### 이슈 템플릿, 라벨, 브랜치 대응표

`.github/ISSUE_TEMPLATE`에 있는 템플릿만 쓴다. 새 템플릿이나 라벨은 만들지 않는다.

| 작업               | 이슈 템플릿  | 제목          | 라벨                   | 브랜치                | 주로 쓰는 커밋 |
| ------------------ | ------------ | ------------- | ---------------------- | --------------------- | -------------- |
| 기능               | ✨ Feature   | `[Feat] `     | `:sparkles: Feature`   | `feat/#번호-설명`     | feat           |
| 버그               | 🐛 Fix / Bug | `[Fix/Bug] `  | `:bug: Bug`            | `fix/#번호-설명`      | fix            |
| 리팩토링, 성능     | ♻️ Refactor  | `[Refactor] ` | `:recycle: Refactor`   | `refactor/#번호-설명` | refactor, perf |
| 설정, 빌드, 포맷팅 | 🧹 Chore     | `[Chore] `    | `:broom: Chore`, `D-3` | `chore/#번호-설명`    | chore, style   |
| 테스트             | ✅ Test      | `[Test] `     | `:pencil2: Test`       | `test/#번호-설명`     | chore          |
| 문서               | 📝 Docs      | `[Docs] `     | `:memo: Docs`          | `docs/#번호-설명`     | docs           |

- `D-0`~`D-3`은 리뷰 기한 라벨이다 (`D-3` = 3일 안에 리뷰 완료). Chore 템플릿에 `D-3`이 기본으로 들어 있다. `gh`로 넘길 때는 `--label ":broom: Chore" --label "D-3"`처럼 따로 준다
- Chore 템플릿 기본 제목은 `[Chore]`(공백 없음)이라 뒤에 공백을 넣고 쓴다
- 라벨이 레포에 없다고 나오면 만들지 말고 알려준다
- `claude-review` 라벨은 붙이지 않는다. 붙이면 Claude 리뷰 Action이 돌아가니 내가 요청할 때만

### 템플릿 채우는 법

템플릿의 헤더와 `---` 구분선은 그대로 둔다. 헤더 아래 안내 문구, `>` 인용 설명, `(여기에 ~ 작성해주세요.)` 괄호 문구는 지우고 그 자리에 내용을 쓴다.
선택 항목인데 쓸 게 없으면 헤더째 지운다. "없음", "-"만 남겨두지 않는다.

| 템플릿       | 헤더                                                                                                                        |
| ------------ | --------------------------------------------------------------------------------------------------------------------------- |
| ✨ Feature   | `### ✅ 해결하고자 하는 것` / `### 🔗 관련된 것` / `### 작업 내용`                                                          |
| 🐛 Fix / Bug | `### 🧨 발생 원인 (추정)` / `### 🧪 발생 상황` / `### 기타 참고사항`                                                        |
| ♻️ Refactor  | `### 📝 리팩토링 이유` / `### 작업 내용`                                                                                    |
| 🧹 Chore     | `### 작업 내용` (2~3줄로 짧게)                                                                                              |
| ✅ Test      | `### 🔍 테스트 대상` / `### 작업 내용`                                                                                      |
| 📝 Docs      | `### 📄 문서화 대상` / `### 작업 내용`                                                                                      |
| PR           | `## #️⃣ Related Issues` / `## 🧑‍💻 작업 내용` / `## 💾 작업 결과 (선택)` / `## 💬 리뷰 시 요청사항 (선택)` / `## 📝 Checklist` |

Feature 예시

```markdown
### ✅ 해결하고자 하는 것

프로필 자유기술에서 프로젝트명, 고객사, 역할, 기술, 기간을 뽑아야 정규화 단계로 넘길 수 있음.
일단 가상 프로필 5개 기준으로 돌아가게 만들고 정확도는 정답 세트 나오면 확인 예정.

---

### 🔗 관련된 것

- ERD(JevE_ERD_NoAward.ver_1118) profile_history 테이블
- #3 로컬 개발 환경 구성

---

### 작업 내용

- [ ] 추출 결과 DTO 정의 (ExtractedProfileItem)
- [ ] 가상 프로필 5개로 테스트
```

PR 예시

```markdown
## #️⃣ Related Issues

- close #20

## 🧑‍💻 작업 내용

- 확신도 기준값을 설정으로 뺌 (auto-accept 0.85)
- 경계값 비교를 `>=`로 바꿔서 0.85인 판정도 자동 반영되도록 수정
- 경계값 테스트 3개 추가

## 💬 리뷰 시 요청사항 (선택)

기준값은 구간별 정답률 다시 재보고 정할 예정이라 일단 이대로 두려고 하는데 의견 부탁드려요.

## 📝 Checklist

- [ ] Reviewer를 추가했나요?
- [x] Convention을 준수했나요?
```

- 작업 결과(선택)는 스크린샷이나 응답 예시가 있을 때만 남긴다
- Checklist는 실제로 한 것만 체크한다
- 이슈 번호는 기억에 의존하지 말고 `gh issue list`로 확인한다. 브랜치명, 커밋의 `(#번호)`도 같은 번호

### 커밋

형식: `타입: 한글 요약 (#이슈번호)`. 예: `feat: 프로필 항목 추출 서비스 추가 (#12)`

| 타입        | 언제                                                                   |
| ----------- | ---------------------------------------------------------------------- |
| `feat:`     | 새 기능. 기존 코드에 새로운 동작이 생긴 경우 (`feature:` 말고 `feat:`) |
| `fix:`      | 버그 수정                                                              |
| `style:`    | 포맷팅 등 동작에 영향 없는 변경                                        |
| `refactor:` | 기능 변화 없이 구조만 바꿈                                             |
| `chore:`    | 빌드, 설정, 기타 자잘한 작업. 테스트만 따로 추가할 때도                |
| `docs:`     | 문서 수정                                                              |
| `perf:`     | 성능 개선                                                              |
| `design:`   | UI 디자인                                                              |

- 한 줄 요약만 쓴다. 이유가 꼭 필요할 때만 본문 1~2줄
- 커밋 하나에 변경 하나. "여러 기능 추가 및 수정" 같은 커밋은 만들지 않는다
- 테스트를 기능과 같이 짰으면 그 기능 커밋에 넣는다

### 글 쓰는 말투

AI가 쓴 티가 나면 안 된다. 이슈, PR, 커밋, 리뷰 답글 전부에 적용한다.

이렇게 쓴다

- 팀원한테 슬랙으로 설명하듯 짧게. 개조식 위주
- 끝맺음은 `~함`, `~추가`, `~수정`, `~예정`, `~확인 필요`. 리뷰 요청처럼 부탁하는 부분만 `~요`, `~습니다`체
- 왜 했는지를 실제 상황, 파일명, 클래스명, 데이터 예시로 구체적으로
- 안 한 것, 애매한 것, 나중에 할 것도 솔직하게 ("경계값 테스트는 아직 안 함")
- 분량은 작업 크기에 맞춘다

이렇게 쓰지 않는다

- 템플릿 헤더 말고 본문 안에 이모지
- "이 PR은 ~을 목표로 합니다", "~을 통해 ~을 개선했습니다" 같은 보고서 말투
- "효율적인", "강력한", "체계적으로", "원활한", "견고한" 같은 꾸밈말
- 굵은 글씨 남발, 템플릿에 없는 헤더 추가, 3단 이상 중첩 목록
- diff 보면 아는 내용을 파일마다 한 줄씩 다시 나열
- 마지막에 "요약하면", "결론적으로" 정리 문단
- AI 서명이나 생성 표시 (`Generated with Claude Code`, `Co-Authored-By: Claude` 등)

### 지켜야 할 것

- `main`에 직접 push 하지 않는다
- 이슈 없이 코드를 작성하지 않는다. 한 PR은 한 이슈만. 범위 밖 수정이 보이면 새 이슈로 따로 제안한다
- `.env`, API 키, AWS 자격증명, 실제 인물 프로필은 커밋하지 않는다. 새 설정값은 `.env.example`에 키 이름만
- AWS 계정 ID, role ARN, 클러스터 정보를 코드나 문서에 새로 복사하지 않는다. 필요하면 Secret이나 워크플로우 변수로 받는다
- 토큰, 비밀번호, 개인정보를 로그, 에러 메시지, 스크린샷, 이슈·PR 본문에 남기지 않는다
- IDE 설정(`.idea/`, `.vscode/`), 빌드 결과물은 커밋하지 않는다
- force push, `reset --hard`, 브랜치 삭제는 먼저 물어본다
- `.github/workflows`의 Claude Action 설정은 건드리지 않는다

### 먼저 물어볼 것

- 같은 실체로 볼지 애매한 기준 (같은 고객사의 단계별 사업, 그룹사와 계열사)
- ERD, 테이블 구조 변경
- 외부 API 키가 필요하거나 비용이 드는 작업
- 이슈 범위를 넘어가는 리팩토링
- 새 의존성 추가. lock 파일은 의도한 변경만 커밋한다
- 로그인, 토큰 저장, 권한 흐름 변경
- 배포 설정 변경: `.github/workflows`(ci, deploy 포함), `Dockerfile`, `.dockerignore`, `k8s/`, nginx 설정
