#!/usr/bin/env bash
# rbac.yaml 의 ServiceAccount 토큰으로 모니터링이 쓸 인증 파일을 만든다 (Git 에 두지 않는다).
#   ./make-credentials.sh [~/snip-monitoring/secrets]
# 만드는 파일 (폴더는 700 이어야 한다. 기존 secrets 와 같은 규칙):
#   k8s_ca.crt                644  API 서버 CA (ops-mcp 가 TLS 검증에 사용)
#   k8s_ops_mcp_token         644  ops-mcp 토큰 (pods get/list). 컨테이너 사용자 mcp 가 읽어야 한다
#   k8s_ops_runner.kubeconfig 600  ops-runner 용 kubeconfig. runner 는 OPS_RUNNER_UID(이 파일 소유자)로 실행된다
#   k8s_prometheus_token      644  Prometheus 토큰 (pods list/watch, pods/proxy get). 컨테이너 사용자 nobody 가 읽는다
#   k8s_alloy_token           644  Alloy 토큰 (pods list/watch, pods/log get)
set -euo pipefail
OUT=${1:-$HOME/snip-monitoring/secrets}
API=${K8S_API_URL:-https://163.239.77.77:6443}
NS=snip-prod
[[ -d $OUT ]] || { echo "폴더가 없습니다: $OUT" >&2; exit 1; }
[[ $(stat -c %a "$OUT") == 700 ]] || { echo "$OUT 권한을 700 으로 맞추세요 (chmod 700)." >&2; exit 1; }
umask 077
secret() { kubectl -n "$NS" get secret "$1" -o jsonpath="{.data.$2}" | base64 -d; }
for s in snip-ops-mcp-token snip-ops-runner-token snip-prometheus-token snip-alloy-token; do
  for _ in $(seq 1 20); do [[ -n $(kubectl -n "$NS" get secret "$s" -o jsonpath='{.data.token}' 2>/dev/null) ]] && break; sleep 1; done
done
secret snip-ops-mcp-token 'ca\.crt' > "$OUT/k8s_ca.crt"
secret snip-ops-mcp-token token > "$OUT/k8s_ops_mcp_token"
secret snip-prometheus-token token > "$OUT/k8s_prometheus_token"
secret snip-alloy-token token > "$OUT/k8s_alloy_token"
CA_B64=$(base64 -w0 < "$OUT/k8s_ca.crt")
cat > "$OUT/k8s_ops_runner.kubeconfig" <<KCFG
apiVersion: v1
kind: Config
clusters:
  - name: snip
    cluster: {server: $API, certificate-authority-data: $CA_B64}
users:
  - name: snip-ops-runner
    user: {token: $(secret snip-ops-runner-token token)}
contexts:
  - name: snip-ops-runner
    context: {cluster: snip, user: snip-ops-runner, namespace: $NS}
current-context: snip-ops-runner
KCFG
chmod 644 "$OUT/k8s_ca.crt" "$OUT/k8s_ops_mcp_token" "$OUT/k8s_prometheus_token" "$OUT/k8s_alloy_token"
chmod 600 "$OUT/k8s_ops_runner.kubeconfig"
ls -l "$OUT"/k8s_*
