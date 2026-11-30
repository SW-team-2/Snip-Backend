#!/usr/bin/env bash
# Build · Test 실패 로그를 Claude API 로 분석해 Discord 로 보고한다 (#36).
# Jenkinsfile 의 post { failure } 에서 레포 루트(작업 폴더)를 기준으로 실행한다.
#
#   bash ci/run_analysis.sh [로그 파일, 기본 ci.log] [junit XML, 기본 junit.xml]
#
# junit XML 이 있으면 실패한 테스트별 결과를 함께 보낸다. 없으면(Build 실패, OOM 등) 로그만 보낸다.
#
# 필요한 환경변수
#   ANTHROPIC_API_KEY, DISCORD_WEBHOOK_URL  Jenkins Credentials (withCredentials 로 주입)
#   JOB_NAME, BUILD_NUMBER, BUILD_URL, GIT_COMMIT, CI_BRANCH  Jenkins 가 넣어 준다
#   CI_ANALYSIS_MODEL, CI_FAILED_STAGE (선택)  분석 모델 변경, 실패 단계 문맥. 설정돼 있을 때만 넘어간다
#   CI_REDACT_ENV (선택)  로그에서 값을 가릴 환경변수 이름, 쉼표로 구분 (예: 프론트엔드 API_URL).
#                         적은 변수는 분석 컨테이너에 함께 넘긴다.
#
# 분석은 별도 python 컨테이너에서 한다. 앱 이미지에는 anthropic 이 없고,
# Build 가 실패하면 앱 이미지 자체가 없기 때문이다.
# 실패하면 0 이 아닌 코드로 끝난다. 빌드 결과(실패)를 바꾸지 않는 것은 Jenkinsfile 이 맡는다.
set -u

LOG_FILE=${1:-ci.log}
JUNIT_FILE=${2:-junit.xml}
TAIL_LINES=200

# 로그는 마지막 200줄만 넘긴다 (전체를 보내면 토큰이 많이 든다).
# junit XML 이 있으면 analyze_failure.py 가 그중 끝 40줄만 쓰고 실패 테스트 결과를 앞에 붙인다.
tail -n "$TAIL_LINES" "$LOG_FILE" > ci-failure.log || exit 1

# 비밀값은 -e 로 이름만 넘긴다. 값이 명령줄·프로세스 목록에 남지 않는다.
env_args=(
  -e ANTHROPIC_API_KEY -e DISCORD_WEBHOOK_URL
  -e JOB_NAME -e BUILD_NUMBER -e BUILD_URL -e GIT_COMMIT -e CI_BRANCH
  -e CI_ANALYSIS_MODEL -e CI_FAILED_STAGE
  -e PIP_DISABLE_PIP_VERSION_CHECK=1 -e PIP_ROOT_USER_ACTION=ignore -e PYTHONUTF8=1
)
if [ -n "${CI_REDACT_ENV:-}" ]; then
  env_args+=(-e CI_REDACT_ENV)
  IFS=',' read -ra redact_names <<< "$CI_REDACT_ENV"
  for name in "${redact_names[@]}"; do
    name=${name// /}
    [ -n "$name" ] && env_args+=(-e "$name")
  done
fi

cid=$(docker create "${env_args[@]}" -w /ci python:3.13-slim \
  sh -c 'pip install -q -r requirements.txt && python analyze_failure.py ci-failure.log --junit junit.xml --out analysis.json && python notify.py analysis.json') \
  || exit 1
trap 'docker rm -f "$cid" >/dev/null' EXIT

docker cp ci/. "$cid":/ci || exit 1
docker cp ci-failure.log "$cid":/ci/ci-failure.log || exit 1
if [ -s "$JUNIT_FILE" ]; then
  docker cp "$JUNIT_FILE" "$cid":/ci/junit.xml || echo "junit XML 을 넘기지 못했습니다 (로그만으로 분석)"
fi

rc=0
docker start -a "$cid" || rc=$?
# Discord 보고가 실패해도 분석 결과는 Jenkins 에 첨부할 수 있게 꺼내 둔다
docker cp "$cid":/ci/analysis.json analysis.json 2>/dev/null || true
exit "$rc"
