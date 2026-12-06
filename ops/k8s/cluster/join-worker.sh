#!/usr/bin/env bash
# 팀 서버를 쿠버네티스 워커 노드로 붙인다. 붙일 서버에서 실행한다.
#
#   # 1) 컨트롤 플레인(팀 서버 163.239.77.77)에서 join 명령을 만든다 (토큰 24시간 유효)
#   kubeadm token create --print-join-command
#   # 2) 워커가 될 서버에서, 위 출력을 그대로 인자로 넘긴다
#   sudo bash ~/Snip-Backend/ops/k8s/cluster/join-worker.sh kubeadm join 163.239.77.77:6443 --token ... --discovery-token-ca-cert-hash sha256:...
#
# 1~4단계는 install-kubeadm.sh 와 같다 (swap, 커널 설정, containerd CRI, kubeadm 패키지). init 대신 join 을 한다.
# 이 서버에서 도는 Docker 컨테이너를 보호한다: containerd 재시작 전후로 개수를 비교하고, 줄면 즉시 중단한다.
# 되돌리기: 컨트롤 플레인에서 kubectl drain/delete node 후, 이 서버에서 uninstall-kubeadm.sh <백업 폴더>.
set -euo pipefail

K8S_MINOR=v1.37
BACKUP_DIR=/root/k8s-join-backup-$(date +%Y%m%d-%H%M%S)

log() { printf '\n\033[1;34m[k8s-join]\033[0m %s\n' "$*"; }
die() { printf '\n\033[1;31m[k8s-join] 중단:\033[0m %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "sudo 로 실행하세요."
[[ ${1:-} == kubeadm && ${2:-} == join ]] \
  || die "인자로 'kubeadm token create --print-join-command' 출력을 그대로 넘기세요."
[[ -f /etc/kubernetes/kubelet.conf ]] && die "이미 클러스터에 붙어 있습니다 (/etc/kubernetes/kubelet.conf)."
command -v docker >/dev/null && [[ -f /etc/containerd/config.toml ]] \
  || die "Docker(containerd) 가 설치된 서버여야 합니다. 팀 서버와 같은 containerd 를 씁니다."
# Calico 는 eth0 의 주소로 노드끼리 통신한다 (calico-installation.yaml 의 nodeAddressAutodetectionV4).
ip -o -4 addr show dev eth0 >/dev/null 2>&1 \
  || die "eth0 인터페이스가 없습니다. calico-installation.yaml 의 interface 값을 이 서버에 맞게 바꾼 뒤 다시 실행하세요."

mkdir -p "$BACKUP_DIR"
DOCKER_BEFORE=$(docker ps -q | wc -l)
docker ps --format '{{.Names}}' | sort > "$BACKUP_DIR/docker-ps-before.txt"
log "현재 실행 중인 Docker 컨테이너: ${DOCKER_BEFORE}개 (백업 폴더: $BACKUP_DIR)"

check_docker() {
  local now
  now=$(docker ps -q | wc -l)
  if (( now < DOCKER_BEFORE )); then
    docker ps --format '{{.Names}}' | sort | comm -23 "$BACKUP_DIR/docker-ps-before.txt" - >&2
    die "Docker 컨테이너가 ${DOCKER_BEFORE}개 → ${now}개로 줄었습니다 (위 목록). 원래 설정 복원: cp $BACKUP_DIR/config.toml /etc/containerd/config.toml && systemctl restart containerd"
  fi
  log "Docker 컨테이너 ${now}개 정상 ($1)"
}

log "1/5 swap 끄기"
cp -a /etc/fstab "$BACKUP_DIR/fstab"
swapoff -a
sed -i -E 's|^([^#].*[[:space:]]swap[[:space:]].*)$|# k8s: \1|' /etc/fstab

log "2/5 커널 모듈과 sysctl 설정"
printf 'overlay\nbr_netfilter\n' > /etc/modules-load.d/k8s.conf
modprobe overlay
modprobe br_netfilter
cat > /etc/sysctl.d/99-k8s.conf <<'EOF'
net.bridge.bridge-nf-call-iptables  = 1
net.bridge.bridge-nf-call-ip6tables = 1
net.ipv4.ip_forward                 = 1
EOF
sysctl --system >/dev/null

log "3/5 containerd CRI 활성화 + SystemdCgroup"
cp -a /etc/containerd/config.toml "$BACKUP_DIR/config.toml"
containerd config default > /tmp/containerd-config.toml
grep -q 'SystemdCgroup = false' /tmp/containerd-config.toml \
  || die "containerd 기본 설정에서 SystemdCgroup 항목을 찾지 못했습니다. 설정을 바꾸지 않았습니다."
sed -i 's/SystemdCgroup = false/SystemdCgroup = true/' /tmp/containerd-config.toml
install -m 644 /tmp/containerd-config.toml /etc/containerd/config.toml
systemctl restart containerd
sleep 5
systemctl is-active --quiet containerd || die "containerd 가 시작되지 않았습니다."
check_docker "containerd 재시작 후"

log "4/5 kubeadm/kubelet/kubectl ${K8S_MINOR} 설치"
apt-get update -qq
apt-get install -y -qq apt-transport-https ca-certificates curl gpg >/dev/null
install -d -m 755 /etc/apt/keyrings
curl -fsSL "https://pkgs.k8s.io/core:/stable:/${K8S_MINOR}/deb/Release.key" \
  | gpg --dearmor --yes -o /etc/apt/keyrings/kubernetes-apt-keyring.gpg
echo "deb [signed-by=/etc/apt/keyrings/kubernetes-apt-keyring.gpg] https://pkgs.k8s.io/core:/stable:/${K8S_MINOR}/deb/ /" \
  > /etc/apt/sources.list.d/kubernetes.list
apt-get update -qq
apt-get install -y -qq kubelet kubeadm kubectl >/dev/null
apt-mark hold kubelet kubeadm kubectl >/dev/null
systemctl enable --now kubelet

log "5/5 클러스터에 참여"
"$@" --cri-socket unix:///run/containerd/containerd.sock
check_docker "join 후"
log "완료. 컨트롤 플레인에서 'kubectl get nodes -o wide' 로 이 서버가 Ready 인지 확인하세요. 백업: $BACKUP_DIR"
