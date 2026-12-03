# kube-state-metrics (#85)

k8s 오브젝트 상태를 Prometheus 지표(`kube_*`)로 내보낸다. 장애 실험 c2(#72)의 경보
`SnipChaosPodRestarting`, `SnipChaosOOMKilled`(`ops/monitoring/prometheus/rules/snip-chaos.yml`)가 이 지표를 쓴다.

| 항목 | 값 |
|---|---|
| 버전 | v2.20.0 (`upstream/` 은 공식 `examples/standard` 그대로) |
| namespace | kube-system |
| 수집 범위 | `--namespaces=snip-prod,snip-dev,snip-chaos` (노드 등 클러스터 범위 오브젝트는 포함) |
| 자원 | request cpu 10m / memory 32Mi, limit memory 128Mi |
| 노출 | NodePort **5007** (http-metrics 8080). telemetry 8081 은 Service 에 없음 |

## 적용

```bash
ss -ltn | grep -E ':5007 ' && echo "5007 을 이미 쓰는 중"   # 비어 있어야 한다
kubectl apply -k ops/k8s/kube-state-metrics
kubectl -n kube-system rollout status deploy/kube-state-metrics --timeout=120s
curl -s localhost:5007/metrics | grep -c '^kube_pod_container_status_restarts_total'   # 0 보다 커야 한다
```

## Prometheus 수집

Prometheus 는 Docker(`~/snip-monitoring`)에서 돌아서 클러스터 안 Service 에 닿지 않는다. `prometheus.yml` 에 아래 job 을 넣고 재시작한다.
`honor_labels: true` 는 지표에 들어 있는 `namespace`, `pod`, `container` 라벨을 Prometheus 가 덮어쓰지 않게 한다.

```yaml
  - job_name: kube-state-metrics
    honor_labels: true
    static_configs:
      - targets: ["host.docker.internal:5007"]
```

확인: `up{job="kube-state-metrics"} == 1`, `count by (namespace) (kube_pod_info)` 에 snip-prod · snip-dev · snip-chaos 만 나온다.

## 지우기

```bash
kubectl delete -k ops/k8s/kube-state-metrics
```
