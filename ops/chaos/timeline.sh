#!/usr/bin/env bash
# 실험 결과(markdown)를 다시 만든다 (#81). ops/scenarios/timeline.sh 와 같다.
# 실험 스크립트는 끝날 때 결과를 만들지만, 알림 해결 보고 등은 그 뒤에 올 수 있다.
#
#   MODE=before ./timeline.sh ~/snip-chaos-results/c1-list-db-before-20261201T050000Z.events.tsv
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

EVENTS=${1:?사용법: $0 <결과 폴더의 *.events.tsv>}
[ -f "$EVENTS" ] || die "파일이 없습니다: $EVENTS"
case "$EVENTS" in *-after-*) MODE=after ;; *-before-*) MODE=before ;; esac
STARTED_AT=$(head -n1 "$EVENTS" | cut -f1)
# 실행 ID 는 START 사건의 run= 값 (#134 이전 결과에는 없다)
RUN_ID=$(head -n1 "$EVENTS" | cut -f3 | grep -o 'run=[^ ]*' | cut -d= -f2 || true)
[ -z "$RUN_ID" ] || CHAOS_RUN_USER="$CHAOS_USER-$RUN_ID"
# 실험은 첫 사건보다 조금 먼저 시작하므로 1분 앞부터 본다
STARTED_AT=$(python3 -c 'import sys,datetime as d; t=d.datetime.fromisoformat(sys.argv[1].replace("Z","+00:00"))-d.timedelta(minutes=1); print(t.strftime("%Y-%m-%dT%H:%M:%SZ"))' "$STARTED_AT")
finish
