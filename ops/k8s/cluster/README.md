# 쿠버네티스 클러스터 (kubeadm 단일 노드)

팀 서버(UbtVD04, 163.239.77.77)에 설치한 표준 쿠버네티스 클러스터입니다. Snip(운영, 개발, 모니터링)을 docker-compose에서 이 클러스터로 옮기는 데 씁니다.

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
