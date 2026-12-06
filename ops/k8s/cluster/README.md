# 쿠버네티스 클러스터 (kubeadm, 컨트롤 플레인 1 + 워커)

팀 서버(UbtVD04, 163.239.77.77)를 컨트롤 플레인으로 하는 표준 쿠버네티스 클러스터입니다. 같은 네트워크의 다른 팀 서버를 워커 노드로 붙입니다([워커 노드 추가](#워커-노드-추가)). Snip(운영, 개발, 모니터링)을 docker-compose에서 이 클러스터로 옮기는 데 씁니다.

| 항목 | 값 |
|---|---|
| Kubernetes | v1.37 (apt `pkgs.k8s.io`, `apt-mark hold`로 고정) |
| 컨테이너 런타임 | Docker와 같은 containerd 2.x (CRI 활성화, `SystemdCgroup = true`) |
| CNI | Calico v3.33.1, Pod CIDR `10.244.0.0/16`, 인터페이스 `eth0` 고정 |
| 스토리지 | local-path-provisioner v0.0.37 (기본 StorageClass) |
| NodePort 범위 | `3000-32767`. 호스트 포트 3000, 8000 · 8080 · 8081 · 8888 을 쓰기 위함 (학교망이 5001~5004 는 막는다) |

## 공용 서버에서 주의할 점
- 이 서버에는 다른 팀의 Docker 컨테이너도 함께 돕니다. Docker는 containerd의 `moby` namespace를, 쿠버네티스는 `k8s.io` namespace를 써서 서로 분리됩니다.
- 설치 스크립트는 containerd를 재시작하기 전과 후에 실행 중인 Docker 컨테이너 수를 비교하고, 줄어들면 즉시 중단합니다.
- swap은 꺼져 있습니다(kubelet 요구 사항). `/etc/fstab`의 swap 줄은 주석 처리되어 있습니다.

## 설치
```bash
sudo bash ~/Snip-Backend/ops/k8s/cluster/install-kubeadm.sh 2>&1 | tee ~/k8s-install.log
kubectl get nodes   # Ready
```
스크립트를 실행한 사용자의 `~/.kube/config`에 관리자 kubeconfig가 복사됩니다. 바꾼 시스템 파일은 `/root/k8s-install-backup-<시각>/`에 백업됩니다.

## 제거와 원복
```bash
sudo bash ~/Snip-Backend/ops/k8s/cluster/uninstall-kubeadm.sh /root/k8s-install-backup-<시각>
```
`kubeadm reset`을 실행하고, 패키지와 Calico 설정을 지운 뒤, containerd 설정, fstab(swap), sysctl을 원래대로 되돌립니다. Docker 컨테이너와 이미지는 건드리지 않습니다.

## 워커 노드 추가
같은 네트워크의 팀 서버를 워커로 붙여 API Pod 를 나눠 띄웁니다(`app/base/api.yaml`의 `topologySpreadConstraints`).
**k6 를 돌리는 Jenkins 서버는 워커로 붙이지 않습니다.** 부하를 만드는 서버와 받는 서버가 같으면 측정이 틀어집니다.

### 1) 방화벽 (각 서버, sudo)
노드끼리는 API 서버(6443), kubelet(10250), Calico(VXLAN 4789/udp, Typha 5473) 등으로 통신합니다.
같은 네트워크의 팀 서버끼리라서 **클러스터 노드 IP 끼리는 모두 허용**합니다. 자기 자신을 뺀 나머지 노드마다 실행합니다.
```bash
sudo ufw allow from <다른 노드 IP> comment 'snip k8s node'
```

### 2) 참여
```bash
# 컨트롤 플레인(163.239.77.77)에서
kubeadm token create --print-join-command
# 워커가 될 서버에서 (위 출력을 그대로 뒤에 붙인다)
sudo bash ~/Snip-Backend/ops/k8s/cluster/join-worker.sh kubeadm join 163.239.77.77:6443 --token ... --discovery-token-ca-cert-hash sha256:...
```
`join-worker.sh`는 `install-kubeadm.sh`의 1~4단계(swap, 커널 설정, containerd CRI, 패키지)를 똑같이 하고 `kubeadm join`을 실행합니다. Docker 컨테이너 수가 줄면 즉시 멈추는 것도 같습니다.
Calico 가 `eth0`의 주소를 쓰므로 `eth0`가 없는 서버면 시작 전에 멈춥니다.

### 3) 확인 (컨트롤 플레인)
```bash
kubectl get nodes -o wide                  # 모든 노드 Ready
kubectl -n calico-system get pods -o wide  # calico-node 가 노드마다 Running
# 다른 노드의 Pod 에 닿는지: 워커에 뜬 api Pod 로 API 서버 프록시 요청
kubectl -n snip-prod get --raw "/api/v1/namespaces/snip-prod/pods/<워커의 api Pod>:8000/proxy/healthz"
```

### 4) 역할 라벨
노드 이름은 서버 이름과 다를 수 있습니다(`kubectl get nodes` 로 확인). 설계(`docs/infra.md`)대로 붙입니다.

| 라벨 | 노드 | 쓰는 곳 |
| --- | --- | --- |
| `snip.io/ingress=true` | sogang004 | Gateway nginx (`gateway/install.sh` 가 컨트롤 플레인에 자동으로 붙임) |
| `snip.io/db=true` | sogang011 · 013 · 014 | PostgreSQL 인스턴스 3개 (노드당 하나) |
| `snip.io/redis=true` | sogang011 · 013 · 014 | Redis + Sentinel 3개 (노드당 하나) |
| `snip.io/backup=true` | sogang015 | DB 매일 백업 파일 (DB 노드가 아닌 곳에 두어 DB 와 함께 사라지지 않게) |

```bash
for n in <sogang011 노드> <sogang013 노드> <sogang014 노드>; do
  kubectl label node "$n" snip.io/db=true snip.io/redis=true --overwrite
done
kubectl label node <sogang015 노드> snip.io/backup=true --overwrite
kubectl get nodes -L snip.io/ingress,snip.io/db,snip.io/redis,snip.io/backup
```
API · click-writer · 프론트는 라벨 없이 워커에 고르게 퍼집니다(가능하면 컨트롤 플레인은 피함).

### 노드 빼기
```bash
kubectl drain <노드> --ignore-daemonsets --delete-emptydir-data && kubectl delete node <노드>
# 그 서버에서
sudo bash ~/Snip-Backend/ops/k8s/cluster/uninstall-kubeadm.sh /root/k8s-join-backup-<시각>
```
- DB(`snip-db`)는 local-path 볼륨이라 데이터가 팀 서버 디스크에 있고, 팀 서버 노드에만 뜹니다. 워커를 빼도 DB 는 영향이 없습니다.
