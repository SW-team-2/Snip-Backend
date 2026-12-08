# 모니터링 → 쿠버네티스 API 접근 (prod 전환용)

prod(snip-prod)를 쿠버네티스로 옮긴 뒤에도 Docker로 도는 `~/snip-monitoring`이 prod를 계속 볼 수 있게 하는 설정입니다. 모니터링 자체를 k8s로 옮기기 전까지 쓰는 임시 구성입니다.

| 소비자 | 쓰는 것 | 권한 (snip-prod 안에서만) |
|---|---|---|
| ops-mcp | Bearer 토큰 + CA (`CONTAINER_BACKEND=k8s`) | pods get/list |
| ops-runner | kubeconfig (`deployctl.sh`의 kubectl) | deployments get/list/watch, `snip-api`만 patch, replicasets/pods/pods/log 조회, `snip-db-0`만 exec |
| Prometheus | Bearer 토큰 + CA. API Pod 를 찾아 API 서버 경유(pods/proxy)로 Pod 마다 `/metrics` 수집 | pods get/list/watch, pods/proxy **get** |
| Alloy | Bearer 토큰 + CA. API 서버로 모든 노드의 Pod 로그 수집 | pods get/list/watch, pods/log get |

Secret, 다른 Deployment, 다른 namespace에는 접근할 수 없습니다(`kubectl auth can-i`로 확인함).

예외 (#125): 장애 실험 환경 경보도 그 환경을 조회하도록, ops-mcp와 Alloy는 `snip-chaos`에도 위와 같은 읽기 권한을 받습니다(ops-mcp: pods get/list, Alloy: pods get/list/watch · pods/log get). ServiceAccount는 그대로 `snip-prod`에 있고, `snip-chaos`의 RoleBinding이 그 계정을 가리킵니다. 롤백(ops-runner)은 운영만 다룹니다. `snip-chaos` namespace가 없으면 apply가 실패하므로 실험 환경을 먼저 만듭니다(`ops/k8s/app/overlays/chaos`).

```bash
kubectl auth can-i list pods -n snip-chaos --as=system:serviceaccount:snip-prod:snip-ops-mcp   # yes
kubectl auth can-i get pods/log -n snip-chaos --as=system:serviceaccount:snip-prod:snip-alloy  # yes
kubectl auth can-i patch deployments -n snip-chaos --as=system:serviceaccount:snip-prod:snip-ops-mcp  # no
```

## 방화벽 (최초 1회, sudo)
ufw는 Docker 컨테이너에서 호스트 6443으로 가는 연결을 막습니다. 6443 하나만, 두 대역에서만 엽니다.
```bash
sudo ufw allow proto tcp from 172.27.0.0/16 to any port 6443 comment 'snip-ops-mcp -> k8s api'
sudo ufw allow proto tcp from 192.168.240.0/24 to any port 6443 comment 'snip-ops-runner -> k8s api'
```
- `172.27.0.0/16`: `snip-monitoring` 네트워크(ops-mcp, Grafana 등). 이 네트워크는 이미 외부로 나갈 수 있습니다.
- `192.168.240.0/24`: ops-runner 전용 `ops-k8s` 네트워크(`docker-compose.yml`에 고정). runner는 원래 외부로 나갈 수 없는 `ops-exec`에만 있었으므로, API 서버로만 나가는 길을 따로 둡니다.

## 권한과 자격 증명 (최초 1회)
```bash
kubectl apply -f ~/Snip-Backend/ops/k8s/ops-access/rbac.yaml
~/Snip-Backend/ops/k8s/ops-access/make-credentials.sh      # → ~/snip-monitoring/secrets/k8s_*
```
- `k8s_ca.crt`, `k8s_ops_mcp_token`은 644입니다. ops-mcp 컨테이너 사용자(uid 10002)가 읽어야 하고, `secrets/` 폴더는 700으로 막혀 있습니다.
- `k8s_prometheus_token`, `k8s_alloy_token`도 644입니다(Prometheus는 nobody, Alloy도 컨테이너 사용자로 읽음).
- `k8s_ops_runner.kubeconfig`는 600입니다. runner는 `OPS_RUNNER_UID`(파일 소유자)로 실행됩니다.
- 토큰을 바꾸려면 `kubectl -n snip-prod delete secret snip-ops-mcp-token snip-ops-runner-token`을 실행하고, rbac.yaml을 다시 적용한 뒤 스크립트를 다시 실행하고 컨테이너를 재시작합니다.

## 전환 스위치 (`~/snip-monitoring/.env`)
| 키 | 전환 전 (기본) | 전환 후 |
|---|---|---|
| `OPS_CONTAINER_BACKEND` | `docker` | `k8s` |
| `SNIP_K8S_NAMESPACE` | `none` (Alloy가 Pod 로그를 수집하지 않음) | `snip-prod` |

`ops/k8s/app/cutover.sh prod`가 마지막에 두 값을 넣고 `docker compose up -d alloy ops-mcp`를 실행합니다. ops-runner는 kubeconfig를 항상 마운트하고, `~/snip-backend/.env`의 `DEPLOY_RUNTIME`을 보고 docker와 k8s 중 어느 쪽을 쓸지 고릅니다.

## 확인
```bash
curl -s localhost:9090/api/v1/query --data-urlencode 'query=up{job="snip-api"}'   # 1 (Prometheus 포트를 연 경우. 아니면 Grafana Explore)
# Grafana Explore → Loki: {container="snip-api", env="prod"}
docker exec snip-ops-runner kubectl -n snip-prod get deploy/snip-api -o name
```

## 나중에 정리
- prod가 안정되면 ops-runner의 `docker.sock` 마운트와 `docker-proxy`를 뺍니다(docker 모드가 더 이상 필요 없음).
- 모니터링도 k8s로 옮기면 이 폴더와 ufw 규칙 두 줄은 지웁니다(`sudo ufw status numbered`로 번호 확인 → `sudo ufw delete <번호>`).
