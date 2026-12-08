#!/usr/bin/env bash
# 빌드가 GitHub 웹훅이 아니라 pollSCM 으로 시작됐을 때 Discord 로 알린다 (#148).
# 웹훅이 끊겨도 폴링이 빌드를 돌리지만 웹훅 고장은 그대로 남으므로, 사람이 점검하도록 알린다.
# Jenkinsfile 의 'Resolve target' 단계에서 레포 루트(작업 폴더)를 기준으로 실행한다.
#
#   bash ci/run_poll_notify.sh
#
# 필요한 환경변수
#   DISCORD_WEBHOOK_URL  Jenkins Credentials (withCredentials 로 주입)
#   JOB_NAME, BUILD_NUMBER, BUILD_URL, GIT_COMMIT, CI_BRANCH  Jenkins 가 넣어 준다
#
# pip 설치가 없어 몇 초 안에 끝난다 (notify.py 는 표준 라이브러리만 쓴다).
# 실패하면 0 이 아닌 코드로 끝난다. 빌드를 멈추지 않는 것은 Jenkinsfile 이 맡는다.
set -u

cid=$(docker create \
  -e DISCORD_WEBHOOK_URL \
  -e JOB_NAME -e BUILD_NUMBER -e BUILD_URL -e GIT_COMMIT -e CI_BRANCH \
  -e PYTHONUTF8=1 \
  -w /ci python:3.13-slim python notify.py --poll-trigger) || exit 1
trap 'docker rm -f "$cid" >/dev/null' EXIT

docker cp ci/. "$cid":/ci || exit 1
docker start -a "$cid"
