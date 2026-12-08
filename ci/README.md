# CI 실패 분석 (#36)

Jenkins 빌드·테스트가 실패하면 로그를 Claude API 로 분석해 Discord 로 보고한다.

```
Build · Test 출력 ──tee──> ci.log
Test (pytest --junitxml) ──> junit.xml
        │ 실패
        ▼
post { failure }
  bash ci/run_analysis.sh ci.log
    tail -n 200 ci.log > ci-failure.log
    python:3.13-slim 컨테이너에서
      analyze_failure.py  junit.xml 실패 테스트 + 로그 끝 40줄 (junit.xml 이 없거나 실패가 없으면 로그 마지막 200줄)
                          → 비밀값 가림 → Claude API → analysis.json
      notify.py           analysis.json → Discord webhook (Embed)
```

- Claude API 는 **Build · Test 단계가 실패했을 때만** 호출한다. 성공한 빌드, Build · Test 를 통과한 뒤의
  Push · Deploy 실패, Build 이전(체크아웃 등) 실패에서는 호출하지 않는다.
- Build · Test 를 통과한 뒤 단계(SonarQube · Quality Gate · Push · Deploy)가 실패하면 AI 분석 없이 알림만 보낸다 (#139).
  아래 "단계 실패 알림" 참고.
- 분석·보고가 실패해도 빌드 결과는 바뀌지 않는다. 두 파이썬 스크립트는 종료 코드 0 으로 끝나고,
  `run_analysis.sh` 가 실패하면(컨테이너 생성 실패 등) Jenkinsfile 이 메시지만 남긴다.
- Claude 는 원인과 수정 위치를 **제안**만 한다. 수정은 사람이 한다. 테스트 기대값을 바꿔 통과시키는 제안은
  하지 않도록 프롬프트에 적어 두었다.
- 분석 결과(`analysis.json`)와 `junit.xml` 은 Jenkins 빌드 아티팩트로 남는다. 토큰 사용량과 분석 시간은 효과 측정(#38)에 쓴다.

## 무엇을 보내는가

로그 마지막 200줄만 보내면 실패 테스트가 많을 때 앞쪽 traceback 이 잘리고, 원인이 로그 앞쪽에 있으면 놓친다.
그래서 pytest 가 남긴 junit XML 이 있으면 그것을 먼저 쓴다.

- 실패 · 오류 테스트만 골라 이름, 메시지, traceback 끝 60줄(4,000자)을 보낸다. 통과한 테스트는 보내지 않는다.
- 같은 테스트 함수의 매개변수 실패는 첫 건만 traceback 을 넣고 나머지는 한 줄씩 묶는다.
  서로 다른 테스트 함수는 최대 10개까지 traceback 을 넣고, 넘으면 이름만 적는다.
- 로그 끝 40줄(pytest 요약, 종료 코드 · OOMKilled 줄)을 함께 붙인다.
- junit.xml 이 없거나 실패가 없으면 예전처럼 로그 마지막 200줄을 보낸다.
  Build 실패, OOM 으로 pytest 가 끝까지 못 돈 경우가 여기에 해당한다.
- 어떤 방식으로 보냈는지는 `analysis.json` 의 `input_source`(`junit` / `log`)와 콘솔의 `analysis usage: ... source=` 에 남는다.
- 프론트엔드(Playwright)도 junit 리포터로 같은 형식의 파일을 만들 수 있다. 아직 연결하지 않았고, 연결 전에는 로그 방식으로 동작한다.

## 파일

| 파일 | 내용 |
|---|---|
| `run_analysis.sh` | Jenkinsfile 이 부르는 진입점. 로그 마지막 200줄과 `junit.xml`(있으면)을 분석 컨테이너에 넣고 아래 두 스크립트를 실행한 뒤 `analysis.json` 을 꺼낸다 |
| `analyze_failure.py` | 입력 정리(junit 실패 테스트 또는 로그 마지막 N줄, 색상 코드 제거, 비밀값 가림) → Claude API(구조화 출력) → JSON. 재현 명령은 복사해 바로 실행할 한 줄로 정리(#54) |
| `run_stage_notify.sh` | Build · Test 통과 뒤 단계 실패 알림 진입점 (#139). 실패 단계 이름과 `deploy.log`(있으면)를 알림 컨테이너에 넣고 `notify.py --stage` 실행. pip 설치 없음 |
| `run_poll_notify.sh` | 웹훅 대신 폴링(pollSCM)으로 시작한 빌드 알림 진입점 (#148). `Resolve target` 단계에서 빌드 원인이 SCM 폴링이고 GitHub push 가 아니면 `notify.py --poll-trigger` 실행. pip 설치 없음 |
| `notify.py` | JSON → Discord Embed. `--stage` 모드는 AI 분석 없이 실패 단계 · 로그 끝 50줄 (#139). `--poll-trigger` 모드는 웹훅 점검 요청 (#148). 표준 라이브러리만 사용, 멘션 끔, 429·5xx 는 1번 재시도. 모델이 쓴 문장의 `_` `*` 같은 서식 문자는 이스케이프(#51), 재현 명령·근거는 코드 블록 |
| `requirements.txt` | 분석 컨테이너에서 설치하는 패키지 (`anthropic`) |
| `tests/` | Claude · Discord 를 가짜로 바꾼 단위 테스트 (실제 API 호출 없음, 비용 없음) |

`ci/` 는 `.dockerignore` 에 있어 앱 이미지에 들어가지 않는다.

## 단계 실패 알림 (#139)

11월(#36)에 AI 분석은 코드 · 테스트 실패만 대상으로 정했다 (`ci.passed` 가 있으면 분석 안 함).
분석과 보고가 한 흐름이라, 그 결정으로 Build · Test 통과 뒤 실패의 **알림까지 같이 빠져** 있었다
(dev 롤아웃 실패 · 자동 되돌림이 Jenkins 화면에만 남음, 시나리오 1b #138). AI 분석 제외는 그대로 두고 알림만 붙였다.

```
SonarQube · Quality Gate · Push · Deploy 시작 → env.CI_FAILED_STAGE = 단계 이름
Deploy 출력 ──tee──> deploy.log
        │ 실패 (ci.passed 있음)
        ▼
post { failure }
  bash ci/run_stage_notify.sh "$CI_FAILED_STAGE" deploy.log
    python:3.13-slim 컨테이너에서 notify.py --stage
      로그 끝 50줄 → 비밀값 가림(analyze_failure.redact + 서버 주소 REMOTE · REMOTE_HOST) → Discord Embed
```

- Deploy 외 단계(SonarQube · Push 등)는 로그 파일이 없어 단계 이름 · 빌드 링크만 보낸다.
- Deploy 는 bash 로 실행해 Jenkins 기본 `sh -x` 명령 출력을 남기지 않는다. `deploy.log` 에는 Credentials 마스킹이
  적용되지 않으므로, 비밀값이 든 명령줄이 파일에 남지 않게 하기 위해서다.
- 보내지 못해도 빌드 결과(실패)는 그대로다.

## Jenkins 설정

| 항목 | 값 |
|---|---|
| Credentials | `anthropic-api-key` (Secret text), `discord-ci-webhook` (Secret text, Discord 채널 webhook URL). 단계 실패 알림은 서버 주소를 가리려고 `team-server-target` 도 읽는다 |
| 시연 브랜치 | `demo/*` 는 Build · Test 까지만 실행하고 Push · Deploy 를 건너뛴다. 잡의 Branches to build 에 `*/demo/*` 추가 필요 |
| 모델 | 기본 `claude-sonnet-5-5`. 환경변수 `CI_ANALYSIS_MODEL` 로 바꿀 수 있다 |

Credentials 가 없으면 분석 단계에서 오류 메시지만 남기고 빌드는 그대로 실패로 끝난다.

## 비밀값 처리

로그 파일은 Jenkins 콘솔과 달리 Credentials 마스킹이 적용되지 않는다. 그래서 보내기 전에 가린다.

- `ANTHROPIC_API_KEY`, `DISCORD_WEBHOOK_URL` 값, 그리고 `CI_REDACT_ENV` 에 적은 환경변수의 값
  (예: 프론트엔드는 `CI_REDACT_ENV=API_URL`)
- Anthropic 키, Discord webhook, GitHub 토큰, `Authorization:` 헤더, `password=` / `token=` 형태, URL 속 계정 정보

## 직접 실행

```bash
# 단위 테스트
docker run --rm -v "$PWD/ci:/ci" -w /ci python:3.13-slim sh -c \
  'pip install -q -r requirements-dev.txt && python -m pytest -q'

# 저장해 둔 실패 로그로 분석만 해 보기 (API 키 필요, 비용 발생)
ANTHROPIC_API_KEY=... python ci/analyze_failure.py ci.log --out analysis.json

# Jenkins 와 똑같이 분석 + Discord 보고까지 (레포 루트에서, docker 필요, 비용 발생)
ANTHROPIC_API_KEY=... DISCORD_WEBHOOK_URL=... bash ci/run_analysis.sh ci.log
```

Windows 에서 직접 돌릴 때는 `PYTHONUTF8=1` 을 켠다.

## 프론트엔드에서 재사용 (Frontend #16)

`run_analysis.sh`, `analyze_failure.py`, `notify.py`, `requirements.txt` 를 Snip-Frontend 의 `ci/` 로 복사하고,
Jenkinsfile 의 `post { failure }` 블록을 같은 형태로 붙인다. 프론트엔드는 Build 단계에서 `API_URL` 을 쓰므로
`run_analysis.sh` 를 부를 때 `CI_REDACT_ENV=API_URL` 을 환경변수로 준다. 스크립트가 `CI_REDACT_ENV` 와
거기 적힌 변수(`API_URL`)를 분석 컨테이너에 함께 넘겨, 로그에서 그 값을 가린다.

```groovy
sh 'CI_REDACT_ENV=API_URL bash ci/run_analysis.sh ci.log || echo "AI 실패 분석을 보내지 못했습니다"'
```
