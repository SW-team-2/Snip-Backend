# CI 실패 분석 (#36)

Jenkins 빌드·테스트가 실패하면 로그를 Claude API 로 분석해 Discord 로 보고한다.

```
Build · Test 출력 ──tee──> ci.log
        │ 실패
        ▼
post { failure }
  bash ci/run_analysis.sh ci.log
    tail -n 200 ci.log > ci-failure.log
    python:3.13-slim 컨테이너에서
      analyze_failure.py  로그 마지막 200줄 → 비밀값 가림 → Claude API → analysis.json
      notify.py           analysis.json → Discord webhook (Embed)
```

- Claude API 는 **Build · Test 단계가 실패했을 때만** 호출한다. 성공한 빌드, Build · Test 를 통과한 뒤의
  Push · Deploy 실패, Build 이전(체크아웃 등) 실패에서는 호출하지 않는다.
- 분석·보고가 실패해도 빌드 결과는 바뀌지 않는다. 두 파이썬 스크립트는 종료 코드 0 으로 끝나고,
  `run_analysis.sh` 가 실패하면(컨테이너 생성 실패 등) Jenkinsfile 이 메시지만 남긴다.
- Claude 는 원인과 수정 위치를 **제안**만 한다. 수정은 사람이 한다. 테스트 기대값을 바꿔 통과시키는 제안은
  하지 않도록 프롬프트에 적어 두었다.
- 분석 결과(`analysis.json`)는 Jenkins 빌드 아티팩트로 남는다. 토큰 사용량과 분석 시간은 효과 측정(#38)에 쓴다.

## 파일

| 파일 | 내용 |
|---|---|
| `run_analysis.sh` | Jenkinsfile 이 부르는 진입점. 로그 마지막 200줄을 잘라 분석 컨테이너에서 아래 두 스크립트를 실행하고 `analysis.json` 을 꺼낸다 |
| `analyze_failure.py` | 로그 정리(마지막 N줄, 색상 코드 제거, 비밀값 가림) → Claude API(구조화 출력) → JSON. 재현 명령은 복사해 바로 실행할 한 줄로 정리(#54) |
| `notify.py` | JSON → Discord Embed. 표준 라이브러리만 사용, 멘션 끔, 429·5xx 는 1번 재시도. 모델이 쓴 문장의 `_` `*` 같은 서식 문자는 이스케이프(#51), 재현 명령·근거는 코드 블록 |
| `requirements.txt` | 분석 컨테이너에서 설치하는 패키지 (`anthropic`) |
| `tests/` | Claude · Discord 를 가짜로 바꾼 단위 테스트 (실제 API 호출 없음, 비용 없음) |

`ci/` 는 `.dockerignore` 에 있어 앱 이미지에 들어가지 않는다.

## Jenkins 설정

| 항목 | 값 |
|---|---|
| Credentials | `anthropic-api-key` (Secret text), `discord-ci-webhook` (Secret text, Discord 채널 webhook URL) |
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
