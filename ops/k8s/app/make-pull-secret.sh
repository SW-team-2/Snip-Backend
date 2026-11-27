#!/usr/bin/env bash
# 서버의 docker login(~/.docker/config.json) 중 Docker Hub 항목만 골라 imagePullSecret 'dockerhub' 를 만든다.
# hjkim18/snip-backend 가 비공개 저장소라서 필요하다. 비밀값은 출력하지 않는다.
#   ./make-pull-secret.sh snip-dev [snip-prod ...]
set -euo pipefail
[[ $# -ge 1 ]] || { echo "사용법: $0 <namespace>..." >&2; exit 2; }
tmp=$(mktemp); trap 'rm -f "$tmp"' EXIT
python3 -I - "$HOME/.docker/config.json" "$tmp" <<'PY'
import json, sys
src, dst = sys.argv[1], sys.argv[2]
key = "https://index.docker.io/v1/"
auth = json.load(open(src))["auths"][key]["auth"]
json.dump({"auths": {key: {"auth": auth}}}, open(dst, "w"))
PY
for ns in "$@"; do
  kubectl -n "$ns" create secret generic dockerhub --type=kubernetes.io/dockerconfigjson \
    --from-file=.dockerconfigjson="$tmp" --dry-run=client -o yaml | kubectl apply -f -
done
