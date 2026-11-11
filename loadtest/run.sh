#!/usr/bin/env bash
# Jenkins 서버에서 k6 부하테스트를 실행한다. k6 는 설치하지 않고 공식 Docker 이미지로 돌린다.
#
# 사용법:
#   BASE_URL=http://<팀서버IP>:5003 ./loadtest/run.sh <smoke|load|stress|soak> [라벨]
#
#   라벨: 결과 파일 이름에 붙일 이름 (예: baseline, lb, cache, sharding). 기본 test
#   그 밖의 환경변수(MIX, RATE, MAX_RATE, SOAK_DURATION, LINKS, SKEW)는 그대로 k6 에 전달된다.
#   K6_IMAGE: 전후 비교 중에는 k6 버전이 바뀌지 않도록 버전을 고정해서 쓰는 것을 권장
#             (예: K6_IMAGE=grafana/k6:<처음 실행 때 출력된 버전>)
#
#   DASHBOARD_PORT: 실시간 대시보드 포트 (기본 5665). 같은 포트로 k6 를 동시에 두 개 돌릴 때만 바꾼다
#
# 결과: loadtest/results/<날짜시각>-<라벨>-<종류>-<묶음>.json (k6 요약)
#       loadtest/results/<날짜시각>-<라벨>-<종류>-<묶음>.html (시간에 따른 그래프, 브라우저로 열기)
# 실시간 대시보드: 테스트 중 http://localhost:5665 (Jenkins 서버 밖에서는 SSH 터널로 접속, README 참고)
set -euo pipefail

TEST_TYPE="${1:-smoke}"
LABEL="${2:-test}"
: "${BASE_URL:?BASE_URL 을 지정하세요. 예: BASE_URL=http://<팀서버IP>:5003}"

DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$DIR/results"
OUT="results/$(date +%Y%m%d-%H%M%S)-${LABEL}-${TEST_TYPE}-${MIX:-mixed}.json"

REPORT="${OUT%.json}.html"
DASHBOARD_PORT="${DASHBOARD_PORT:-5665}"

K6_IMAGE="${K6_IMAGE:-grafana/k6:latest}"
echo "k6 ${TEST_TYPE} → ${BASE_URL} (결과: loadtest/${OUT}, 그래프: loadtest/${REPORT})"
echo "k6 이미지: ${K6_IMAGE} / $(docker run --rm "$K6_IMAGE" version)"
echo "실시간 대시보드: http://localhost:${DASHBOARD_PORT}"

# --user: 결과 파일을 현재 계정 소유로 만든다 (k6 이미지 기본 사용자로는 마운트한 폴더에 쓸 수 없음)
# -p 127.0.0.1:...: 대시보드는 Jenkins 서버 안에서만 열고 외부에는 노출하지 않는다 (밖에서는 SSH 터널로 접속)
# K6_WEB_DASHBOARD_EXPORT: 테스트가 끝나면 대시보드 그래프를 HTML 파일 하나로 저장
docker run --rm -i \
  --user "$(id -u):$(id -g)" \
  -p "127.0.0.1:${DASHBOARD_PORT}:5665" \
  -v "$DIR:/loadtest" -w /loadtest \
  -e K6_WEB_DASHBOARD=true \
  -e K6_WEB_DASHBOARD_EXPORT="/loadtest/${REPORT}" \
  -e BASE_URL="$BASE_URL" \
  -e TEST_TYPE="$TEST_TYPE" \
  -e MIX="${MIX:-mixed}" \
  -e SOAK_DURATION="${SOAK_DURATION:-30m}" \
  -e RATE="${RATE:-50}" \
  -e MAX_RATE="${MAX_RATE:-1000}" \
  -e LINKS="${LINKS:-10000}" \
  -e SKEW="${SKEW:-3}" \
  "$K6_IMAGE" run --summary-export "/loadtest/${OUT}" snip.js
