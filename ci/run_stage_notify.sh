#!/usr/bin/env bash
# Build · Test 를 통과한 뒤 단계(SonarQube · Push · Deploy 등)가 실패했을 때 Discord 로 알린다 (#139).
# AI 분석은 하지 않는다 (#36: AI 분석은 Build · Test 실패만). 실패 단계와 로그 끝 50줄만 보낸다.
# Jenkinsfile 의 post { failure } 에서 레포 루트(작업 폴더)를 기준으로 실행한다.
#
#   bash ci/run_stage_notify.sh <실패 단계> [로그 파일]
#
# 로그 파일이 없으면(Push 실패 등 로그를 남기지 않는 단계) 단계 이름과 빌드 링크만 보낸다.
#
# 필요한 환경변수
#   DISCORD_WEBHOOK_URL  Jenkins Credentials (withCredentials 로 주입)
#   JOB_NAME, BUILD_NUMBER, BUILD_URL, GIT_COMMIT, CI_BRANCH  Jenkins 가 넣어 준다
#   CI_REDACT_ENV (선택)  로그에서 값을 가릴 환경변수 이름, 쉼표로 구분 (예: 서버 주소 REMOTE)
#
# pip 설치가 없어 몇 초 안에 끝난다 (notify.py · analyze_failure.redact 는 표준 라이브러리만 쓴다).
# 실패하면 0 이 아닌 코드로 끝난다. 빌드 결과(실패)를 바꾸지 않는 것은 Jenkinsfile 이 맡는다.
set -u

STAGE=${1:?실패 단계 이름이 필요합니다}
LOG_FILE=${2:-}

env_args=(
  -e DISCORD_WEBHOOK_URL
  -e JOB_NAME -e BUILD_NUMBER -e BUILD_URL -e GIT_COMMIT -e CI_BRANCH
  -e PYTHONUTF8=1
)
if [ -n "${CI_REDACT_ENV:-}" ]; then
  env_args+=(-e CI_REDACT_ENV)
  IFS=',' read -ra redact_names <<< "$CI_REDACT_ENV"
  for name in "${redact_names[@]}"; do
    name=${name// /}
    [ -n "$name" ] && env_args+=(-e "$name")
  done
fi

cmd=(python notify.py --stage "$STAGE")
if [ -n "$LOG_FILE" ] && [ -s "$LOG_FILE" ]; then
  cmd+=(--log stage.log)
fi

cid=$(docker create "${env_args[@]}" -w /ci python:3.13-slim "${cmd[@]}") || exit 1
trap 'docker rm -f "$cid" >/dev/null' EXIT

docker cp ci/. "$cid":/ci || exit 1
if [ -n "$LOG_FILE" ] && [ -s "$LOG_FILE" ]; then
  docker cp "$LOG_FILE" "$cid":/ci/stage.log || exit 1
fi

docker start -a "$cid"
